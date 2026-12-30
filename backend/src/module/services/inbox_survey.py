"""What a download that did not finish has in its inbox folder now.

``survey`` reads the cloud, out of the queue, and changes nothing. A turn
then writes what it showed (``take_in``), before it decides anything:

* a file the ledger holds and a read shows trashed, gone or moved out of the
  folder is let go of; one still there is noted where it is now, so a PURGE
  takes it from there;
* a file the ledger does not hold goes in the attempt's note, with whether it
  is under the task's root. The ones that note then proves the download's own
  (``attempt_note.unrecorded_own``, the rule the page goes by) are recorded;
* any other file is the owner's: the page names it, and no op takes it.

Whether the folder is still the download's is asked first. One the owner
renamed or moved out of the inbox is theirs with everything in it: nothing of
it is listed or recorded, the ledger lets go of the files it had there, and
the note says so for good (``InventoryNote.folder_is_owners``), so no page
offers a file of it and no look reads it again.

Not listed never means gone. A known file the listing leaves out is read by
its ID, and one no read shows (``unread``) stays as the ledger last knew it.

With ``counted`` (an answer that trashes) what is read has to be sure: a drive
error is raised, and ``Unsure`` where a counted file or the download itself may
still be there and nothing can say which file it is, or the task may still
write. Without it nothing is trashed, so the answer waits for no read: what
could not be read stays as it was last seen, and a tick reads it later
(``InboxLeftovers.look_over``).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.ledger_states import (
    AttemptState,
    CloudOrigin,
    FileKind,
    Placement,
    Seen,
)
from module.domain.models.ledger import DownloadAttempt
from module.domain.torrent_manifest import ManifestFile
from module.repositories.ledger import LedgerRepository
from module.services.attempt_note import (
    FOLDER_GONE,
    FOLDER_RELOCATED,
    FOLDER_RENAMED,
    THE_OWNERS,
    InventoryNote,
    unrecorded_own,
)
from module.services.downloader.cloud_drive import (
    CONFIRMED_GONE,
    CloudEntry,
    DriveError,
    FileStat,
)
from module.services.inbox import (
    IN_INBOX,
    PLACE_UNKNOWN,
    InboxService,
    folder_place,
    leave_folder_to_owner,
    recorded_kind,
)
from module.services.pack_view import PackFile

logger = logging.getLogger(__name__)

THE_DOWNLOAD = "the download itself"
_THEIRS = {FOLDER_RENAMED: "its folder was renamed", FOLDER_RELOCATED: "its folder left the inbox"}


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
    root: Optional[str] = None
    """The task's root: the attempt's, else the one a dropped task named
    (``InventoryNote.named_root``)."""
    root_here: bool = False
    """It was read in the folder (``InventoryNote.root_verified``)."""
    root_away: bool = False
    """It was read live somewhere else."""
    place: str = ""
    """What ``folder_place`` said of the folder."""
    left: list[tuple[PackFile, FileStat]] = field(default_factory=list)
    """The known files a read shows trashed, gone or moved out."""
    unread: list[PackFile] = field(default_factory=list)
    """The known files no read shows: they may still be there."""
    untouchable: str = ""
    """Why nothing of the folder may be trashed; "" when it may."""
    full: bool = False
    """The whole folder was read, or it is gone or the owner's: this look
    left no file out."""

    @property
    def theirs(self) -> bool:
        """The folder is the owner's now."""
        return self.place in THE_OWNERS


async def survey(service: InboxService, attempt: DownloadAttempt, known: Sequence[PackFile],
                 recorded: Collection[str], *, counted: Optional[Collection[str]] = None,
                 deadline: Optional[float] = None) -> Survey:
    """``known``: the files last known in the folder (``seen_files``);
    ``recorded``: the cloud IDs the ledger holds; ``counted``: the cloud ID
    of each file the answer may trash, None when it trashes none;
    ``deadline`` (``time.monotonic``): when such an answer stops reading."""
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
        folder = attempt.inbox_folder_id
        place = FOLDER_GONE if folder is None else await folder_place(drive, self.service.inbox, folder, attempt.id)
        if place == PLACE_UNKNOWN:
            raise DriveError(f"the folder of attempt {attempt.id} could not be read")
        found.place = place
        if found.theirs:
            found.untouchable, found.full = _THEIRS[place], True
            return
        root = found.root = attempt.root_file_id or InventoryNote.read(attempt.problem_detail).named_root()
        tree: dict[str, CloudEntry] = {}
        here = place == IN_INBOX
        if here:
            if self.counted is not None and AttemptState(attempt.state) is not AttemptState.COMPLETE:
                await self._may_trash()
            walk = await drive.walk(folder)
            tree = {e.file_id: e for _, e in walk.entries}
            found.files = {e.file_id: (path, e) for path, e in walk.entries if not e.is_folder}
            found.own = {i for i, (_, e) in found.files.items() if _under(tree, e, root)}
            found.root_here = root in tree
            if not walk.exhaustive:
                raise DriveError(f"the folder of attempt {attempt.id} is not listed in full")
        listed = {path for path, _ in found.files.values()}
        ids = {f.file_id for f in known}
        for file in known:
            if file.file_id not in found.files and not (file.file_id is None and file.path in listed):
                await self._read(file, folder if here else None)
        if here and root is not None and root not in tree and root not in ids:
            await self._read(PackFile(attempt.id, THE_DOWNLOAD, None, root), folder)
        # One known by its path alone cannot be read; it stays on the page as it was last seen.
        found.full = all(f.file_id is None for f in found.unread)

    async def _may_trash(self) -> None:
        """An abandoned download may still write into its folder."""
        writes = await self.service.task_writes(self.attempt.id)
        if writes is None:
            raise Unsure("task_unlisted", f"a/{self.attempt.id}: the task list leaves out its task, which may "
                                          "still run")
        if writes:
            self.found.untouchable = "its task still runs"

    async def _read(self, file: PackFile, folder: Optional[str]) -> None:
        """A known file no listing shows, by its ID; ``folder``: the attempt's
        while it is in the inbox."""
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise DriveError("the time to look is over")
        drive, root = self.service.drive, self.found.root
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
            self.found.root_away |= file.file_id == root and read.seen is Seen.LIVE
            return
        own: Optional[bool] = file.file_id == root
        if inside and own:
            self.found.root_here = True
        elif inside and root is not None and file.file_id not in self.recorded:
            own = await drive.is_under(file.file_id, root)
        if inside is None or own is None or read.entry.is_folder:
            self._unread(file)
            return
        path = read.entry.name if file.path == THE_DOWNLOAD else file.path
        self.found.files[file.file_id] = (path, read.entry)
        if own:
            self.found.own.add(file.file_id)

    def _unread(self, file: PackFile) -> None:
        if self.counted is not None and file.file_id not in self.recorded and (
                file.file_id in self.counted or file.file_id == self.found.root):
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


async def take_in(session: AsyncSession, found: Survey) -> InventoryNote:
    """Inside a turn: the ledger and the attempt's note, returned as written,
    say what the survey showed. A file the note proved the download's own and
    that left since is recorded too, let go of at once: an answer that counted
    it can say so, and no other file takes its place. A folder that is the
    owner's now takes in nothing: the ledger lets go of what it had there."""
    repo = LedgerRepository(session)
    attempt = await session.get(DownloadAttempt, found.attempt_id, populate_existing=True)
    rows = {f.file_id: f for f in await repo.files_of_attempt(attempt.id)}
    known = await repo.manifest(attempt.info_hash)
    manifest = None if known is None else known[1]
    note = InventoryNote.read(attempt.problem_detail)
    if found.theirs:
        note.end_folder(found.place)
        attempt.problem_detail = note.text()
        await leave_folder_to_owner(session, attempt.id)
        await session.flush()
        return note

    async def record(file_id: str, path: str, entry: Optional[CloudEntry], wanted: Optional[ManifestFile]) -> None:
        name = entry.name if entry else path.rsplit("/", 1)[-1]
        mime = entry.mime_type if entry else None
        row = await repo.record_file(
            account_key=attempt.account_key, file_id=file_id, origin=CloudOrigin.ATTEMPT,
            kind=recorded_kind(FileKind.UNKNOWN if wanted is None else wanted.kind, name, mime),
            attempt_id=attempt.id, manifest_index=None if wanted is None else wanted.index, source_rel_path=path,
            size=entry.size if entry and entry.size is not None else wanted.size if wanted else None, mime_type=mime,
            parent_id=entry.parent_id if entry else None, name=name)
        if row is not None:
            rows[file_id] = row
            note.now_recorded(file_id)

    gone, own = [], unrecorded_own(attempt, rows.values(), manifest)
    for file, read in found.left:
        if file.file_id in own:
            await record(file.file_id, file.path, read.entry, own[file.file_id])
        row = rows.get(file.file_id)
        if row is None:
            gone.append(file.file_id or file.path)
            continue
        parent, name = read.position if read.entry else (row.seen_parent_id, row.seen_name)
        await repo.release_inbox_file(row.id, read.seen, parent_id=parent, name=name)
    note.let_go_foreign(gone)
    for file_id, (path, entry) in found.files.items():
        row = rows.get(file_id)
        if row is None:
            note.saw_foreign(path, entry)
        elif Placement(row.placement) is Placement.INBOX and row.op_id is None:
            await repo.record_seen(row.id, Seen.LIVE, parent_id=entry.parent_id, name=entry.name)
    if attempt.root_file_id is None and found.root is not None and found.root == note.named_root():
        await _named_root_read(repo, attempt, note, found)
    note.root_verified |= found.root_here
    note.saw_root({file_id: entry for file_id, (_, entry) in found.files.items()}, found.own)
    attempt.problem_detail = note.text()
    own = unrecorded_own(attempt, rows.values(), manifest)
    for file_id in own.keys() & found.files.keys():
        await record(file_id, *found.files[file_id], own[file_id])
    attempt.problem_detail = note.text()
    await session.flush()
    return note


async def _named_root_read(repo: LedgerRepository, attempt: DownloadAttempt, note: InventoryNote,
                           found: Survey) -> None:
    """The survey read the root a dropped task named
    (``InventoryNote.drop_unproven``). In the folder, it and its task are the
    attempt's again, the task unless another attempt has it by now. Somewhere
    else, it never proves anything any more."""
    if found.root_away:
        note.dropped_root = None
    if not found.root_here:
        return
    attempt.root_file_id, note.dropped_root = note.dropped_root, None
    if note.dropped_task and await repo.attempt_by_task(attempt.account_key, note.dropped_task) is None:
        attempt.pikpak_task_id, note.dropped_task = note.dropped_task, None
