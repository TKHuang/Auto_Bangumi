"""The cloud drive as the file ledger sees it: files and folders by ID only.

``CloudDrive`` is what the ledger executor, the inbox and the legacy audit
call; ``PikPakDrive`` (``pikpak/drive.py``) is the real one and
``tests/fake_drive.py`` the one tests run against. Nothing calls it yet: the
existing ``DownloaderProtocol`` paths are unchanged.

The contract:

* Every write takes IDs (``file_id``, ``to_parent_id``) and returns None.
  A write that raises may still have happened, and one that returns may
  have done nothing: the caller believes only a later ``stat`` of the file
  it moved. There is no lookup by name or path that a write could act on,
  no lookup of a file by torrent hash, and no permanent delete.
* ``stat`` says ``live`` only for the file asked for, read back with that
  ID; ``confirmed_gone`` only when the drive says, for that one file, that
  it does not exist. A timeout, a throttle, a bare 404, a failed login or an
  answer it cannot read is ``not_visible``: nothing is known.
* ``walk`` and ``children`` are ``exhaustive`` only when every page of every
  folder was read with no error, no loop and no folder left deeper than the
  depth limit. A listing that is not exhaustive never says a file is absent.
* ``forget_task`` deletes the task record only, never its files.
* ``submit`` raises ``SubmitRefused`` only when the drive answered and made
  no task; any other ``DriveError`` from it leaves the outcome unknown (a
  task may exist).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Literal, Optional, Protocol, runtime_checkable
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from module.domain.ledger_states import Seen
from module.domain.torrent_manifest import ManifestError, normalize_info_hash

TaskPhase = Literal["pending", "running", "complete", "error"]
SubmitRefusal = Literal["duplicate", "rejected", "throttled"]


class DriveError(RuntimeError):
    """The drive refused a call or did not answer it. For a write, the
    change may or may not have happened; ``stat`` tells."""


class SubmitRefused(DriveError):
    """The drive answered a submit and made no task. ``reason``:
    ``duplicate`` (it already has a task of this torrent), ``rejected`` (it
    will not take this download) or ``throttled`` (not now: a rate limit or
    a login that failed)."""

    def __init__(self, reason: SubmitRefusal, message: str):
        super().__init__(message)
        self.reason: SubmitRefusal = reason


@dataclass(frozen=True)
class CloudEntry:
    file_id: str
    parent_id: str
    name: str
    is_folder: bool
    size: Optional[int]
    mime_type: Optional[str]
    complete: bool
    """The drive finished writing it (PikPak ``PHASE_TYPE_COMPLETE``)."""


@dataclass(frozen=True)
class Walk:
    root_id: str
    entries: tuple[tuple[str, CloudEntry], ...]
    """``(path relative to the root, entry)``, sorted by path then ID. A
    path joins the single-level names of the folders above the entry."""
    exhaustive: bool

    def files(self) -> tuple[tuple[str, CloudEntry], ...]:
        return tuple(item for item in self.entries if not item[1].is_folder)


@dataclass(frozen=True)
class FileStat:
    """What the drive showed of one file ID. ``entry`` is the file as read
    back: always there for ``live``, there for ``trashed`` only when the
    drive described the trashed file, never there for ``not_visible`` or
    ``confirmed_gone``."""

    seen: Seen
    entry: Optional[CloudEntry] = None

    def __post_init__(self) -> None:
        seen = Seen(self.seen)
        object.__setattr__(self, "seen", seen)
        if seen is Seen.LIVE and self.entry is None:
            raise ValueError("a live file is read back with its entry")
        if seen in (Seen.NOT_VISIBLE, Seen.CONFIRMED_GONE) and self.entry is not None:
            raise ValueError(f"a {seen.value} file has no entry")

    @property
    def position(self) -> tuple[Optional[str], Optional[str]]:
        """``(parent_id, name)`` as ``LedgerRepository.verify_step`` takes it."""
        if self.entry is None:
            return None, None
        return self.entry.parent_id, self.entry.name


NOT_VISIBLE = FileStat(Seen.NOT_VISIBLE)
CONFIRMED_GONE = FileStat(Seen.CONFIRMED_GONE)


@dataclass(frozen=True)
class TaskState:
    task_id: str
    phase: TaskPhase
    root_file_id: Optional[str]
    file_size: Optional[int]
    error_detail: str = ""
    name: Optional[str] = None
    """The task's name as the drive lists it, for the owner to tell tasks apart."""
    source_url: Optional[str] = None
    """What the task downloads (``source_of``: a magnet as sent, a web
    address without its user or password)."""
    info_hash: Optional[str] = None
    """The torrent's info-hash (40 lowercase hex) when ``source_url`` names one."""


_SECRET_PARAMS = frozenset({"password", "passwd", "pass", "pwd", "token", "access_token", "secret", "key",
                            "api_key", "apikey", "auth", "sig", "signature", "passkey"})


def info_hash_of(url: Optional[str]) -> Optional[str]:
    """The BitTorrent info-hash a magnet link names (``xt=urn:btih:``, hex or
    base32) as 40 lowercase hex; None for anything else."""
    if not isinstance(url, str) or not url.lower().startswith("magnet:?"):
        return None
    for key, value in parse_qsl(url[len("magnet:?"):], keep_blank_values=True):
        urn = value.strip()
        if key.lower() != "xt" or not urn.lower().startswith("urn:btih:"):
            continue
        try:
            return normalize_info_hash(urn[len("urn:btih:"):])
        except (ManifestError, ValueError):
            continue
    return None


def source_of(url: object) -> Optional[str]:
    """``url`` safe to show the owner: None when not a non-blank string; a
    magnet as it is; a web address without the user and password before
    its host and with the values of secret-looking query fields masked."""
    if not isinstance(url, str) or not url.strip():
        return None
    url = url.strip()
    if url.lower().startswith("magnet:"):
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    netloc = parts.netloc.rpartition("@")[2]
    query = parts.query
    if query:
        masked = []
        for item in query.split("&"):
            key, sep, value = item.partition("=")
            masked.append(f"{key}=***" if sep and key.lower() in _SECRET_PARAMS else item)
        query = "&".join(masked)
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def magnet_name(url: Optional[str]) -> Optional[str]:
    """The display name (``dn=``) a magnet link carries, if any."""
    if not isinstance(url, str) or not url.lower().startswith("magnet:?"):
        return None
    for key, value in parse_qsl(url[len("magnet:?"):], keep_blank_values=True):
        if key.lower() == "dn" and value.strip():
            return value.strip()
    return None


@runtime_checkable
class CloudDrive(Protocol):
    account_key: str

    async def ensure_folder(self, path: str) -> str:
        """The ID of the folder at ``path``, made with its parents when
        missing. The only call that takes a path. Every level is read
        afresh; two entries of one name, a file of the name, or a level not
        read in full raises ``DriveError``."""
        ...

    async def create_child_folder(self, parent_id: str, name: str) -> str:
        """A new folder ``name`` in ``parent_id``; when one of that exact
        name is already there, its ID (a rerun after a crash)."""
        ...

    async def submit(self, url: str, parent_id: str) -> TaskState:
        """An offline download of ``url`` into ``parent_id``. Raises
        ``SubmitRefused`` when the drive answered that it made no task, and
        ``DriveError`` when the outcome is unknown."""
        ...

    async def task(self, task_id: str) -> Optional[TaskState]:
        """The task, or None when the drive lists no such task."""
        ...

    async def list_tasks(self) -> list[TaskState]:
        """Every offline task the drive lists now (PikPak's list lags 1–2
        minutes and names no folder: a task missing from it may still exist,
        so it never proves whose a task is). Raises ``DriveError`` when it
        cannot be read in full or answers with an ``error_code``."""
        ...

    async def tasks_in(self, parent_id: str) -> list[TaskState]:
        """The tasks whose root file is directly in ``parent_id``. Raises
        ``DriveError`` when the tasks or the folder cannot be read in full."""
        ...

    async def forget_task(self, task_id: str) -> None: ...

    async def walk(self, folder_id: str) -> Walk: ...

    async def children(self, folder_id: str) -> Walk: ...

    async def stat(self, file_id: str) -> FileStat: ...

    async def is_under(self, file_id: str, ancestor_folder_id: str) -> Optional[bool]:
        """Whether ``ancestor_folder_id`` is among the folders above
        ``file_id``, read up the parent chain; None when a link of it is not
        live, loops, or is deeper than the depth limit. The folder the chain
        reaches is read by its own ID: True only when it is a live folder,
        None when it is not visible, False when it is trashed, gone or a
        file."""
        ...

    async def move(self, file_id: str, to_parent_id: str) -> None: ...

    async def rename(self, file_id: str, name: str) -> None: ...

    async def trash(self, file_id: str) -> None: ...

    async def untrash(self, file_id: str) -> None: ...


def account_key_for(kind: str, username: str) -> str:
    """``<kind>:<first 16 hex of sha256(username)>``: one account, never its
    name in clear."""
    digest = hashlib.sha256(username.encode("utf-8")).hexdigest()[:16]
    return f"{kind}:{digest}"


def check_name(name: str) -> str:
    """A name one level deep: not empty, not ``.`` or ``..``, no ``/``, no
    outer spaces (PikPak strips them, so the folder would get another
    name). Raises ``ValueError``."""
    if not name or name in (".", "..") or "/" in name or "\x00" in name or name != name.strip():
        raise ValueError(f"not a single folder or file name: {name!r}")
    return name


def is_plain_name(name: object) -> bool:
    try:
        return isinstance(name, str) and check_name(name) == name
    except ValueError:
        return False
