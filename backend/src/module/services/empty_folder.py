"""When a folder AutoBangumi no longer needs is empty: the one rule for a
download's inbox folder (``services/inbox.py``) and for the old folders of a
show whose files moved (``services/relocate.py``).

A listing PikPak calls complete may leave a file out, and the owner may put a
file in at any time. So a folder is empty only when ``look`` found it so twice,
at least ``EMPTY_FOLDER_GAP`` apart: every file known to have been in it reads
elsewhere, by its own ID, and a full walk finds no file at any depth (empty
subfolders are fine). The walk of the second look is the last read before the
trash: the caller asks the cloud nothing in between.

A file that arrives between that walk and the trash goes with the folder:
PikPak has no conditional trash. So does one the ledger does not know that came
after the first look and that the second walk leaves out: no read shows it. So
does one that comes while a trash without an answer is on its way. All can be
restored from the trash. Reads only.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from module.domain.ledger_states import Seen
from module.services.downloader.cloud_drive import CloudDrive

EMPTY_FOLDER_GAP = timedelta(hours=24)

FILE_NOT_VISIBLE = "file_not_visible"
FILE_STILL_THERE = "file_still_in_folder"
LISTING_INCOMPLETE = "listing_incomplete"
NOT_EMPTY = "not_empty"
EMPTY_ONCE = "empty_once"
EMPTY_TWICE = "empty_twice"


@dataclass(frozen=True)
class Look:
    """What one look at a folder proved: ``reason``, one of the above."""

    reason: str
    files: tuple[str, ...] = ()
    """The files that keep it."""
    empty_at: Optional[datetime] = None
    """``empty_once``: when it was first found empty. The caller keeps it and
    hands it back as ``first_empty_at``."""


def gap_over(first_empty_at: Optional[datetime], now: datetime) -> bool:
    return first_empty_at is not None and now - first_empty_at >= EMPTY_FOLDER_GAP


async def look(drive: CloudDrive, folder_id: str, known: Iterable[str], *, first_empty_at: Optional[datetime],
               now: datetime) -> Look:
    """``known``: the cloud ID of each file known to have been in the folder."""
    for file_id in known:
        found = await drive.stat(file_id)
        if found.seen is Seen.NOT_VISIBLE:
            return Look(FILE_NOT_VISIBLE)
        if found.seen is not Seen.LIVE or found.entry is None:
            continue
        inside = found.entry.parent_id == folder_id or await drive.is_under(file_id, folder_id)
        if inside is None:
            return Look(FILE_NOT_VISIBLE)
        if inside:
            return Look(FILE_STILL_THERE, (found.entry.name,))
    listing = await drive.walk(folder_id)
    if files := tuple(path for path, _ in listing.files()):
        return Look(NOT_EMPTY, files)
    if not listing.exhaustive:
        return Look(LISTING_INCOMPLETE)
    if not gap_over(first_empty_at, now):
        return Look(EMPTY_ONCE, empty_at=first_empty_at or now)
    return Look(EMPTY_TWICE)
