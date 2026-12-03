"""``PikPakDrive``: the ``CloudDrive`` of one PikPak account.

It shares the login of every other PikPak instance (``PikPakSession``) and
leaves ``PikPakDownloader`` as it is. Every call reads or writes by ID
through PikPak's drive API directly, so it sees PikPak's own error codes,
which pikpakapi drops:

* ``GET /drive/v1/files/<id>``: 200 with the file (``trashed`` true for one
  in the recycle bin), ``file_in_recycle_bin`` for a trashed file, and
  ``file_not_found`` for one that does not exist. Only that code is
  ``confirmed_gone``; any other answer, error or exception is
  ``not_visible``.
* A listing of a folder that does not exist may answer an empty page, so
  ``walk`` and ``children`` first read the folder itself and are
  exhaustive only when it is a live folder.
* ``files:batchMove`` with no target moves to the root, and an offline
  download with no parent goes to "My Pack", so both refuse an empty ID.

What the real drive did in the dev contract probe is in
``docs/agents/episode-versions.md``.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from module.concurrency.mutation import downloader_change, downloader_read
from module.domain.ledger_states import Seen

from ..cloud_drive import (
    CONFIRMED_GONE,
    NOT_VISIBLE,
    CloudEntry,
    DriveError,
    FileStat,
    TaskPhase,
    TaskState,
    Walk,
    account_key_for,
    check_name,
    is_plain_name,
)
from .cloud_fs import EVERY_PHASE_FILTER, MAX_FOLDER_DEPTH, CloudFs
from .session import PikPakSession, is_revoked_session
from .tasks import ALL_PHASES

logger = logging.getLogger(__name__)

FOLDER_KIND = "drive#folder"
FILE_KIND = "drive#file"
PAGE_LIMIT = 100
MAX_PAGES = 1000

GONE_ERRORS = frozenset({"file_not_found"})
"""PikPak's error codes that say, for one file ID, that no such file exists."""
TRASHED_ERRORS = frozenset({"file_in_recycle_bin"})
DUPLICATE_NAME_MARKERS = ("cannot be repeated", "file_name_duplicated", "file_duplicated_name", "already exist")

PHASES: dict[str, TaskPhase] = {
    "PHASE_TYPE_PENDING": "pending",
    "PHASE_TYPE_RUNNING": "running",
    "PHASE_TYPE_COMPLETE": "complete",
    "PHASE_TYPE_ERROR": "error",
}


def pikpak_account_key(username: str) -> str:
    return account_key_for("pikpak", username)


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _error(body: dict) -> str:
    error = body.get("error")
    return error if isinstance(error, str) else ""


def _describe(status: int, body: dict) -> str:
    return f"HTTP {status} {_error(body)} {body.get('error_description', '')}".strip()


def _entry(raw: Any) -> Optional[CloudEntry]:
    """The entry PikPak described, or None when a field it needs is missing
    or malformed."""
    if not isinstance(raw, dict):
        return None
    file_id, name, kind = raw.get("id"), raw.get("name"), raw.get("kind")
    parent_id = raw.get("parent_id", "")
    if not isinstance(file_id, str) or not file_id or kind not in (FILE_KIND, FOLDER_KIND):
        return None
    if not isinstance(name, str) or not name or not isinstance(parent_id, str):
        return None
    mime = raw.get("mime_type")
    return CloudEntry(
        file_id=file_id,
        parent_id=parent_id,
        name=name,
        is_folder=kind == FOLDER_KIND,
        size=None if kind == FOLDER_KIND else _int(raw.get("size")),
        mime_type=mime if isinstance(mime, str) and mime else None,
        complete=raw.get("phase") == "PHASE_TYPE_COMPLETE",
    )


def task_state(raw: dict) -> Optional[TaskState]:
    """A PikPak offline task as a ``TaskState``; None without an ID. A phase
    PikPak names otherwise is ``pending``: not finished, not failed."""
    task_id = raw.get("id")
    if not isinstance(task_id, str) or not task_id:
        return None
    root = raw.get("file_id")
    params = raw.get("params") if isinstance(raw.get("params"), dict) else {}
    detail = params.get("error_detail") or raw.get("message") or ""
    phase = PHASES.get(raw.get("phase", ""), "pending")
    return TaskState(
        task_id=task_id,
        phase=phase,
        root_file_id=root if isinstance(root, str) and root else None,
        file_size=_int(raw.get("file_size")),
        error_detail=str(detail) if phase == "error" else "",
    )


class PikPakDrive:
    """``CloudDrive`` over one ``PikPakSession``."""

    def __init__(self, session: PikPakSession, account_key: str, *, max_depth: int = MAX_FOLDER_DEPTH):
        self._session = session
        self.account_key = account_key
        self.max_depth = max_depth

    @property
    def _client(self):
        return self._session.client

    async def _request(self, method: str, path: str, *, params: Optional[dict] = None,
                       body: Optional[dict] = None) -> tuple[int, dict]:
        """One call to ``/drive/v1/<path>``: its status and JSON object
        (empty when it sent none). A revoked session is logged in again once,
        through the shared session, and the call sent again. Raises only
        what the transport raises."""
        await self._session.ensure_valid_token()
        recovered = False
        while True:
            client = self._client
            response = await client.httpx_client.request(
                method,
                f"https://{client.PIKPAK_API_HOST}/drive/v1/{path}",
                params=params,
                json=body,
                headers=client.get_headers(),
            )
            try:
                answer = response.json()
            except ValueError:
                answer = {}
            if not isinstance(answer, dict):
                answer = {"error": "malformed_answer"}
            if not recovered and _error(answer):
                described = RuntimeError(_describe(response.status_code, answer))
                if is_revoked_session(described):
                    recovered = True
                    await self._session.recover_revoked_session(described)
                    continue
            return response.status_code, answer

    async def _write(self, method: str, path: str, *, params: Optional[dict] = None,
                     body: Optional[dict] = None) -> dict:
        try:
            status, answer = await self._request(method, path, params=params, body=body)
        except Exception as e:
            raise DriveError(f"PikPak {method} {path}: {e}") from e
        if status != 200 or _error(answer):
            raise DriveError(f"PikPak {method} {path}: {_describe(status, answer)}")
        return answer

    # Folders

    @downloader_change
    async def ensure_folder(self, path: str) -> str:
        await self._session.ensure_valid_token()
        fs = CloudFs(self._client)
        try:
            folder_id = await fs.get_or_create_folder(path)
        except Exception as e:
            raise DriveError(f"PikPak could not make folder {path}: {e}") from e
        if not folder_id:
            raise DriveError(f"PikPak made no folder for {path!r}")
        return folder_id

    @downloader_change
    async def create_child_folder(self, parent_id: str, name: str) -> str:
        _require_id(parent_id)
        check_name(name)
        try:
            status, answer = await self._request(
                "POST", "files", body={"kind": FOLDER_KIND, "name": name, "parent_id": parent_id}
            )
        except Exception as e:
            raise DriveError(f"PikPak could not make folder {name!r} in {parent_id}: {e}") from e
        made = _entry(answer.get("file"))
        if status == 200 and not _error(answer) and made is not None:
            if not made.is_folder or made.name != name or made.parent_id != parent_id:
                raise DriveError(f"PikPak made {made} for folder {name!r} in {parent_id}")
            return made.file_id
        described = _describe(status, answer)
        if not any(marker in described.lower() for marker in DUPLICATE_NAME_MARKERS):
            raise DriveError(f"PikPak could not make folder {name!r} in {parent_id}: {described}")
        listing = await self.children(parent_id)
        found = [e for _, e in listing.entries if e.is_folder and e.name == name]
        if not listing.exhaustive or len(found) != 1:
            raise DriveError(f"PikPak says {name!r} is taken in {parent_id} but lists {len(found)} such folders")
        return found[0].file_id

    # Tasks

    @downloader_change
    async def submit(self, url: str, parent_id: str) -> TaskState:
        _require_id(parent_id)
        answer = await self._write("POST", "files", body={
            "kind": FILE_KIND,
            "name": None,
            "upload_type": "UPLOAD_TYPE_URL",
            "url": {"url": url},
            "folder_type": "",
            "parent_id": parent_id,
        })
        task = task_state(answer.get("task") or {})
        if task is None:
            raise DriveError(f"PikPak answered no task for an offline download into {parent_id}")
        return task

    async def _tasks(self) -> list[TaskState]:
        tasks: list[TaskState] = []
        token: Optional[str] = None
        tokens: set[str] = set()
        for _ in range(MAX_PAGES):
            params = {
                "type": "offline",
                "thumbnail_size": "SIZE_SMALL",
                "limit": 10000,
                "page_token": token,
                "filters": json.dumps({"phase": {"in": ",".join(ALL_PHASES)}}),
                "with": "reference_resource",
            }
            try:
                status, page = await self._request("GET", "tasks", params=params)
            except Exception as e:
                raise DriveError(f"PikPak could not list tasks: {e}") from e
            raw = page.get("tasks")
            if status != 200 or _error(page) or not isinstance(raw, list):
                raise DriveError(f"PikPak could not list tasks: {_describe(status, page)}")
            tasks.extend(t for t in map(task_state, (r for r in raw if isinstance(r, dict))) if t is not None)
            token = page.get("next_page_token") or None
            if token is None:
                return tasks
            if token in tokens:
                raise DriveError("PikPak repeated a page token listing tasks")
            tokens.add(token)
        raise DriveError(f"PikPak listed more than {MAX_PAGES} pages of tasks")

    @downloader_read
    async def task(self, task_id: str) -> Optional[TaskState]:
        _require_id(task_id)
        found = [t for t in await self._tasks() if t.task_id == task_id]
        return found[0] if found else None

    @downloader_read
    async def tasks_in(self, parent_id: str) -> list[TaskState]:
        _require_id(parent_id)
        tasks = await self._tasks()
        listing = await self.children(parent_id)
        if not listing.exhaustive:
            raise DriveError(f"PikPak could not list folder {parent_id} in full")
        held = {entry.file_id for _, entry in listing.entries}
        return sorted((t for t in tasks if t.root_file_id in held), key=lambda t: t.task_id)

    @downloader_change
    async def forget_task(self, task_id: str) -> None:
        _require_id(task_id)
        await self._write("DELETE", "tasks", params={"task_ids": task_id, "delete_files": "false"})

    # Reading files

    @downloader_read
    async def stat(self, file_id: str) -> FileStat:
        _require_id(file_id)
        try:
            status, answer = await self._request("GET", f"files/{file_id}")
        except Exception as e:
            logger.debug(f"[PikPak] stat {file_id}: {e}")
            return NOT_VISIBLE
        error = _error(answer)
        if status in (400, 404) and error in GONE_ERRORS:
            return CONFIRMED_GONE
        if status in (400, 404) and error in TRASHED_ERRORS:
            return FileStat(Seen.TRASHED)
        if status != 200 or error:
            return NOT_VISIBLE
        entry = _entry(answer)
        if entry is None or entry.file_id != file_id:
            return NOT_VISIBLE
        trashed = answer.get("trashed")
        if trashed is True:
            return FileStat(Seen.TRASHED, entry)
        if trashed not in (False, None):
            return NOT_VISIBLE
        return FileStat(Seen.LIVE, entry)

    async def _page(self, folder_id: str, token: Optional[str]) -> Optional[dict]:
        params = {
            "parent_id": folder_id,
            "thumbnail_size": "SIZE_SMALL",
            "limit": PAGE_LIMIT,
            "with_audit": "true",
            "page_token": token,
            "filters": EVERY_PHASE_FILTER,
        }
        try:
            status, page = await self._request("GET", "files", params=params)
        except Exception as e:
            logger.debug(f"[PikPak] list {folder_id}: {e}")
            return None
        if status != 200 or _error(page) or not isinstance(page.get("files"), list):
            return None
        return page

    async def _list(self, folder_id: str) -> tuple[list[CloudEntry], bool]:
        """Every entry directly in ``folder_id`` that PikPak described well,
        and whether every page was read and every entry was such a one."""
        entries: list[CloudEntry] = []
        complete = True
        token: Optional[str] = None
        tokens: set[str] = set()
        for _ in range(MAX_PAGES):
            page = await self._page(folder_id, token)
            if page is None:
                return entries, False
            for raw in page["files"]:
                entry = _entry(raw)
                if (entry is None or raw.get("trashed") is True or entry.parent_id != folder_id
                        or not is_plain_name(entry.name)):
                    complete = False
                    continue
                entries.append(entry)
            token = page.get("next_page_token") or None
            if token is None:
                return entries, complete
            if token in tokens:
                return entries, False
            tokens.add(token)
        return entries, False

    async def _live_folder(self, folder_id: str) -> bool:
        found = await self.stat(folder_id)
        return found.seen is Seen.LIVE and found.entry is not None and found.entry.is_folder

    @downloader_read
    async def children(self, folder_id: str) -> Walk:
        _require_id(folder_id)
        if not await self._live_folder(folder_id):
            return Walk(folder_id, (), False)
        entries, complete = await self._list(folder_id)
        return _walk(folder_id, [(e.name, e) for e in entries], complete)

    @downloader_read
    async def walk(self, folder_id: str) -> Walk:
        _require_id(folder_id)
        if not await self._live_folder(folder_id):
            return Walk(folder_id, (), False)
        found: list[tuple[str, CloudEntry]] = []
        visited = {folder_id}
        complete = True
        pending: list[tuple[str, str, int]] = [(folder_id, "", 0)]
        while pending:
            current, prefix, depth = pending.pop()
            entries, listed = await self._list(current)
            complete = complete and listed
            for entry in entries:
                path = f"{prefix}{entry.name}"
                if entry.file_id in visited:
                    complete = False
                    continue
                visited.add(entry.file_id)
                found.append((path, entry))
                if entry.is_folder:
                    if depth + 1 > self.max_depth:
                        complete = False
                        continue
                    pending.append((entry.file_id, f"{path}/", depth + 1))
        return _walk(folder_id, found, complete)

    @downloader_read
    async def is_under(self, file_id: str, ancestor_folder_id: str) -> Optional[bool]:
        _require_id(file_id)
        _require_id(ancestor_folder_id)
        current, seen = file_id, {file_id}
        for _ in range(self.max_depth + 1):
            found = await self.stat(current)
            if found.seen is not Seen.LIVE or found.entry is None:
                return None
            parent = found.entry.parent_id
            if parent == ancestor_folder_id:
                return True
            if not parent:
                return False
            if parent in seen:
                return None
            seen.add(parent)
            current = parent
        return None

    # Writing files

    @downloader_change
    async def move(self, file_id: str, to_parent_id: str) -> None:
        _require_id(file_id)
        _require_id(to_parent_id)
        await self._write("POST", "files:batchMove", body={"ids": [file_id], "to": {"parent_id": to_parent_id}})

    @downloader_change
    async def rename(self, file_id: str, name: str) -> None:
        """PikPak refuses a rename to the name the file has ("not changed");
        that is the rename a rerun after a crash sends, so it returns."""
        _require_id(file_id)
        check_name(name)
        try:
            await self._write("PATCH", f"files/{file_id}", body={"name": name})
        except DriveError as e:
            if "not changed" not in str(e).lower():
                raise

    @downloader_change
    async def trash(self, file_id: str) -> None:
        _require_id(file_id)
        await self._write("POST", "files:batchTrash", body={"ids": [file_id]})

    @downloader_change
    async def untrash(self, file_id: str) -> None:
        _require_id(file_id)
        await self._write("POST", "files:batchUntrash", body={"ids": [file_id]})


def _require_id(value: str) -> None:
    """An ID PikPak gave: never empty (the root, "My Pack"), never a path."""
    if not isinstance(value, str) or not value or "/" in value or value != value.strip():
        raise ValueError(f"not a PikPak ID: {value!r}")


def _walk(root_id: str, found: list[tuple[str, CloudEntry]], complete: bool) -> Walk:
    return Walk(root_id, tuple(sorted(found, key=lambda item: (item[0], item[1].file_id))), complete)
