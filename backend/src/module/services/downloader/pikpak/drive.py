"""``PikPakDrive``: the ``CloudDrive`` of one PikPak account.

It shares the login of every other PikPak instance (``PikPakSession``) and
leaves ``PikPakDownloader`` as it is. Every call reads or writes by ID
through PikPak's drive API directly, so it sees PikPak's own error codes,
which pikpakapi drops:

* ``GET /drive/v1/files/<id>``: 200 with the file (``trashed`` true for one
  in the recycle bin, false for a live one; any other value or none at all
  is ``not_visible``, and so is a 200 that carries an ``error_code`` other
  than 0), 400 ``file_in_recycle_bin`` (``error_code`` 9) for a trashed
  file, and 404 ``file_not_found`` (``error_code`` 5) for one that does not
  exist. Only that answer is ``confirmed_gone``; another status or
  ``error_code`` with it (16 is a failed login, and a null one is not "no
  code"), any other answer, error or exception is ``not_visible``.
* A listing of a folder that does not exist may answer an empty page, so
  ``walk`` and ``children`` first read the folder itself and are
  exhaustive only when it is a live folder; ``walk`` reads each subfolder
  the same way before it lists it. A page token that is not a string, an
  entry listed twice or a folder listed in itself is not exhaustive.
* ``ensure_folder`` reads every level of the path afresh, by listing and
  ``stat``: pikpakapi's ``path_to_id`` answers from a cache, so a folder
  moved, renamed or made again since would still be found at the path. It
  reads the whole chain from the root again before it makes a folder in a
  level it found and before it answers, so a parent moved away during the
  call (into /Bangumi, say) is never written in. An entry of another name
  that is merely not plain (a trailing space or NBSP) does not stop it.
* A finished offline task names its file; one that does not raises. The
  task list lags 1–2 minutes and its pages may be read at different times:
  a task on two pages is kept at its later phase with the root either page
  names (``_listed_again``); two roots or two finishing phases raise.
* ``files:batchMove`` with no target moves to the root, and an offline
  download with no parent goes to "My Pack", so both refuse an empty ID.
* ``submit`` is never sent twice by this class: a revoked session is
  logged in again and the submit sent again only after a 401 whose body
  is a JSON object (the login check stopped it before any write); a 5xx is
  never sent again, whatever it says. It raises ``SubmitRefused`` only for
  a 4xx (408 aside) whose body is a JSON object: a 429 or a rate-limit
  error is ``throttled``, an error naming a duplicate task ``duplicate``
  (PikPak's own words for it are not probed yet), any other (a 401 the
  login did not mend, a 403 ``permission_denied``) ``rejected``. A
  transport error, a 408, a 5xx, a 4xx it cannot read as JSON (a gateway's
  HTML 429 may come after PikPak took the task), a 200 with an
  ``error_code`` or ``error``, even beside a task, or a 200 with no task
  leaves the outcome unknown (``DriveError``).
* ``forget_task`` is done only on a 200 with no ``error`` and no
  ``error_code`` but 0, or a 404 whose ``error`` is ``task_not_found``
  (the task is gone). Any other answer raises: a 200 with a code, a 404
  for a route or a file, a bare 404, a 403 whatever it names.

What the real drive did in the dev contract probe is in
``docs/agents/episode-versions.md``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any, Optional

import httpx

from module.concurrency.mutation import downloader_change, downloader_read
from module.domain.ledger_states import Seen

from ..cloud_drive import (
    CONFIRMED_GONE,
    NOT_VISIBLE,
    CloudEntry,
    DriveError,
    FileStat,
    SubmitRefusal,
    SubmitRefused,
    TaskPhase,
    TaskState,
    Walk,
    WriteNotSent,
    WriteOutcomeUnknown,
    WriteUnauthorized,
    account_key_for,
    check_name,
    is_plain_name,
)
from .cloud_fs import EVERY_PHASE_FILTER, MAX_FOLDER_DEPTH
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
GONE_ERROR_CODES = frozenset({5})
TRASHED_ERROR_CODES = frozenset({9})
DUPLICATE_NAME_MARKERS = ("cannot be repeated", "file_name_duplicated", "file_duplicated_name", "already exist")
THROTTLED_MARKERS = ("too_many", "rate_limit", "frequen", "daily_create_limit")
DUPLICATE_TASK_MARKERS = ("task_duplicat", "duplicate_task", "task_already_exist", "task_exist")
TASK_GONE_ERRORS = frozenset({"task_not_found"})
NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
"""httpx errors raised before a request was written to a connection: no
connection was made (or none was free), so PikPak never received it."""
"""PikPak's errors that say, for a task delete, that no such task exists."""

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


def submit_refusal(status: int, body: Optional[dict]) -> Optional[SubmitRefusal]:
    """Why PikPak made no task, when its answer to a submit says so; None
    when the answer leaves it unknown whether a task was made. ``body``
    is None when the answer was not a JSON object: then nothing shows it
    came from PikPak's API rather than a proxy in front of it."""
    if not 400 <= status < 500 or status == 408 or body is None:
        return None
    words = f"{_error(body)} {body.get('error_description', '')}".lower()
    if status == 429 or any(marker in words for marker in THROTTLED_MARKERS):
        return "throttled"
    if any(marker in words for marker in DUPLICATE_TASK_MARKERS):
        return "duplicate"
    return "rejected"


def _error_code_in(body: dict, allowed: frozenset[int]) -> bool:
    """No ``error_code`` key, or an integer one among ``allowed``; a null
    one is not "no code"."""
    if "error_code" not in body:
        return True
    code = body["error_code"]
    return type(code) is int and code in allowed


def _no_error_code(body: dict) -> bool:
    """A plain answer: no ``error_code``, or an empty or zero one."""
    code = body.get("error_code")
    return code is None or code == "" or (type(code) is int and code == 0)


def _next_token(page: dict) -> tuple[bool, Optional[str]]:
    """``(readable, token)``: the next page's token, None at the end (no
    token or an empty one). Anything but a string is not readable."""
    token = page.get("next_page_token")
    if token is None or token == "":
        return True, None
    if isinstance(token, str):
        return True, token
    return False, None


def _entry(raw: Any) -> Optional[CloudEntry]:
    """The entry PikPak described, or None when a field it needs is missing
    or malformed."""
    if not isinstance(raw, dict):
        return None
    file_id, name, kind = raw.get("id"), raw.get("name"), raw.get("kind")
    parent_id = raw.get("parent_id")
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
    """A PikPak offline task as a ``TaskState``. A phase PikPak names
    otherwise is ``pending``: not finished, not failed. Raises
    ``DriveError`` for a row it cannot tell apart: not an object, no ID, a
    phase or root file that is not a string."""
    if not isinstance(raw, dict):
        raise DriveError(f"PikPak listed a task that is not an object: {raw!r}")
    task_id = raw.get("id")
    if not isinstance(task_id, str) or not task_id:
        raise DriveError(f"PikPak listed a task with no ID (root {raw.get('file_id')!r})")
    raw_phase = raw.get("phase")
    if not isinstance(raw_phase, str):
        raise DriveError(f"PikPak listed task {task_id} with phase {raw_phase!r}")
    root = raw.get("file_id")
    if root is not None and not isinstance(root, str):
        raise DriveError(f"PikPak listed task {task_id} with root file {root!r}")
    phase = PHASES.get(raw_phase, "pending")
    if phase == "complete" and not root:
        raise DriveError(f"PikPak listed finished task {task_id} with root file {root!r}")
    params = raw.get("params") if isinstance(raw.get("params"), dict) else {}
    detail = params.get("error_detail") or raw.get("message") or ""
    return TaskState(
        task_id=task_id,
        phase=phase,
        root_file_id=root or None,
        file_size=_int(raw.get("file_size")),
        error_detail=str(detail) if phase == "error" else "",
    )


_PHASE_ORDER: dict[str, int] = {"pending": 0, "running": 1, "complete": 2, "error": 2}


def _listed_again(known: TaskState, again: TaskState) -> TaskState:
    """One task on two pages of the task list. Its root file never changes
    and a task only moves forward (pending, running, then complete or
    error), so two pages read at different times may show it with no root
    then a root, or at an earlier then a later phase: the later one is
    kept, with the root either page names and the size of the page read
    later, else the size the other names. Two different roots, two
    finishing phases (complete and error), or two rows at one phase that
    differ in anything but the root or the size raise: which one is true
    is unknown."""
    if known == again:
        return known
    roots = {known.root_file_id, again.root_file_id} - {None}
    if len(roots) > 1:
        raise DriveError(f"PikPak listed task {known.task_id} twice, as {known} and {again}")
    root = next(iter(roots), None)
    size = again.file_size if again.file_size is not None else known.file_size
    first, second = _PHASE_ORDER[known.phase], _PHASE_ORDER[again.phase]
    if first == second:
        if replace(known, root_file_id=root, file_size=size) != replace(again, root_file_id=root, file_size=size):
            raise DriveError(f"PikPak listed task {known.task_id} twice, as {known} and {again}")
        return replace(known, root_file_id=root, file_size=size)
    later = again if second > first else known
    return replace(later, root_file_id=root, file_size=later.file_size if later.file_size is not None else size)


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
        status, answer, _, _ = await self._call(method, path, params=params, body=body, resend=True)
        return status, answer

    async def _call(self, method: str, path: str, *, params: Optional[dict], body: Optional[dict],
                    resend: bool) -> tuple[int, dict, bool, bool]:
        """``_request``, whether the body was a JSON object, and whether it
        was empty (or only whitespace). With ``resend`` false (a call that
        is not safe to send twice) the call is sent again after a new login
        only for a 401 whose body is a JSON object; when that login fails,
        the 401 is the answer."""
        await self._session.ensure_valid_token()
        recovered = False
        while True:
            status, answer, plain, blank = await self._once(method, path, params=params, body=body)
            if not recovered and _error(answer):
                described = RuntimeError(_describe(status, answer))
                if is_revoked_session(described) and (resend or (status == 401 and plain)):
                    recovered = True
                    try:
                        await self._session.recover_revoked_session(described)
                    except Exception as e:
                        if resend:
                            raise
                        logger.warning(f"[PikPak] {method} {path}: no new login, not sent again: {e}")
                        return status, answer, plain, blank
                    continue
            return status, answer, plain, blank

    async def _once(self, method: str, path: str, *, params: Optional[dict],
                    body: Optional[dict]) -> tuple[int, dict, bool, bool]:
        """One HTTP request, never repeated: its status, JSON object (empty
        when none, ``malformed_answer`` when not an object), whether it was
        one and whether the body was blank."""
        client = self._client
        headers = client.get_headers()
        response = await client.httpx_client.request(
            method,
            f"https://{client.PIKPAK_API_HOST}/drive/v1/{path}",
            params=params,
            json=body,
            headers=headers,
        )
        try:
            answer = response.json()
        except ValueError:
            answer = None
        plain = isinstance(answer, dict)
        blank = answer is None and not (getattr(response, "content", b"") or b"").strip()
        if answer is None:
            answer = {}
        elif not plain:
            answer = {"error": "malformed_answer"}
        return response.status_code, answer, plain, blank

    async def _write(self, method: str, path: str, *, params: Optional[dict] = None,
                     body: Optional[dict] = None) -> dict:
        """A file write, put on the wire once (``_once``): never sent again
        after a new login, whatever the answer, so one call is at most one
        write PikPak may run. A session that cannot be made ready, or the
        one attempt's connection never made (``NEVER_SENT``), raises
        ``WriteNotSent``: PikPak never received it. HTTP 401 raises
        ``WriteUnauthorized`` (applied nothing) after the session is
        repaired apart from it, as a read's would be (a revoked session
        logs in again); the write waits for a later pass. Any other network
        error, a timeout, HTTP 408, 429 or 5xx raises
        ``WriteOutcomeUnknown`` (PikPak may have done it), whatever its
        body says; any other error answer is a refusal (``DriveError``)."""
        try:
            await self._session.ensure_valid_token()
        except Exception as e:
            raise WriteNotSent(f"PikPak {method} {path}: no session to send it with: {e}") from e
        try:
            status, answer, _, _ = await self._once(method, path, params=params, body=body)
        except NEVER_SENT as e:
            raise WriteNotSent(f"PikPak {method} {path}: no connection: {e!r}") from e
        except Exception as e:
            raise WriteOutcomeUnknown(f"PikPak {method} {path}: {e}") from e
        if status == 401:
            described = RuntimeError(_describe(status, answer))
            if is_revoked_session(described):
                try:
                    await self._session.recover_revoked_session(described)
                except Exception as e:
                    logger.warning(f"[PikPak] {method} {path}: no new login yet: {e}")
            raise WriteUnauthorized(f"PikPak {method} {path}: {described}; not sent again")
        if status in (408, 429) or status >= 500:
            raise WriteOutcomeUnknown(f"PikPak {method} {path}: {_describe(status, answer)}")
        if status != 200 or _error(answer):
            raise DriveError(f"PikPak {method} {path}: {_describe(status, answer)}")
        return answer

    # Folders

    @downloader_change
    async def ensure_folder(self, path: str) -> str:
        """Each level is listed in full and the one folder of its name read
        back by ID, or made when there is none; never a cached ID. Two of
        the name, a file of the name, or a level not read in full raises.
        Before it makes a folder in a level it found, every level so far is
        read again by ID from the root, and before it answers every level
        above the last (just read back): one moved, renamed or trashed
        since raises."""
        parts = [check_name(part) for part in path.split("/") if part]
        if not parts:
            raise DriveError(f"PikPak has no folder to make for {path!r}")
        folder = ""
        chain: list[tuple[str, str, str]] = []
        for part in parts:
            found = await self._only_folder_named(folder, part)
            if found is None:
                await self._check_chain(chain)
                found = await self._make_folder(folder, part)
            chain.append((found, folder, part))
            folder = found
        await self._check_chain(chain[:-1])
        return folder

    async def _check_chain(self, chain: list[tuple[str, str, str]]) -> None:
        """Each ``(folder, parent, name)`` from the root down is still the
        live folder ``name`` in ``parent``."""
        for folder_id, parent_id, name in chain:
            await self._check_folder_at(folder_id, parent_id, name)

    @downloader_change
    async def create_child_folder(self, parent_id: str, name: str) -> str:
        _require_id(parent_id)
        check_name(name)
        return await self._make_folder(parent_id, name)

    @downloader_read
    async def find_folder(self, path: str) -> Optional[str]:
        """As ``ensure_folder`` reads, never making a folder: None at the
        first level, read in full, that holds nothing of its name. Before it
        answers, every level above the last is read again by ID."""
        parts = [check_name(part) for part in path.split("/") if part]
        if not parts:
            raise DriveError(f"PikPak has no folder to find for {path!r}")
        folder = ""
        chain: list[tuple[str, str, str]] = []
        for part in parts:
            found = await self._only_folder_named(folder, part)
            if found is None:
                return None
            chain.append((found, folder, part))
            folder = found
        await self._check_chain(chain[:-1])
        return folder

    async def _only_folder_named(self, parent_id: str, name: str) -> Optional[str]:
        """The one live folder ``name`` in ``parent_id`` (``""``: the root),
        read back by ID; None when the level, read in full, holds nothing
        of that name. An entry whose name is merely not plain but stripped
        is still not ``name`` does not count against the level."""
        entries, complete = await self._list(parent_id, looking_for=name)
        if not complete:
            raise DriveError(f"PikPak could not list folder {parent_id or '/'} in full to find {name!r}")
        named = [e for e in entries if e.name == name]
        if not named:
            return None
        if len(named) > 1 or not named[0].is_folder:
            raise DriveError(f"PikPak lists {len(named)} entries named {name!r} in {parent_id or '/'}, "
                             f"not one folder")
        await self._check_folder_at(named[0].file_id, parent_id, name)
        return named[0].file_id

    async def _check_folder_at(self, folder_id: str, parent_id: str, name: str) -> None:
        found = await self.stat(folder_id)
        entry = found.entry
        if (found.seen is not Seen.LIVE or entry is None or not entry.is_folder
                or entry.parent_id != parent_id or entry.name != name):
            raise DriveError(f"PikPak reads {folder_id} as {found}, not the live folder {name!r} in "
                             f"{parent_id or '/'}")

    async def _make_folder(self, parent_id: str, name: str) -> str:
        """A new folder ``name`` in ``parent_id`` (``""``: the root), read
        back by ID; when PikPak says the name is taken, the one live folder
        of that name there."""
        try:
            status, answer = await self._request(
                "POST", "files", body={"kind": FOLDER_KIND, "name": name, "parent_id": parent_id or None}
            )
        except Exception as e:
            raise DriveError(f"PikPak could not make folder {name!r} in {parent_id or '/'}: {e}") from e
        if status == 200 and not _error(answer):
            made = _entry(answer.get("file"))
            if made is None or not made.is_folder or made.name != name or made.parent_id != parent_id:
                raise DriveError(f"PikPak made {made} for folder {name!r} in {parent_id or '/'}")
            await self._check_folder_at(made.file_id, parent_id, name)
            return made.file_id
        described = _describe(status, answer)
        if not any(marker in described.lower() for marker in DUPLICATE_NAME_MARKERS):
            raise DriveError(f"PikPak could not make folder {name!r} in {parent_id or '/'}: {described}")
        found = await self._only_folder_named(parent_id, name)
        if found is None:
            raise DriveError(f"PikPak says {name!r} is taken in {parent_id or '/'} but lists no such folder")
        return found

    # Tasks

    @downloader_change
    async def submit(self, url: str, parent_id: str) -> TaskState:
        _require_id(parent_id)
        try:
            status, answer, plain, _ = await self._call("POST", "files", params=None, body={
                "kind": FILE_KIND,
                "name": None,
                "upload_type": "UPLOAD_TYPE_URL",
                "url": {"url": url},
                "folder_type": "",
                "parent_id": parent_id,
            }, resend=False)
        except Exception as e:
            raise DriveError(f"PikPak POST files: {e}") from e
        if status != 200 or _error(answer) or not _no_error_code(answer):
            described = f"PikPak POST files: {_describe(status, answer)}"
            refusal = submit_refusal(status, answer if plain else None)
            if refusal is not None:
                raise SubmitRefused(refusal, described)
            raise DriveError(described)
        raw = answer.get("task")
        if not raw:
            raise DriveError(f"PikPak answered no task for an offline download into {parent_id}")
        return task_state(raw)

    async def _tasks(self) -> list[TaskState]:
        """Every offline task, each once. PikPak's list lags 1–2 minutes and
        its pages may be read at different times, so a task listed again is
        kept as ``_listed_again`` says."""
        tasks: dict[str, TaskState] = {}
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
            if status != 200 or _error(page) or not _no_error_code(page) or not isinstance(raw, list):
                raise DriveError(f"PikPak could not list tasks: {_describe(status, page)}")
            for row in raw:
                task = task_state(row)
                known = tasks.get(task.task_id)
                tasks[task.task_id] = task if known is None else _listed_again(known, task)
            readable, token = _next_token(page)
            if not readable:
                raise DriveError(f"PikPak answered page token {page.get('next_page_token')!r} listing tasks")
            if token is None:
                return list(tasks.values())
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
    async def list_tasks(self) -> list[TaskState]:
        return await self._tasks()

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
        """Forget the task record, never its files (``delete_files=false``).
        Done on a 200 whose body is empty or a JSON object with no error
        and a zero ``error_code`` at most, or on a 404 ``task_not_found``;
        anything else raises, a 200 HTML page from a proxy too."""
        _require_id(task_id)
        try:
            status, answer, plain, blank = await self._call(
                "DELETE", "tasks", params={"task_ids": task_id, "delete_files": "false"}, body=None, resend=True)
        except Exception as e:
            raise DriveError(f"PikPak DELETE tasks: {e}") from e
        if status == 404 and _error(answer) in TASK_GONE_ERRORS:
            return
        if status != 200 or not (plain or blank) or _error(answer) or not _no_error_code(answer):
            raise DriveError(f"PikPak DELETE tasks: {_describe(status, answer)}"
                             + ("" if plain or blank else " (not a JSON object)"))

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
        if status == 404 and error in GONE_ERRORS and _error_code_in(answer, GONE_ERROR_CODES):
            return CONFIRMED_GONE
        if status == 400 and error in TRASHED_ERRORS and _error_code_in(answer, TRASHED_ERROR_CODES):
            return FileStat(Seen.TRASHED)
        if status != 200 or error:
            return NOT_VISIBLE
        if not _no_error_code(answer):
            return NOT_VISIBLE
        entry = _entry(answer)
        if entry is None or entry.file_id != file_id:
            return NOT_VISIBLE
        trashed = answer.get("trashed")
        if trashed is True:
            return FileStat(Seen.TRASHED, entry)
        if trashed is False:
            return FileStat(Seen.LIVE, entry)
        return NOT_VISIBLE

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
        if (status != 200 or _error(page) or not _no_error_code(page)
                or not isinstance(page.get("files"), list)):
            return None
        return page

    async def _list(self, folder_id: str, *, looking_for: Optional[str] = None) -> tuple[list[CloudEntry], bool]:
        """Every entry directly in ``folder_id`` that PikPak described well,
        and whether every page was read and every entry was such a one, each
        once and none of them the folder itself. With ``looking_for``, a
        live, whole entry whose name is not plain is left out without making
        the listing incomplete, when its name has no ``/`` and stripped is
        not ``looking_for``: it cannot be the one entry looked for."""
        entries: list[CloudEntry] = []
        listed: set[str] = set()
        complete = True
        token: Optional[str] = None
        tokens: set[str] = set()
        for _ in range(MAX_PAGES):
            page = await self._page(folder_id, token)
            if page is None:
                return entries, False
            for raw in page["files"]:
                entry = _entry(raw)
                if entry is not None and (entry.file_id == folder_id or entry.file_id in listed):
                    return entries, False
                if entry is None or raw.get("trashed") is not False or entry.parent_id != folder_id:
                    complete = False
                    continue
                if not is_plain_name(entry.name):
                    listed.add(entry.file_id)
                    if not _unrelated(entry.name, looking_for):
                        complete = False
                    continue
                listed.add(entry.file_id)
                entries.append(entry)
            readable, token = _next_token(page)
            if not readable:
                return entries, False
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
        pending: list[tuple[str, str, int, Optional[CloudEntry]]] = [(folder_id, "", 0, None)]
        while pending:
            current, prefix, depth, listed_as = pending.pop()
            if listed_as is not None and not await self._still_listed_folder(listed_as):
                complete = False
                continue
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
                    if depth + 1 > self.max_depth or not _is_id(entry.file_id):
                        complete = False
                        continue
                    pending.append((entry.file_id, f"{path}/", depth + 1, entry))
        return _walk(folder_id, found, complete)

    async def _still_listed_folder(self, listed: CloudEntry) -> bool:
        """The subfolder is, read by its ID, a live folder where its
        parent's listing put it."""
        found = await self.stat(listed.file_id)
        entry = found.entry
        return (found.seen is Seen.LIVE and entry is not None and entry.is_folder
                and entry.parent_id == listed.parent_id and entry.name == listed.name)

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
            if parent in seen:
                return None
            if parent == ancestor_folder_id:
                return await self._is_live_ancestor(ancestor_folder_id, seen)
            if not parent:
                return False
            seen.add(parent)
            current = parent
        return None

    async def _is_live_ancestor(self, folder_id: str, seen: set[str]) -> Optional[bool]:
        """The folder a parent chain reached, read by its own ID: True only
        for a live folder, None when it is not visible or its parent is
        itself or a file the chain went through (a loop), False when it is
        trashed, gone or a file."""
        found = await self.stat(folder_id)
        if found.seen is Seen.NOT_VISIBLE:
            return None
        if found.seen is not Seen.LIVE or found.entry is None or not found.entry.is_folder:
            return False
        if found.entry.parent_id == folder_id or found.entry.parent_id in seen:
            return None
        return True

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
    if not _is_id(value):
        raise ValueError(f"not a PikPak ID: {value!r}")


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and "/" not in value and value == value.strip()


def _unrelated(name: str, looking_for: Optional[str]) -> bool:
    """A name that is not plain yet cannot be taken for ``looking_for``."""
    return looking_for is not None and "/" not in name and name.strip() != looking_for


def _walk(root_id: str, found: list[tuple[str, CloudEntry]], complete: bool) -> Walk:
    return Walk(root_id, tuple(sorted(found, key=lambda item: (item[0], item[1].file_id))), complete)
