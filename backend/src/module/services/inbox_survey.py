"""What an unfinished download has in its inbox folder now, read before the
owner's answer about it is decided.

``survey`` reads the cloud, out of the queue, and changes nothing. The turn
that decides then writes what it showed (``take_in``), before anything else:

* a file the ledger holds and a read shows trashed, gone or moved out of the
  folder is let go of; one still there is noted where it is now, so a PURGE
  takes it from there;
* a file the ledger does not hold but that is proven the download's own (the
  task's root or under it, named by the info-hash with the size of one
  manifest entry: ``pack_view.proven_by_hash``) is recorded;
* any other file is the owner's: it goes in the attempt's note, for the page
  to name, and no op takes it.

Not listed never means gone. A known file the listing leaves out is read by
its ID, and one no read shows (``unread``) stays as the ledger last knew it.

With ``counted`` (an answer that trashes) what is read has to be sure: a drive
error is raised, and ``Unsure`` where a counted file or the download itself may
still be there and nothing can say which file it is, or the task may still
write. Without it nothing is trashed, so the answer waits for no read: what
could not be read stays as it was last seen.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.ledger_states import CloudOrigin, FileKind, Placement, Seen
from module.domain.models.ledger import CloudFile, DownloadAttempt, ManifestEntry
from module.repositories.ledger import LedgerRepository
from module.services.attempt_note import InventoryNote
from module.services.downloader.cloud_drive import (
    CONFIRMED_GONE,
    CloudEntry,
    DriveError,
    FileStat,
)
from module.services.inbox import (
    FOLDER_GONE,
    IN_INBOX,
    PLACE_UNKNOWN,
    InboxService,
    folder_place,
    recorded_kind,
)
from module.services.pack_view import PackFile, proven_by_hash

logger = logging.getLogger(__name__)

THE_DOWNLOAD = "the download itself"


class Unsure(Exception):
    """An answer that trashes cannot be decided yet; ``code`` says why."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


@dataclass
class Survey:
    """What the reads of one download's folder showed."""

    attempt_id: int
    files: dict[str, tuple[str, CloudEntry]] = field(default_factory=dict)
    """By cloud ID: each file in the folder, with its path there."""
    own: set[str] = field(default_factory=set)
    """Those of ``files`` that are the task's root or under it."""
    root_here: bool = False
    """The task's root was read in the folder (``InventoryNote.root_verified``)."""
    left: list[tuple[PackFile, FileStat]] = field(default_factory=list)
    """The known files a read shows trashed, gone or moved out."""
    unread: list[PackFile] = field(default_factory=list)
    """The known files no read shows: they may still be there."""
    untouchable: str = ""
    """Why nothing of the folder may be trashed; "" when it may."""


async def survey(service: InboxService, attempt: DownloadAttempt, known: Sequence[PackFile],
                 recorded: Collection[str], *, counted: Optional[Collection[str]] = None,
                 deadline: Optional[float] = None) -> Survey:
    """``known``: the files last known in the folder (``seen_files``);
    ``recorded``: the cloud IDs the ledger holds; ``counted``: the
    ``PackFile.id`` of each file the answer may trash, None when it trashes
    none; ``deadline`` (``time.monotonic``): when such an answer stops
    reading."""
    look = _Look(service, attempt, Survey(attempt.id), recorded, counted, deadline)
    try:
        await look.run(known)
    except DriveError as e:
        if counted is not None:
            raise
        logger.info("[inbox] attempt %s: what is left of it is not all read: %s", attempt.id, e)
    return look.found


@dataclass
class _Look:
    service: InboxService
    attempt: DownloadAttempt
    found: Survey
    recorded: Collection[str]
    counted: Optional[Collection[str]]
    deadline: Optional[float]

    async def run(self, known: Sequence[PackFile]) -> None:
        drive, attempt, found = self.service.drive, self.attempt, self.found
        folder, root = attempt.inbox_folder_id, attempt.root_file_id
        place = FOLDER_GONE if folder is None else await folder_place(drive, self.service.inbox, folder)
        if place == PLACE_UNKNOWN:
            raise DriveError(f"the folder of attempt {attempt.id} could not be read")
        tree: dict[str, CloudEntry] = {}
        if place == IN_INBOX:
            await self._may_trash(folder)
            walk = await drive.walk(folder)
            tree = {e.file_id: e for _, e in walk.entries}
            found.files = {e.file_id: (path, e) for path, e in walk.entries if not e.is_folder}
            found.own = {i for i, (_, e) in found.files.items() if _under(tree, e, root)}
            found.root_here = root in tree
            if not walk.exhaustive:
                raise DriveError(f"the folder of attempt {attempt.id} is not listed in full")
        elif place != FOLDER_GONE:
            found.untouchable = "its folder left the inbox"
        listed = {path for path, _ in found.files.values()}
        ids = {f.file_id for f in known}
        for file in known:
            if file.file_id not in found.files and not (file.file_id is None and file.path in listed):
                await self._read(file, folder if place == IN_INBOX else None)
        if place == IN_INBOX and root is not None and root not in tree and root not in ids:
            await self._read(PackFile(attempt.id, THE_DOWNLOAD, None, root), folder)

    async def _may_trash(self, folder: str) -> None:
        entry = (await self.service.drive.stat(folder)).entry
        if entry is None or entry.name != str(self.attempt.id):
            self.found.untouchable = "its folder was renamed"
        elif self.counted is not None:
            # An abandoned download may still write into its folder.
            writes = await self.service.task_writes(self.attempt.id)
            if writes is None:
                raise Unsure("task_unlisted", f"a/{self.attempt.id}: the task list leaves out task "
                                              f"{self.attempt.pikpak_task_id}, which may still run")
            if writes:
                self.found.untouchable = "its task still runs"

    async def _read(self, file: PackFile, folder: Optional[str]) -> None:
        """A known file no listing shows, by its ID; ``folder``: the attempt's
        while it is in the inbox."""
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise DriveError("the time to look is over")
        drive, root = self.service.drive, self.attempt.root_file_id
        if file.file_id is None:
            if folder is None:  # it went with the folder, itself read by ID
                self.found.left.append((file, CONFIRMED_GONE))
            else:
                self._unread(file)
            return
        read = await drive.stat(file.file_id)
        inside = (None if read.seen is Seen.NOT_VISIBLE else False if read.seen is not Seen.LIVE or folder is None
                  else await drive.is_under(file.file_id, folder))
        if inside is False:
            self.found.left.append((file, read))
        elif inside is None or read.entry.is_folder:
            self._unread(file)
        else:
            path = read.entry.name if file.path == THE_DOWNLOAD else file.path
            self.found.files[file.file_id] = (path, read.entry)
            if file.file_id == root:
                self.found.root_here = True
            if self.found.root_here and (file.file_id == root or await drive.is_under(file.file_id, root)):
                self.found.own.add(file.file_id)

    def _unread(self, file: PackFile) -> None:
        if self.counted is not None and file.file_id not in self.recorded and (
                file.id in self.counted or file.file_id == self.attempt.root_file_id):
            raise Unsure("file_unlisted",
                         f"a/{self.attempt.id}: {file.path} may still be in it, but its listing leaves it out")
        self.found.unread.append(file)


def _under(tree: Mapping[str, CloudEntry], entry: CloudEntry, root: Optional[str]) -> bool:
    seen = set()
    while entry.file_id != root:
        parent = tree.get(entry.parent_id)
        if parent is None or parent.file_id in seen:
            return False
        seen.add(parent.file_id)
        entry = parent
    return True


async def take_in(session: AsyncSession, found: Survey, manifest: Sequence[ManifestEntry]) -> None:
    """Inside the turn that decides: the ledger and the attempt's note say
    what the survey showed. ``manifest``: the torrent's."""
    repo = LedgerRepository(session)
    attempt = await session.get(DownloadAttempt, found.attempt_id, populate_existing=True)
    rows = {f.file_id: f for f in (await session.execute(
        select(CloudFile).where(CloudFile.attempt_id == attempt.id)
        .execution_options(populate_existing=True))).scalars()}
    note = InventoryNote.read(attempt.problem_detail)
    if found.root_here and not note.root_verified:
        note.root_verified = True
        attempt.problem_detail = note.text()
    gone = []
    for file, read in found.left:
        row = rows.get(file.file_id)
        if row is None:
            gone.append(file.path)
            continue
        parent, name = read.position if read.entry else (row.seen_parent_id, row.seen_name)
        await repo.release_inbox_file(row.id, read.seen, parent_id=parent, name=name)
    note.let_go_foreign(gone)
    numbered = {f.manifest_index for f in rows.values()}
    for file_id, (path, entry) in found.files.items():
        row = rows.get(file_id)
        if row is not None:
            if Placement(row.placement) is Placement.INBOX and row.op_id is None:
                await repo.record_seen(row.id, Seen.LIVE, parent_id=entry.parent_id, name=entry.name)
            continue
        wanted = (proven_by_hash(attempt, PackFile(attempt.id, path, entry.size, file_id), manifest)
                  if file_id in found.own else None)
        if wanted is not None and await repo.record_file(
                account_key=attempt.account_key, file_id=file_id, origin=CloudOrigin.ATTEMPT,
                kind=recorded_kind(FileKind(wanted.kind), entry.name, entry.mime_type), attempt_id=attempt.id,
                # The files of a listing the owner confirmed are numbered by it.
                manifest_index=None if note.confirmed is not None or wanted.file_index in numbered
                else wanted.file_index,
                source_rel_path=path, size=entry.size, mime_type=entry.mime_type, parent_id=entry.parent_id,
                name=entry.name) is not None:
            note.now_recorded(path, file_id)
        else:
            note.saw_foreign(path, file_id, entry.size)
    if note != InventoryNote.read(attempt.problem_detail):
        attempt.problem_detail = note.text()
    await session.flush()
