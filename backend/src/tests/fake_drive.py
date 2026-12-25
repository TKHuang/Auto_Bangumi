"""An in-memory ``CloudDrive`` that fails the ways PikPak does.

A tree of files and folders by ID (IDs are never reused), a recycle bin,
offline tasks a test finishes with ``finish_task``, and every write in
``write_calls``. The failures a test can switch on:

* ``move_name_policy`` and ``rename_name_policy``: what a move, or a rename,
  onto a taken name does: ``auto_suffix`` (the drive renames it
  ``name(1).mkv``), ``reject`` (it raises and nothing moves) or
  ``allow_duplicate`` (two files, one name). The defaults are PikPak's,
  probed 2026-12-03: a move gets ``(1)``, a rename is refused. A new folder
  and an untrash follow the rename and the move policy.
  ``name_policy`` sets both.
* ``omit(file_id, listings=None)``: listings leave the file out and still
  say exhaustive, as PikPak's listing once did (#5), for good or for the
  next ``listings`` listings. ``break_listing(folder_id)``: listings of the
  folder stop after ``after`` entries and say not exhaustive.
* A submitted task names its root file at once, as PikPak's does; until
  ``finish_task`` writes it, ``stat`` of that ID is ``confirmed_gone`` (a
  real 404 ``file_not_found`` in the first second). ``gone_after_finish``:
  that many more stats of a finished root still say ``confirmed_gone``.
* ``stale_tasks(task_id, reads)`` freezes what ``task`` and ``tasks_in``
  answer for the task for the next ``reads`` reads, as PikPak's task list
  lags 1–2 minutes; ``stale_task_reads``: every ``finish_task`` does so.
* ``ghost_after_trash``: after ``trash``, the next ``n`` stats of the file
  still answer ``live`` (its old entry) or ``not_visible``.
* ``blind(file_id, n)``: the next ``n`` stats answer ``not_visible`` (a 404,
  a timeout, a throttle). ``vanish(file_id)``: the file is deleted for good,
  ``confirmed_gone``.
* ``fail_next_write(mode)``: the next write is ``phantom`` (it happens, the
  call raises ``WriteOutcomeUnknown`` as a timeout), ``lost`` (it raises
  ``WriteOutcomeUnknown`` and never happens), ``noop`` (the call returns,
  nothing happens: accepted and never done), ``unsent`` (it raises
  ``WriteNotSent``, nothing happens) or ``refuse`` (it raises
  ``DriveError``, a refusal the drive answered, and nothing happens). A submit may also be
  refused as PikPak answers it: ``duplicate``, ``rejected`` or ``throttled`` raise
  ``SubmitRefused`` and nothing happens; ``refuse`` there is a plain
  ``DriveError``, an outcome the caller cannot tell from ``phantom``.
* ``crash_after(n)``: the n-th call from now raises ``Crash`` after it took
  effect, as a process killed before it could record the answer;
  ``on_call`` sees every call before it runs.
* ``put_file`` / ``put_folder``: a file nobody's ledger knows (the owner's,
  another program's), for example under the name a step is about to take.
* ``move_lag``: a move lands only at the ``move_lag``-th ``stat`` of the
  file after it (PikPak's ``batchMove`` answers at once and moves 1–2 s
  later); the name it gets is chosen when it lands. Every move sent keeps
  its own landing, by file ID wherever the file is then (no source check,
  no merging): ``late_moves`` counts those still to land, ``land_now``
  lands them, and ``overlapping_writes`` lists each write of a file sent
  while a move of it was still to land.
"""

from __future__ import annotations

import itertools
import posixpath
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal, Optional

from module.concurrency.mutation import downloader_change, downloader_read
from module.domain.ledger_states import Seen
from module.services.downloader.cloud_drive import (
    CONFIRMED_GONE,
    NOT_VISIBLE,
    CloudEntry,
    DriveError,
    FileStat,
    SubmitRefused,
    TaskPhase,
    TaskState,
    Walk,
    WriteNotSent,
    WriteOutcomeUnknown,
    check_name,
)

NamePolicy = Literal["auto_suffix", "reject", "allow_duplicate"]
WriteFailure = Literal["phantom", "lost", "noop", "unsent", "refuse", "duplicate", "rejected", "throttled"]
SUBMIT_REFUSALS = ("duplicate", "rejected", "throttled")
ROOT = ""


class Crash(Exception):
    """The process died right after a drive call took effect."""


@dataclass
class Node:
    file_id: str
    parent_id: str
    name: str
    is_folder: bool
    size: Optional[int] = None
    mime_type: Optional[str] = None
    complete: bool = True
    trashed: bool = False
    gone: bool = False

    def entry(self) -> CloudEntry:
        return CloudEntry(self.file_id, self.parent_id, self.name, self.is_folder, self.size, self.mime_type,
                          self.complete)


@dataclass
class Task:
    task_id: str
    url: str
    parent_id: str
    phase: TaskPhase = "pending"
    root_file_id: Optional[str] = None
    file_size: Optional[int] = None
    error_detail: str = ""

    def state(self) -> TaskState:
        return TaskState(self.task_id, self.phase, self.root_file_id, self.file_size, self.error_detail)


def suffixed(name: str, n: int) -> str:
    """PikPak's ``name(1).mkv`` for the n-th name taken."""
    stem, extension = posixpath.splitext(name)
    return f"{stem}({n}){extension}"


class FakeDrive:
    def __init__(self, account_key: str = "fake:0000000000000000", *, name_policy: Optional[NamePolicy] = None,
                 move_name_policy: NamePolicy = "auto_suffix", rename_name_policy: NamePolicy = "reject",
                 max_depth: int = 20):
        self.account_key = account_key
        self.move_name_policy: NamePolicy = move_name_policy
        self.rename_name_policy: NamePolicy = rename_name_policy
        if name_policy is not None:
            self.name_policy = name_policy
        self.max_depth = max_depth
        self.gone_after_finish = 0
        self.stale_task_reads = 0
        self._gone_reads: dict[str, int] = {}
        self._stale: dict[str, tuple[int, TaskState]] = {}
        self.nodes: dict[str, Node] = {}
        self.tasks: dict[str, Task] = {}
        self.write_calls: list[tuple[str, tuple]] = []
        self.calls: list[tuple[str, tuple]] = []
        self.on_call: Optional[Callable[[str, tuple], None]] = None
        self._ids = itertools.count(1)
        self._omitted: dict[str, Optional[int]] = {}
        self._broken: dict[str, int] = {}
        self._blind: dict[str, int] = {}
        self._ghosts: dict[str, tuple[int, Seen, CloudEntry]] = {}
        self.ghost_after_trash: Optional[tuple[int, Seen]] = None
        self._write_failures: list[WriteFailure] = []
        self._crash_in: Optional[int] = None
        self.move_lag = 0
        self._lagging: dict[str, list[tuple[int, Callable[[], None]]]] = {}
        self.overlapping_writes: list[tuple[str, tuple]] = []

    @property
    def name_policy(self) -> Optional[NamePolicy]:
        """The policy of both moves and renames; None when they differ."""
        return self.move_name_policy if self.move_name_policy == self.rename_name_policy else None

    @name_policy.setter
    def name_policy(self, policy: NamePolicy) -> None:
        self.move_name_policy = self.rename_name_policy = policy

    # Test controls

    def new_id(self, prefix: str = "F") -> str:
        return f"{prefix}{next(self._ids):06d}"

    def put_folder(self, parent_id: str, name: str) -> str:
        return self._add(parent_id, name, is_folder=True)

    def put_file(self, parent_id: str, name: str, size: Optional[int] = 1000, mime_type: Optional[str] = None,
                 complete: bool = True) -> str:
        return self._add(parent_id, name, is_folder=False, size=size, mime_type=mime_type, complete=complete)

    def _add(self, parent_id: str, name: str, *, file_id: Optional[str] = None, **fields) -> str:
        if parent_id != ROOT:
            self._live_folder_or_raise(parent_id)
        node = Node(file_id or self.new_id("D" if fields.get("is_folder") else "F"), parent_id, name, **fields)
        self.nodes[node.file_id] = node
        return node.file_id

    def omit(self, file_id: str, listings: Optional[int] = None) -> None:
        """Leave the file out of listings: for good, or of the next ``listings``."""
        self._omitted[file_id] = listings

    def unomit(self, file_id: str) -> None:
        self._omitted.pop(file_id, None)

    def break_listing(self, folder_id: str, after: int = 0) -> None:
        self._broken[folder_id] = after

    def mend_listing(self, folder_id: str) -> None:
        self._broken.pop(folder_id, None)

    def blind(self, file_id: str, times: int = 1) -> None:
        self._blind[file_id] = times

    def ghosts_end(self) -> None:
        """Every trashed file reads as trashed from now on."""
        self._ghosts.clear()

    def vanish(self, file_id: str) -> None:
        self.nodes[file_id].gone = True

    def fail_next_write(self, mode: WriteFailure) -> None:
        self._write_failures.append(mode)

    def late_moves(self, file_id: str) -> int:
        """The moves of the file sent and still to land."""
        return len(self._lagging.get(file_id, ()))

    def land_now(self, file_id: str) -> None:
        """Land every move of the file still to land, oldest first."""
        for _, land in self._lagging.pop(file_id, []):
            land()

    def crash_after(self, calls: int) -> None:
        """The ``calls``-th drive call from now raises ``Crash`` once it
        took effect (1: the next one)."""
        self._crash_in = calls

    def stale_tasks(self, task_id: str, reads: int) -> None:
        """The next ``reads`` reads of the task list show the task as it is now."""
        self._stale[task_id] = (reads, self.tasks[task_id].state())

    def start_task(self, task_id: str) -> None:
        self.tasks[task_id].phase = "running"

    def fail_task(self, task_id: str, detail: str = "download failed") -> None:
        task = self.tasks[task_id]
        task.phase, task.error_detail = "error", detail

    def finish_task(self, task_id: str, files: dict[str, int | tuple[int, Optional[str]]],
                    root_name: Optional[str] = None) -> str:
        """Write the task's files into its folder: one file directly, several
        under a folder ``root_name``. Paths may hold subfolders. Returns the
        task's root file ID: the one it named when submitted."""
        task = self.tasks[task_id]
        if self.stale_task_reads:
            self.stale_tasks(task_id, self.stale_task_reads)
        named = task.root_file_id if task.root_file_id not in self.nodes else None
        if len(files) == 1 and root_name is None:
            (path, spec), = files.items()
            size, mime = spec if isinstance(spec, tuple) else (spec, None)
            root = self._add(task.parent_id, posixpath.basename(path), file_id=named, is_folder=False, size=size,
                             mime_type=mime)
        else:
            root = self._add(task.parent_id, root_name or "download", file_id=named, is_folder=True)
            for path, spec in files.items():
                size, mime = spec if isinstance(spec, tuple) else (spec, None)
                folder = root
                *dirs, name = path.split("/")
                for part in dirs:
                    folder = self._child_named(folder, part, folder=True) or self._add(folder, part, is_folder=True)
                self._add(folder, name, is_folder=False, size=size, mime_type=mime)
        task.phase, task.root_file_id = "complete", root
        if self.gone_after_finish:
            self._gone_reads[root] = self.gone_after_finish
        task.file_size = sum((s[0] if isinstance(s, tuple) else s) for s in files.values())
        return root

    def live(self, file_id: str) -> Node:
        node = self.nodes[file_id]
        assert not node.gone and not self._trashed(node), f"{file_id} is not live"
        return node

    def path_of(self, file_id: str) -> str:
        parts, node = [], self.nodes[file_id]
        while True:
            parts.append(node.name)
            if node.parent_id == ROOT:
                return "/" + "/".join(reversed(parts))
            node = self.nodes[node.parent_id]

    def names_in(self, folder_id: str) -> list[str]:
        return sorted(n.name for n in self._kids(folder_id))

    # Internals

    def _trashed(self, node: Node) -> bool:
        seen = {node.file_id}
        while True:
            if node.trashed:
                return True
            if node.parent_id == ROOT or node.parent_id in seen:
                return False
            seen.add(node.parent_id)
            node = self.nodes[node.parent_id]

    def _is_live(self, file_id: str) -> bool:
        node = self.nodes.get(file_id)
        return node is not None and not node.gone and not self._trashed(node)

    def _live_folder_or_raise(self, folder_id: str) -> Node:
        node = self.nodes.get(folder_id)
        if node is None or node.gone or self._trashed(node) or not node.is_folder:
            raise DriveError(f"file_not_found: no folder {folder_id}")
        return node

    def _kids(self, folder_id: str) -> list[Node]:
        return [n for n in self.nodes.values() if n.parent_id == folder_id and not n.gone and not n.trashed]

    def _child_named(self, folder_id: str, name: str, *, folder: Optional[bool] = None,
                     besides: Optional[str] = None) -> Optional[str]:
        for n in self._kids(folder_id):
            if n.name == name and n.file_id != besides and (folder is None or n.is_folder == folder):
                return n.file_id
        return None

    def _folder_for(self, parent_id: str, name: str) -> str:
        """The folder ``name`` in ``parent_id``, made when missing. A file of
        that name refuses the folder when renames are refused."""
        if self.rename_name_policy == "reject" and self._child_named(parent_id, name, folder=False) is not None:
            raise DriveError(f"file_name_duplicated: {name!r} is a file in {parent_id or '/'}")
        return self._child_named(parent_id, name, folder=True) or self._add(parent_id, name, is_folder=True)

    def _free_name(self, folder_id: str, name: str, file_id: str, policy: NamePolicy) -> str:
        """The name the file gets in ``folder_id`` under ``policy``."""
        if self._child_named(folder_id, name, besides=file_id) is None or policy == "allow_duplicate":
            return name
        if policy == "reject":
            raise DriveError(f"file_name_duplicated: {name!r} is taken in {folder_id}")
        n = 1
        while self._child_named(folder_id, suffixed(name, n), besides=file_id) is not None:
            n += 1
        return suffixed(name, n)

    def _record(self, name: str, args: tuple, *, write: bool) -> None:
        self.calls.append((name, args))
        if write:
            self.write_calls.append((name, args))
        if self.on_call is not None:
            self.on_call(name, args)

    def _after(self) -> None:
        if self._crash_in is None:
            return
        self._crash_in -= 1
        if self._crash_in == 0:
            self._crash_in = None
            raise Crash("crashed after a drive call took effect")

    def _write(self, name: str, args: tuple, apply: Callable[[], None]) -> None:
        self._record(name, args, write=True)
        if name in ("move", "rename", "trash", "untrash") and self._lagging.get(args[0]):
            self.overlapping_writes.append((name, args))
        mode = self._write_failures.pop(0) if self._write_failures else None
        if mode in SUBMIT_REFUSALS:
            if name == "submit":
                raise SubmitRefused(mode, f"{name} refused: {mode}")
            mode = "refuse"
        if mode == "refuse":
            raise DriveError(f"{name} refused")
        if mode == "unsent":
            raise WriteNotSent(f"{name} never left")
        if mode == "lost":
            raise WriteOutcomeUnknown(f"{name} timed out and never happened")
        if mode != "noop":
            apply()
        self._after()
        if mode == "phantom":
            raise WriteOutcomeUnknown(f"{name} timed out")

    def _read(self, name: str, args: tuple) -> None:
        self._record(name, args, write=False)

    # CloudDrive

    @downloader_change
    async def ensure_folder(self, path: str) -> str:
        """As ``PikPakDrive``: two folders of a name or a file of it at any
        level raise."""
        parts = [check_name(p) for p in path.split("/") if p]
        if not parts:
            raise DriveError(f"no folder for {path!r}")
        made: list[str] = []

        def apply() -> None:
            folder = ROOT
            for part in parts:
                named = [n for n in self._kids(folder) if n.name == part]
                if len(named) > 1 or (named and not named[0].is_folder):
                    raise DriveError(f"{len(named)} entries named {part!r} in {folder or '/'}, not one folder")
                folder = named[0].file_id if named else self._add(folder, part, is_folder=True)
            made.append(folder)

        self._write("ensure_folder", (path,), apply)
        if not made:
            raise DriveError(f"no folder made for {path!r}")
        return made[0]

    @downloader_read
    async def find_folder(self, path: str) -> Optional[str]:
        """As ``PikPakDrive``: ``ensure_folder``'s reads, nothing made."""
        parts = [check_name(p) for p in path.split("/") if p]
        if not parts:
            raise DriveError(f"no folder for {path!r}")
        self._read("find_folder", (path,))
        folder = ROOT
        for part in parts:
            named = [n for n in self._kids(folder) if n.name == part]
            if len(named) > 1 or (named and not named[0].is_folder):
                raise DriveError(f"{len(named)} entries named {part!r} in {folder or '/'}, not one folder")
            if not named:
                self._after()
                return None
            folder = named[0].file_id
        self._after()
        return folder

    @downloader_change
    async def create_child_folder(self, parent_id: str, name: str) -> str:
        check_name(name)
        made: list[str] = []

        def apply() -> None:
            self._live_folder_or_raise(parent_id)
            made.append(self._folder_for(parent_id, name))

        self._write("create_child_folder", (parent_id, name), apply)
        if not made:
            raise DriveError(f"no folder {name!r} made in {parent_id}")
        return made[0]

    @downloader_change
    async def submit(self, url: str, parent_id: str) -> TaskState:
        made: list[Task] = []

        def apply() -> None:
            self._live_folder_or_raise(parent_id)
            task = Task(self.new_id("T"), url, parent_id, root_file_id=self.new_id("F"))
            self.tasks[task.task_id] = task
            made.append(task)

        self._write("submit", (url, parent_id), apply)
        if not made:
            raise DriveError("no task made")
        return made[0].state()

    def _listed(self, task: Task) -> TaskState:
        """The task as the task list shows it: a stale copy while one lasts."""
        stale = self._stale.get(task.task_id)
        if stale is None:
            return task.state()
        left, state = stale
        if left > 1:
            self._stale[task.task_id] = (left - 1, state)
        else:
            del self._stale[task.task_id]
        return state

    @downloader_read
    async def task(self, task_id: str) -> Optional[TaskState]:
        self._read("task", (task_id,))
        task = self.tasks.get(task_id)
        self._after()
        return self._listed(task) if task else None

    @downloader_read
    async def list_tasks(self) -> list[TaskState]:
        """Not counted by ``crash_after``: it changes nothing, so a crash
        after it is the crash before the send that ``crash_after`` already
        reaches after the folder's listing."""
        self._read("list_tasks", ())
        return [task.state() for task in self.tasks.values()]

    @downloader_read
    async def tasks_in(self, parent_id: str) -> list[TaskState]:
        self._read("tasks_in", (parent_id,))
        listing = self._listing(parent_id, recursive=False)
        if not listing.exhaustive:
            raise DriveError(f"cannot list {parent_id} in full")
        held = {entry.file_id for _, entry in listing.entries}
        self._after()
        listed = [self._listed(t) for t in self.tasks.values()]
        return sorted((t for t in listed if t.root_file_id in held), key=lambda t: t.task_id)

    @downloader_change
    async def forget_task(self, task_id: str) -> None:
        self._write("forget_task", (task_id,), lambda: self.tasks.pop(task_id, None))

    def _listing(self, folder_id: str, *, recursive: bool) -> Walk:
        if not self._is_live(folder_id) or not self.nodes[folder_id].is_folder:
            return Walk(folder_id, (), False)
        hidden = set(self._omitted)
        for file_id, left in list(self._omitted.items()):
            if left is not None:
                if left > 1:
                    self._omitted[file_id] = left - 1
                else:
                    del self._omitted[file_id]
        found: list[tuple[str, CloudEntry]] = []
        complete = True
        pending = [(folder_id, "", 0)]
        while pending:
            current, prefix, depth = pending.pop()
            kids = sorted(self._kids(current), key=lambda n: n.file_id)
            if current in self._broken:
                kids, complete = kids[: self._broken[current]], False
            for node in kids:
                if node.file_id in hidden:
                    continue
                path = prefix + node.name
                found.append((path, node.entry()))
                if recursive and node.is_folder:
                    if depth + 1 > self.max_depth:
                        complete = False
                    else:
                        pending.append((node.file_id, path + "/", depth + 1))
        return Walk(folder_id, tuple(sorted(found, key=lambda item: (item[0], item[1].file_id))), complete)

    @downloader_read
    async def walk(self, folder_id: str) -> Walk:
        self._read("walk", (folder_id,))
        listing = self._listing(folder_id, recursive=True)
        self._after()
        return listing

    @downloader_read
    async def children(self, folder_id: str) -> Walk:
        self._read("children", (folder_id,))
        listing = self._listing(folder_id, recursive=False)
        self._after()
        return listing

    def _stat(self, file_id: str) -> FileStat:
        lagging = self._lagging.pop(file_id, None)
        if lagging:
            later = [(left - 1, land) for left, land in lagging if left > 1]
            if later:
                self._lagging[file_id] = later
            for left, land in lagging:
                if left <= 1:
                    land()
        if self._blind.get(file_id):
            self._blind[file_id] -= 1
            return NOT_VISIBLE
        ghost = self._ghosts.get(file_id)
        if ghost is not None:
            left, seen, entry = ghost
            if left > 1:
                self._ghosts[file_id] = (left - 1, seen, entry)
            else:
                del self._ghosts[file_id]
            return FileStat(Seen.LIVE, entry) if seen is Seen.LIVE else NOT_VISIBLE
        if self._gone_reads.get(file_id):
            self._gone_reads[file_id] -= 1
            return CONFIRMED_GONE
        node = self.nodes.get(file_id)
        if node is None or node.gone:
            return CONFIRMED_GONE
        if self._trashed(node):
            return FileStat(Seen.TRASHED, node.entry())
        return FileStat(Seen.LIVE, node.entry())

    @downloader_read
    async def stat(self, file_id: str) -> FileStat:
        self._read("stat", (file_id,))
        found = self._stat(file_id)
        self._after()
        return found

    @downloader_read
    async def is_under(self, file_id: str, ancestor_folder_id: str) -> Optional[bool]:
        """As ``PikPakDrive``: a loop is checked first, and the folder the
        chain reaches is read by its own ID (``blind``, ``vanish`` and the
        recycle bin apply to it)."""
        self._read("is_under", (file_id, ancestor_folder_id))
        current, seen = file_id, {file_id}
        answer: Optional[bool] = None
        for _ in range(self.max_depth + 1):
            found = self._stat(current)
            if found.seen is not Seen.LIVE or found.entry is None:
                break
            parent = found.entry.parent_id
            if parent in seen:
                break
            if parent == ancestor_folder_id:
                answer = self._live_ancestor(ancestor_folder_id, seen)
                break
            if parent == ROOT:
                answer = False
                break
            seen.add(parent)
            current = parent
        self._after()
        return answer

    def _live_ancestor(self, folder_id: str, seen: set[str]) -> Optional[bool]:
        found = self._stat(folder_id)
        if found.seen is Seen.NOT_VISIBLE:
            return None
        if found.seen is not Seen.LIVE or found.entry is None or not found.entry.is_folder:
            return False
        return None if found.entry.parent_id == folder_id or found.entry.parent_id in seen else True

    def _movable(self, file_id: str) -> Node:
        node = self.nodes.get(file_id)
        if node is None or node.gone or self._trashed(node):
            raise DriveError(f"file_not_found: {file_id}")
        return node

    @downloader_change
    async def move(self, file_id: str, to_parent_id: str) -> None:
        def land() -> None:
            node = self._movable(file_id)
            self._live_folder_or_raise(to_parent_id)
            folder = to_parent_id
            while folder != ROOT:
                if folder == file_id:
                    raise DriveError(f"cannot move {file_id} into itself")
                folder = self.nodes[folder].parent_id
            if node.parent_id == to_parent_id:
                return
            node.name = self._free_name(to_parent_id, node.name, file_id, self.move_name_policy)
            node.parent_id = to_parent_id

        def apply() -> None:
            if self.move_lag:
                self._movable(file_id)
                self._live_folder_or_raise(to_parent_id)
                self._lagging.setdefault(file_id, []).append((self.move_lag, land))
            else:
                land()

        self._write("move", (file_id, to_parent_id), apply)

    @downloader_change
    async def rename(self, file_id: str, name: str) -> None:
        check_name(name)

        def apply() -> None:
            node = self._movable(file_id)
            if node.name != name:
                node.name = self._free_name(node.parent_id, name, file_id, self.rename_name_policy)

        self._write("rename", (file_id, name), apply)

    @downloader_change
    async def trash(self, file_id: str) -> None:
        def apply() -> None:
            node = self.nodes.get(file_id)
            if node is None or node.gone:
                raise DriveError(f"file_not_found: {file_id}")
            before = replace(node).entry()
            node.trashed = True
            if self.ghost_after_trash is not None:
                times, seen = self.ghost_after_trash
                self._ghosts[file_id] = (times, Seen(seen), before)

        self._write("trash", (file_id,), apply)

    @downloader_change
    async def untrash(self, file_id: str) -> None:
        def apply() -> None:
            node = self.nodes.get(file_id)
            if node is None or node.gone:
                raise DriveError(f"file_not_found: {file_id}")
            if node.trashed:
                node.name = self._free_name(node.parent_id, node.name, file_id, self.move_name_policy)
                node.trashed = False
                self._ghosts.pop(file_id, None)

        self._write("untrash", (file_id,), apply)
