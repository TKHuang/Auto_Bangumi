"""The file ledger's version center and the owner's decisions (PikPak).

Reads (``GET``) touch only the database and answer with or without PikPak.
Every action needs the ledger (``downloader.type`` is PikPak), else 409
``ledger_disabled``; an inbox configured inside the library is 409
``inbox_path_invalid``.

An action answers ``{"status", "action", "result", "slot_id", "member_id",
"op_id", "op_state", "code", "detail"}`` with the status of its result:
``done``, ``kept`` and ``rolled_back`` 200; ``waiting`` and ``needs_owner``
202 (the op runs on, or stopped for the owner: see ``/ledger/attention``);
``conflict`` 409 (``version_conflict``: the page showed an older version of
the episode, reload it; ``op_in_flight``; ``changed``); ``refused`` 422,
or 404 when its code is ``not_found``. An answer of what waits under Needs
you (an op's retry, rollback or discard, an attempt's recheck or
abandon, retry-subtitles) that a drive error stops is ``waiting``
``drive_error`` 202, alone as in ``/answers``. The batch answers 200 with
one such item per decision, in the order sent: ``/decisions`` for the episodes
(``fill`` sends the old version and the audit the page showed), and
``/answers`` for what waits under Needs you (ops, attempts, subtitles),
for the packs (``kind`` ``pack``: ``collections`` of ``/versions``, one
answer per pack with each replaced episode's in ``followups``,
``services/pack_actions.py``) and for the inbox leftovers (``kind``
``leftover``: ``leftovers`` of ``/versions``, the chosen files of one
download, ``services/inbox_leftovers.py``). The last two say how many of
the files they named are in the trash (``trashed``), decided and on their
way (``leaving``, finished by a tick), refused (``stopped``, under Needs
you) and left where they are or the owner's (``not_trashed``); a pack's drop
also how many other files its download folders hold (``uncounted``) and how
many of those were left alone whole (``folders_left``). A count of 0 is left
out, and ``code`` names only what matters most. So do ``confirm-files``,
``recheck`` and ``abandon`` of a download whose card went with its files. The
answer that ends a deletion the owner gave up, a ``discard`` or the ``retry``
after an end that was not saved, names the files that stay (``left``:
``name``, ``folder``, ``read``, ``may_go``; ``LeftFile`` in
``services/ledger_executor.py``).
Never 401 but for the login.
"""

from __future__ import annotations

import logging
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from module.api.middleware.auth import get_current_user
from module.conf import settings
from module.database.engine import get_db_session
from module.domain.inbox_paths import InboxPathError, inbox_path
from module.services import ledger_center
from module.services.downloader.cloud_drive import CloudDrive, DriveError
from module.services.inbox_leftovers import InboxLeftovers
from module.services.ledger_center import (
    AnswerItem,
    AttemptActions,
    answer_many,
    drive_waiting,
)
from module.services.ledger_ops import Action, Decision, DecisionItem, LedgerOps, Result
from module.services.ledger_runtime import (
    inbox_service,
    ledger_drive,
    ledger_enabled,
    tidy_service,
)
from module.services.legacy_binding import LegacyBinding
from module.services.legacy_swaps import LegacySwaps, list_swaps
from module.services.pack_actions import (
    Bind,
    EpisodePick,
    PackActions,
    PackItem,
)
from module.services.pack_view import PackAction

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ledger", tags=["ledger"], dependencies=[Depends(get_current_user)])

_STATUS = {
    Result.DONE: 200, Result.KEPT: 200, Result.ROLLED_BACK: 200,
    Result.WAITING: 202, Result.NEEDS_OWNER: 202,
    Result.CONFLICT: 409, Result.REFUSED: 422,
}


class Decide(BaseModel):
    member_id: int
    shown_slot_version: int = Field(description="The episode's slot_version the page showed")


class BatchItem(Decide):
    slot_id: int
    action: Literal["replace", "reject", "keep", "switch", "take_back", "shelve", "fill", "place"]
    shown_active_member_id: Optional[int] = Field(None, description="fill: legacy_binding.member_id the page showed")
    fingerprint: Optional[str] = Field(None, description="fill: legacy_binding.audit.fingerprint the page showed")

    @model_validator(mode="after")
    def _fill_names_its_audit(self):
        if self.action == "fill" and (self.shown_active_member_id is None or not self.fingerprint):
            raise ValueError("a fill sends shown_active_member_id and fingerprint")
        return self


class Batch(BaseModel):
    items: Annotated[list[BatchItem], Field(min_length=1, max_length=500)]


class PackBind(BaseModel):
    member_id: int = Field(description="episodes[].bind.member_id: the old version the page showed")
    file_id: str = Field(min_length=1, description="episodes[].bind.file_id the confirm dialog listed")
    fingerprint: str = Field(min_length=1, description="episodes[].bind.fingerprint of that audit")


class PackPick(BaseModel):
    slot_id: int
    member_id: int = Field(description="episodes[].member_id: the pack's waiting video")
    shown_slot_version: int
    bind: Optional[PackBind] = None


class Answer(BaseModel):
    kind: Literal["op", "attempt", "subtitles", "pack", "leftover"]
    id: int = Field(description="op_id, attempt_id (also a leftover's), the subtitles' slot_id, or a pack's torrent_id")
    action: Literal["retry", "rollback", "discard", "recheck", "abandon", "retry_subtitles",
                    "pack_drop", "pack_replace", "pack_redownload", "trash"]
    attempt_id: Optional[int] = Field(None, description="pack: the attempt_id the page showed")
    files: Optional[Annotated[list[str], Field(max_length=5000)]] = Field(
        None, description="pack: inbox[].id of each file the confirmation counted for the trash; null trashes "
                          "nothing. leftover: leftovers[].file_id of each chosen file of the download")
    episodes: Annotated[list[PackPick], Field(max_length=500)] = Field(
        [], description="pack_replace: the picked episodes")

    @model_validator(mode="after")
    def _action_of_kind(self):
        allowed = {"op": {"retry", "rollback", "discard"}, "attempt": {"recheck", "abandon"},
                   "subtitles": {"retry_subtitles"}, "pack": {a.value for a in PackAction},
                   "leftover": {"trash"}}[self.kind]
        if self.action not in allowed:
            raise ValueError(f"{self.kind} takes {sorted(allowed)}")
        if self.kind == "pack" and self.attempt_id is None:
            raise ValueError("a pack answer sends attempt_id")
        if self.kind == "leftover" and not self.files:
            raise ValueError("a leftover answer names its files")
        return self

    def pack_item(self) -> PackItem:
        picks = tuple(EpisodePick(p.slot_id, p.member_id, p.shown_slot_version,
                                  Bind(p.bind.member_id, p.bind.file_id, p.bind.fingerprint) if p.bind else None)
                      for p in self.episodes)
        files = None if self.files is None else frozenset(self.files)
        return PackItem(self.id, self.attempt_id, PackAction(self.action), files, picks)


class Answers(BaseModel):
    items: Annotated[list[Answer], Field(min_length=1, max_length=500)]


class AssignEpisode(BaseModel):
    episode: float = Field(gt=0)


class BindLegacy(BaseModel):
    member_id: int
    file_id: str = Field(min_length=1, description="One of legacy_binding.audit.candidates the owner chose")
    fingerprint: str = Field(min_length=1, description="legacy_binding.audit.fingerprint the page showed")
    shown_slot_version: int = Field(description="The episode's slot_version the page showed")


class ConfirmFiles(BaseModel):
    fingerprint: str = Field(min_length=1, description="candidates.fingerprint of the files the page showed")


class FillLegacy(BaseModel):
    member_id: int = Field(description="The waiting release the owner picked")
    shown_active_member_id: int = Field(description="legacy_binding.member_id: the old version the page showed")
    fingerprint: str = Field(min_length=1, description="legacy_binding.audit.fingerprint of the no_file audit the page showed")
    shown_slot_version: int = Field(description="The episode's slot_version the page showed")


def _drive() -> CloudDrive:
    """The PikPak drive of the configured account (tests swap it)."""
    return ledger_drive(settings)


class _Ledger:
    """The ledger's services of one request, on one drive."""

    def __init__(self, session: AsyncSession, drive: CloudDrive):
        self.tidy = tidy_service(session, settings, drive)
        self.inbox = inbox_service(session, settings, drive)
        self.ops: LedgerOps = self.tidy.ops
        self.attempts = AttemptActions(session, self.inbox, self.tidy)
        self.legacy = LegacySwaps(session, drive, library_path=settings.downloader.path,
                                  inbox=settings.downloader.inbox_path, executor=self.tidy.executor)
        self.binding: LegacyBinding = self.tidy.legacy
        self.packs = PackActions(session, self.ops, self.attempts, self.binding)
        self.leftovers = InboxLeftovers(session, self.ops, self.inbox)


def _error(status: int, code: str, en: str, zh: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"status": False, "code": code, "msg_en": en, "msg_zh": zh})


def _ledger(session: AsyncSession) -> _Ledger | JSONResponse:
    if not ledger_enabled(settings):
        return _error(409, "ledger_disabled", "The file ledger runs only with PikPak", "檔案帳本只在 PikPak 下運作")
    try:
        return _Ledger(session, _drive())
    except InboxPathError as e:
        return _error(409, "inbox_path_invalid", str(e), f"收件匣路徑不可用：{e}")


def _status(decision: Decision) -> int:
    return 404 if decision.result is Result.REFUSED and decision.code == "not_found" else _STATUS[decision.result]


def _decision(decision: Decision, extra: Optional[dict] = None) -> JSONResponse:
    status = _status(decision)
    body = {"status": status < 400, **decision.json(), **(extra or {})}
    return JSONResponse(status_code=status, content=body)


async def _act(session: AsyncSession, call) -> JSONResponse:
    ledger = _ledger(session)
    if isinstance(ledger, JSONResponse):
        return ledger
    return _decision(await call(ledger))


async def _answer(session: AsyncSession, action: str, call) -> JSONResponse:
    """One answer of what waits under Needs you, as ``/answers`` runs it
    (``answer_many``): a drive error answers ``waiting`` (202,
    ``drive_error``), never a 500."""
    ledger = _ledger(session)
    if isinstance(ledger, JSONResponse):
        return ledger
    try:
        decision = await call(ledger)
    except DriveError as e:
        logger.warning("[ledger] %s waits on the drive: %s", action, e)
        decision = drive_waiting(action, e)
    return _decision(decision)


def _inbox_path() -> Optional[str]:
    try:
        return inbox_path(settings.downloader.path, settings.downloader.inbox_path)
    except InboxPathError:
        return None


@router.get("/versions")
async def versions(
    bangumi_id: Optional[int] = None,
    waiting_only: bool = Query(False, description="Only episodes with a new release waiting for the owner"),
    session: AsyncSession = Depends(get_db_session),
):
    found = await ledger_center.overview(session, inbox_path=_inbox_path(), bangumi_id=bangumi_id,
                                         waiting_only=waiting_only,
                                         account_key=_drive().account_key if ledger_enabled(settings) else None)
    found["ledger_enabled"] = ledger_enabled(settings)
    return JSONResponse(content=found)


@router.get("/versions/{slot_id}")
async def version_detail(slot_id: int, session: AsyncSession = Depends(get_db_session)):
    found = await ledger_center.episode(session, slot_id)
    if found is None:
        return _error(404, "not_found", "No such episode", "找不到這一集")
    return JSONResponse(content=found)


@router.post("/decisions")
async def decide_many(body: Batch, session: AsyncSession = Depends(get_db_session)):
    ledger = _ledger(session)
    if isinstance(ledger, JSONResponse):
        return ledger
    items = [DecisionItem(i.slot_id, i.member_id, Action(i.action), i.shown_slot_version,
                          i.shown_active_member_id, i.fingerprint) for i in body.items]
    decisions = await ledger.ops.decide_many(items)
    return _batch(decisions)


@router.post("/answers")
async def answer_many_route(body: Answers, session: AsyncSession = Depends(get_db_session)):
    """What waits under Needs you, the packs and the inbox leftovers,
    answered in one request: each item as its own button would run it, in the
    order sent."""
    ledger = _ledger(session)
    if isinstance(ledger, JSONResponse):
        return ledger
    decisions = []
    for i in body.items:
        if i.kind == "pack":
            decisions.append(await ledger.packs.run(i.pack_item()))
        elif i.kind == "leftover":
            decisions.append(await ledger.leftovers.trash(i.id, i.files))
        else:
            decisions += await answer_many(ledger.ops, ledger.attempts, [AnswerItem(i.kind, i.id, i.action)])
    return _batch(decisions)


def _batch(decisions: list[Decision]) -> JSONResponse:
    results = []
    for d in decisions:
        status = _status(d)
        results.append({"status": status < 400, "http_status": status, **d.json()})
    summary = {r.value: sum(d.result is r for d in decisions) for r in Result}
    return JSONResponse(content={"results": results, "summary": summary})


_EPISODE_ACTIONS = {"replace": "replace", "switch": "switch", "reject": "reject", "take-back": "take_back",
                    "keep": "keep", "shelve": "shelve", "place": "place"}


@router.post("/episodes/{slot_id}/retry-subtitles")
async def retry_subtitles(slot_id: int, session: AsyncSession = Depends(get_db_session)):
    return await _answer(session, "retry_subtitles", lambda ledger: ledger.ops.retry_subtitles(slot_id))


@router.post("/episodes/{slot_id}/legacy-audit")
async def audit_legacy_video(slot_id: int, session: AsyncSession = Depends(get_db_session)):
    """Read the Season folder of an episode whose official video is from
    before the ledger, and keep what it shows. Writes nothing to the cloud."""
    return await _act(session, lambda ledger: ledger.binding.audit(slot_id))


@router.post("/episodes/{slot_id}/legacy-bind")
async def bind_legacy_video(slot_id: int, body: BindLegacy, session: AsyncSession = Depends(get_db_session)):
    """Bind the one file the owner chose from the audit the page showed,
    after reading it again. Writes nothing to the cloud and starts no op."""
    return await _act(session, lambda ledger: ledger.binding.confirm(
        slot_id, body.member_id, body.file_id, body.fingerprint, body.shown_slot_version))


@router.post("/episodes/{slot_id}/legacy-fill")
async def fill_legacy_place(slot_id: int, body: FillLegacy, session: AsyncSession = Depends(get_db_session)):
    """The old version has no file ID and its audit found no video under the
    official name: put the one picked release there, after reading the
    Season folder again. The old version stays on record; once the fill
    committed, the release's other cuts of the episode go to ``.versions/``
    (``followups``: one shelve answer each; one that did not shelve stays
    waiting)."""
    return await _act(session, lambda ledger: ledger.binding.fill(
        slot_id, body.member_id, body.shown_active_member_id, body.fingerprint, body.shown_slot_version))


@router.post("/episodes/{slot_id}/{action}")
async def decide_one(slot_id: int,
                     action: Literal["replace", "switch", "reject", "take-back", "keep", "shelve", "place"],
                     body: Decide, session: AsyncSession = Depends(get_db_session)):
    method = _EPISODE_ACTIONS[action]
    return await _act(session, lambda ledger: getattr(ledger.ops, method)(
        slot_id, body.member_id, body.shown_slot_version))


@router.get("/attention")
async def attention(session: AsyncSession = Depends(get_db_session)):
    found = await ledger_center.attention(session)
    found["ledger_enabled"] = ledger_enabled(settings)
    return JSONResponse(content=found)


@router.post("/ops/{op_id}/{action}")
async def answer_op(op_id: int, action: Literal["retry", "rollback", "discard"],
                    session: AsyncSession = Depends(get_db_session)):
    """``discard`` ends a stopped op the owner gives up: of a PLACE, the file
    that holds the official name is kept and the download trashed; of a
    PURGE, what is not in the trash yet stays (``LedgerOps.discard``)."""
    if action == "discard":
        return await _answer(session, action, lambda ledger: ledger.ops.discard(op_id))
    method = "retry" if action == "retry" else "rollback"
    return await _answer(session, action, lambda ledger: getattr(ledger.ops, method)(op_id))


@router.post("/attempts/{attempt_id}/confirm-files")
async def confirm_files(attempt_id: int, body: ConfirmFiles, session: AsyncSession = Depends(get_db_session)):
    """Only for the files ``/ledger/attention`` listed (``candidates``):
    409 ``listing_changed`` when they changed since."""
    return await _act(session, lambda ledger: ledger.attempts.confirm_files(attempt_id, body.fingerprint))


@router.post("/attempts/{attempt_id}/recheck")
async def recheck(attempt_id: int, session: AsyncSession = Depends(get_db_session)):
    return await _answer(session, "recheck", lambda ledger: ledger.attempts.recheck(attempt_id))


@router.post("/attempts/{attempt_id}/assign-episode")
async def assign_episode(attempt_id: int, body: AssignEpisode, session: AsyncSession = Depends(get_db_session)):
    return await _act(session, lambda ledger: ledger.attempts.assign_episode(attempt_id, body.episode))


@router.post("/attempts/{attempt_id}/abandon")
async def abandon(attempt_id: int, session: AsyncSession = Depends(get_db_session)):
    return await _answer(session, "abandon", lambda ledger: ledger.attempts.abandon(attempt_id))


@router.get("/legacy-swaps")
async def legacy_swaps(session: AsyncSession = Depends(get_db_session)):
    return JSONResponse(content={"swaps": await list_swaps(session)})


@router.post("/legacy-swaps/{swap_id}/probe")
async def probe_legacy_swap(swap_id: int, session: AsyncSession = Depends(get_db_session)):
    ledger = _ledger(session)
    if isinstance(ledger, JSONResponse):
        return ledger
    probe = await ledger.legacy.probe(swap_id)
    status = 404 if probe.reason == "not_found" else 200
    return JSONResponse(status_code=status, content={"status": status < 400, "probe": probe.json()})


@router.post("/legacy-swaps/{swap_id}/restore")
async def restore_legacy_swap(swap_id: int, session: AsyncSession = Depends(get_db_session)):
    ledger = _ledger(session)
    if isinstance(ledger, JSONResponse):
        return ledger
    decision, probe = await ledger.legacy.restore(swap_id)
    return _decision(decision, {"probe": probe.json()})


@router.post("/legacy-swaps/{swap_id}/dismiss")
async def dismiss_legacy_swap(swap_id: int, session: AsyncSession = Depends(get_db_session)):
    """The owner leaves a leftover swap as it is: only the swap row is noted;
    nothing in the cloud is read or written."""
    return await _act(session, lambda ledger: ledger.legacy.dismiss(swap_id))
