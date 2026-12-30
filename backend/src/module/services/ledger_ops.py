"""The owner's decisions on the file ledger, and the automatic upgrade.

Every decision is one ledger op (``domain/ledger_plan.py`` plans it,
``LedgerExecutor`` writes it whole, then moves its files by ID):

* ``replace``: a release waiting in the inbox (``awaiting_owner``) becomes
  the episode's official video; the old one goes to ``.versions/`` and
  stays there (the owner's decision 1). The release's other cuts of the
  episode go to ``.versions/`` too. An episode whose official video has no
  file ID in the ledger (a legacy one, #1) is never replaced: the owner
  first binds its file (U6).
* ``switch``: a version kept in ``.versions/`` becomes official and the
  official one goes to ``.versions/``; back and forth, nothing is lost.
* ``reject``: a waiting release goes to the trash, with its subtitles
  named after it; a version on the shelf too. Never the official video.
  Its torrent is never marked renamed for it (#14).
* ``keep``: the official video stays; the waiting release the page showed
  leaves the prompt and the waiting count (``kept_current_at``) and stays
  in the inbox, where the owner can still replace or reject it. No file
  moves. A release that arrives later waits on its own.
* ``shelve``: the official video stays; the waiting release goes to
  ``.versions/`` beside it (``plan_shelve``), as Plan B shelves a
  release's other cuts: the extra cut of an episode that already plays.
* ``take_back``: a rejected release comes back from the trash to its inbox
  folder, waiting for the owner again (a keep before its reject is
  forgotten).
* ``retry`` / ``rollback`` of an op that stopped for the owner
  (``LedgerExecutor``); ``retry_subtitles`` of subtitles a committed op
  could not move.
* ``discard`` of a PLACE of one episode (the tidy's, a fill's or a shelve's) that
  stopped before its video was official, most often ``name_taken``: a file
  the ledger does not know already holds the official name. The owner keeps
  that file: the op rolls back (its files back to the inbox, bound to the
  episode and waiting, ``LedgerExecutor.rollback(discard=True)``), then one
  REJECT trashes them, as a reject of a waiting release does. The file
  under the official name is never moved or written; once the REJECT
  committed, a read of it by its ID that proves it still there makes it the
  episode's official video (``NameHolders.adopt``), so the episode counts
  as downloaded and its next release waits for the owner. ``discard`` of a
  stopped take-back, or of the restore of an old swap, only ends it: what
  did not come back stays in the trash and may be asked for again.
  ``discard`` of a stopped PURGE or REJECT ends it too: a file it did not
  trash stays where it is, the owner's from then on
  (``LedgerExecutor.give_up``), and a rejected version stays rejected.
* ``place``: a release waiting for an episode that has no official video
  at all (its official video's release was deleted, or trashed with a card)
  goes back to the tidy, which places it the safe way: a PLACE that stops
  ``name_taken`` when a file the ledger does not know holds the name.
* ``fill``: ``LegacyBinding.fill`` in a batch, with the old version and the
  audit the page showed.
* ``purge_in_turn``: ledger files go to the trash, decided inside the turn
  that settles what they belonged to: a card's delete, or its disable with
  files (``services/download_removal.py``), the answer to a collection
  (``services/pack_actions.py``) and the trash of an inbox leftover
  (``services/inbox_leftovers.py``); a file the ledger does not know, the
  owner's own subtitle included, is never touched (#7).

A decision a page sent names the slot's version the page showed
(``shown_slot_version``): a slot that changed since is a ``conflict``
(``version_conflict``) and nothing is written. Reads and writes take short
queue turns; each cloud call runs out of the queue, in the downloader lane
(``docs/agents/locks.md``).

A replace, switch or reject that would touch an old video the owner bound
(U6) first checks its season scope (``services/legacy_scope.py``), before
any cloud write of the decision (``.versions/`` included): out of it the
decision is refused ``left_confirmed_season``; a scope that cannot be read
waits. The executor checks it again before the op's first write.

``auto_upgrade`` is the tidy's: a later release of a single-version episode
that the version rules call an upgrade of the official one (same line, a
newer version mark: ``ledger_upgrade``) replaces it by itself, the same
safe way.
"""

from __future__ import annotations

import logging
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional, Union

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.file_classify import (
    AttemptFile,
    Classification,
    EpisodeVerdict,
    attempt_classifier,
    subtitle_verdict,
)
from module.domain.ledger_plan import (
    OpPlan,
    Refused,
    SlotTarget,
    is_multi_version,
    plan_reject,
    plan_reject_shelved,
    plan_replace,
    plan_shelve,
    plan_subtitles,
    plan_switch,
    plan_untrash,
    subtitle_stem,
    video_stem,
)
from module.domain.ledger_states import (
    CloudOrigin,
    FileKind,
    MemberDisposition,
    OpKind,
    OpState,
    OpTrigger,
    Placement,
    StepAction,
    StepState,
)
from module.domain.legacy_binding import OutOfScope, out_of_scope
from module.domain.media_types import known_extension, subtitle_suffix
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import CloudFile, DownloadAttempt, LedgerOp, LedgerStep
from module.domain.models.torrent import Torrent
from module.domain.op_kinds import rules_of
from module.domain.stop_record import (
    LEFT_SCOPE,
    SUBTITLE_FAILED,
    detail_says_subtitle_failed,
)
from module.repositories.bangumi import BangumiRepository
from module.repositories.batching import in_chunks
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.ledger import LedgerRepository, ledger_file
from module.repositories.torrent import TorrentRepository
from module.services.attempt_note import InventoryNote
from module.services.downloader.cloud_drive import CloudDrive, DriveError
from module.services.ledger_executor import (
    LedgerExecutor,
    LeftFile,
    OpRefused,
    OwnerRefused,
    Prepare,
    Reservation,
    folder_under_root,
)
from module.services.legacy_scope import approved_scope, chain_of_file
from module.services.name_holder import NameHolders, Outcome

logger = logging.getLogger(__name__)

VERSIONS_FOLDER = ".versions"


class Action(str, Enum):
    REPLACE = "replace"
    REJECT = "reject"
    KEEP = "keep"
    SWITCH = "switch"
    TAKE_BACK = "take_back"
    SHELVE = "shelve"
    FILL = "fill"
    PLACE = "place"


class Result(str, Enum):
    DONE = "done"
    KEPT = "kept"
    WAITING = "waiting"
    NEEDS_OWNER = "needs_owner"
    ROLLED_BACK = "rolled_back"
    CONFLICT = "conflict"
    REFUSED = "refused"


@dataclass
class Decision:
    """What one decision did: ``result`` and, when it opened one, its op."""

    action: str
    result: Result
    slot_id: Optional[int] = None
    member_id: Optional[int] = None
    op_id: Optional[int] = None
    op_state: Optional[str] = None
    code: Optional[str] = None
    detail: str = ""
    followups: list[dict[str, Any]] = field(default_factory=list)
    """What the same request did next, one decision each (a fill shelves
    the release's other cuts, a pack answers episode by episode): shown only
    when there is one."""
    trashed: int = 0
    """Of the files a pack's confirmation counted, or the inbox leftovers the
    owner chose: how many are in the trash now."""
    leaving: int = 0
    """How many of them are decided and still on their way there."""
    stopped: int = 0
    """How many of them PikPak did not trash: their op waits for the owner."""
    not_trashed: int = 0
    """How many of them nothing takes away: they stay, or the owner has them."""
    uncounted: int = 0
    """How many other files a look found in the pack's download folders, which
    no confirmation counted: they stay."""
    folders_left: int = 0
    """How many of those folders were left alone whole: the owner's now, or
    their task still writes."""
    left: list[LeftFile] = field(default_factory=list)
    """The files a PURGE or a REJECT the owner gave up did not trash, once it
    ended."""

    def json(self) -> dict[str, Any]:
        found = {
            "action": self.action, "result": self.result.value, "slot_id": self.slot_id,
            "member_id": self.member_id, "op_id": self.op_id, "op_state": self.op_state,
            "code": self.code, "detail": self.detail,
        }
        if self.followups:
            found["followups"] = self.followups
        for name in ("trashed", "leaving", "stopped", "not_trashed", "uncounted", "folders_left"):
            if count := getattr(self, name):
                found[name] = count
        if self.left:
            found["left"] = [asdict(f) for f in self.left]
        return found


_RESULT_OF_STATE = {
    OpState.COMMITTED: Result.DONE,
    OpState.ROLLED_BACK: Result.ROLLED_BACK,
    OpState.NEEDS_OWNER: Result.NEEDS_OWNER,
}


@dataclass(frozen=True)
class DecisionItem:
    slot_id: int
    member_id: int
    action: Action
    shown_slot_version: Optional[int]
    shown_active_member_id: Optional[int] = None
    """A fill's old version, as the page showed it."""
    fingerprint: Optional[str] = None
    """A fill's audit of the Season folder, as the page showed it."""


@dataclass(frozen=True)
class Planned:
    """What a decision read in one turn: the plan's inputs, and the folder
    the op needs made or listed out of the queue."""

    files: dict[str, Any]
    positions: dict[int, tuple[Optional[str], Optional[str]]]
    season_id: Optional[str] = None
    versions_parent: Optional[str] = None
    """A Season folder whose ``.versions/`` the op needs (made by ID)."""
    official_name: str = ""
    bound_old: tuple[tuple[int, str, bool], ...] = ()
    """The old videos the owner bound that the op would take from the
    library: ledger file, cloud file ID, and whether on the shelf."""


def bound_old(*rows: CloudFile) -> tuple[tuple[int, str, bool], ...]:
    return tuple((r.id, r.file_id, Placement(r.placement) is Placement.SHELF) for r in rows
                 if CloudOrigin(r.origin) is CloudOrigin.OWNER_CONFIRMED
                 and Placement(r.placement) in (Placement.OFFICIAL, Placement.SHELF))


def _refused(action: str, code: str, detail: str = "", **ids) -> Decision:
    return Decision(action, Result.REFUSED, code=code, detail=detail, **ids)


def _conflict(action: str, code: str, detail: str = "", **ids) -> Decision:
    return Decision(action, Result.CONFLICT, code=code, detail=detail, **ids)


@dataclass
class _BatchVersions:
    """The version each episode's decisions in one batch are sent at.

    A shelve moves its episode's version by exactly one, in the turn that
    opens its op, after that turn read the episode at the version it was
    sent (``_moved_version``); no other decision of a batch moves it before
    the official video changes. So a later decision on the episode that
    showed the batch's first version is sent at the version the batch's own
    finished shelves moved it to, and still conflicts when anyone else
    moved it. Not carried: a decision sent at another version, one about a
    release the batch shelved, and every one after a decision that may have
    moved the episode otherwise (a replace or switch changes the official
    video; a shelve that opened its op and did not finish leaves it
    unfinished; a drive error leaves unknown whether the op opened)."""

    shown: dict[int, int] = field(default_factory=dict)
    moved_to: dict[int, Optional[int]] = field(default_factory=dict)
    shelved: set[int] = field(default_factory=set)

    def sent(self, item: DecisionItem) -> DecisionItem:
        if item.shown_slot_version is None:
            return item
        shown = self.shown.setdefault(item.slot_id, item.shown_slot_version)
        now = self.moved_to.get(item.slot_id, shown)
        if item.shown_slot_version != shown or now is None or item.member_id in self.shelved:
            return item
        return replace(item, shown_slot_version=now)

    def answered(self, sent: DecisionItem, decision: Decision) -> None:
        action = Action(sent.action)
        opened = decision.op_id is not None
        unknown = decision.code == "drive_error"
        if action is Action.SHELVE and opened and decision.result is Result.DONE:
            now = self.moved_to.get(sent.slot_id, self.shown.get(sent.slot_id))
            on_track = sent.shown_slot_version is not None and sent.shown_slot_version == now
            self.moved_to[sent.slot_id] = sent.shown_slot_version + 1 if on_track else None
            self.shelved.add(sent.member_id)
        elif action in (Action.SHELVE, Action.REPLACE, Action.SWITCH, Action.FILL, Action.PLACE) and (
                opened or unknown):
            self.moved_to[sent.slot_id] = None


class LedgerOps:
    """The owner's decisions on one drive's account."""

    def __init__(self, session: AsyncSession, drive: CloudDrive, *, library_path: str,
                 inbox: Optional[str] = None, executor: Optional[LedgerExecutor] = None):
        self.session = session
        self.drive = drive
        self.repo = LedgerRepository(session)
        self.ties = SubtitleTies(session)
        self.executor = executor or LedgerExecutor(session, drive, library_path=library_path, inbox=inbox)
        self.legacy: Any = None
        """``LegacyBinding`` for a batch's ``fill``; set by ``TidyService``."""
        self.retidy: Optional[Callable[..., Awaitable[Any]]] = None
        """``TidyService.tidy`` for ``place``; set by ``TidyService``."""

    @asynccontextmanager
    async def _turn(self) -> AsyncIterator[None]:
        async with serialized(self.session):
            try:
                yield
            except BaseException:
                await self.session.rollback()
                raise
            await self.session.commit()

    # Batch

    async def decide_many(self, items: Sequence[DecisionItem]) -> list[Decision]:
        """Each item on its own, rejects first (a cut the owner does not want
        is then no sibling of a replace), then keeps, shelves, switches, then
        what puts a new video official (replace, fill, place);
        answered in the order sent. A shelve's move of the episode's version
        carries to the batch's later decisions on it (``_BatchVersions``)."""
        order = {Action.REJECT: 0, Action.KEEP: 1, Action.TAKE_BACK: 2, Action.SHELVE: 3, Action.SWITCH: 4,
                 Action.REPLACE: 5, Action.FILL: 5, Action.PLACE: 5}
        versions = _BatchVersions()
        answers: dict[int, Decision] = {}
        for index in sorted(range(len(items)), key=lambda i: (order[items[i].action], i)):
            item = versions.sent(items[index])
            try:
                answers[index] = await self.decide(item)
            except DriveError as e:
                answers[index] = Decision(item.action.value, Result.WAITING, item.slot_id, item.member_id,
                                          code="drive_error", detail=str(e))
            versions.answered(item, answers[index])
        return [answers[i] for i in range(len(items))]

    async def decide(self, item: DecisionItem) -> Decision:
        if Action(item.action) is Action.FILL:
            return await self._fill(item)
        handler = {
            Action.REPLACE: self.replace, Action.REJECT: self.reject, Action.KEEP: self.keep,
            Action.SWITCH: self.switch, Action.TAKE_BACK: self.take_back, Action.SHELVE: self.shelve,
            Action.PLACE: self.place,
        }[Action(item.action)]
        return await handler(item.slot_id, item.member_id, item.shown_slot_version)

    async def _fill(self, item: DecisionItem) -> Decision:
        ids = dict(slot_id=item.slot_id, member_id=item.member_id)
        if self.legacy is None:
            return _refused(Action.FILL.value, "unsupported_action", "no legacy binding here", **ids)
        if item.shown_active_member_id is None or not item.fingerprint or item.shown_slot_version is None:
            return _refused(Action.FILL.value, "not_audited", "the page sent no audit for this fill", **ids)
        decision = await self.legacy.fill(item.slot_id, item.member_id, item.shown_active_member_id,
                                          item.fingerprint, item.shown_slot_version)
        decision.action = Action.FILL.value
        return decision

    # Shared reads

    async def _slot(self, action: str, slot_id: int, member_id: int,
                    shown: Optional[int]) -> Union[Decision, tuple[EpisodeSlot, SlotMember]]:
        ids = dict(slot_id=slot_id, member_id=member_id)
        slot = await self.session.get(EpisodeSlot, slot_id, populate_existing=True)
        if slot is None:
            return _refused(action, "not_found", "no such episode", **ids)
        if shown is not None and slot.version != shown:
            return _conflict(action, "version_conflict",
                             f"the episode is at version {slot.version}, the page showed {shown}", **ids)
        member = await self.session.get(SlotMember, member_id, populate_existing=True)
        if member is None or member.slot_id != slot.id:
            return _refused(action, "not_found", "no such version of this episode", **ids)
        return slot, member

    async def _official(self, action: str, slot: EpisodeSlot, **ids) -> Union[Decision, tuple[SlotMember, CloudFile]]:
        """The slot's official video by its ledger file; refused for a
        legacy one with no file ID (#1)."""
        if slot.active_member_id is None:
            return _refused(action, "no_official_video", "the episode has no official video", **ids)
        active = await self.session.get(SlotMember, slot.active_member_id, populate_existing=True)
        if active is None or active.file_ref is None:
            return _refused(action, "legacy_without_file_id",
                            "the official video has no file ID in the ledger; bind it first (U6)", **ids)
        row = await self.session.get(CloudFile, active.file_ref, populate_existing=True)
        if row is not None and row.account_key != self.drive.account_key:
            return _refused(action, "legacy_unconfirmed",
                            "the official video's file ID is from before the ledger; confirm it first (U6)", **ids)
        if (row is None or Placement(row.placement) is not Placement.OFFICIAL or FileKind(row.kind) is not FileKind.VIDEO
                or row.slot_id != slot.id or row.seen_parent_id is None):
            return _refused(action, "official_file_unknown",
                            "the ledger does not show the official video in its Season folder", **ids)
        if row.op_id is not None:
            return _conflict(action, "op_in_flight", f"op {row.op_id} holds the official video", **ids)
        return active, row

    async def _rows(self, *where) -> list[CloudFile]:
        return await _rows(self.session, *where)

    async def _members_by_file(self, refs: Iterable[int]) -> dict[int, SlotMember]:
        return await _members_by_file(self.session, refs)

    async def _shelf_taken(self, versions_id: str) -> Optional[frozenset[str]]:
        listing = await self.drive.children(versions_id)
        if not listing.exhaustive:
            return None
        return frozenset(entry.name for _, entry in listing.entries)

    async def _out_of_scope(self, action: str, gathered: Planned, **ids) -> Optional[Decision]:
        """Out of the queue, before any cloud write of the decision: each
        old video the owner bound that it would touch, read where it is now,
        is still within the season scope its confirm approved."""
        for file_ref, file_id, shelf in gathered.bound_old:
            chain = await chain_of_file(self.drive, file_id)
            async with self._turn():
                scope, rules = await approved_scope(self.session, file_ref, self.executor.library)
            reason = out_of_scope(scope, account_key=self.drive.account_key, rule_paths=rules, chain=chain,
                                  shelf=shelf)
            if reason is OutOfScope.NOT_VISIBLE:
                return Decision(action, Result.WAITING, code="season_folder_not_visible",
                                detail=f"where {file_id} is cannot be read now", **ids)
            if reason is not None:
                return _refused(action, LEFT_SCOPE, f"{reason.value}: the old video the owner bound is not "
                                                    "where its confirm bound it; nothing was moved", **ids)
        return None

    async def run_planned(self, action: str, plan: OpPlan, gathered: Planned, *, slot_id: Optional[int],
                   member_id: Optional[int], shown: Optional[int], reserve: bool,
                   check: Any, prepare: Optional[Prepare] = None) -> Decision:
        """In one turn: read everything again (``check`` returns the same
        ``Planned`` or a refusal), open the op (``prepare``: the caller's own
        writes in that turn, ``open_op``'s); then run it."""
        ids = dict(slot_id=slot_id, member_id=member_id)
        async with self._turn():
            again = await check()
            if isinstance(again, Decision):
                return again
            if again.positions != gathered.positions:
                return _conflict(action, "changed", "the files moved while the op was planned", **ids)
            found = await self._rows(CloudFile.id.in_(plan.file_refs))
            foreign = sorted(r.id for r in found if r.account_key != self.drive.account_key)
            if foreign or len(found) != len(plan.file_refs):
                return _refused(action, "legacy_unconfirmed",
                                f"files {foreign} are from before the ledger or of another account; "
                                "confirm them first (U6)", **ids)
            reservations = ([Reservation(gathered.season_id, gathered.official_name, slot_id)]
                            if reserve and gathered.season_id and slot_id else [])
            try:
                op_id = await self.executor.open_op_in_turn(plan, positions=gathered.positions,
                                                            reservations=reservations, prepare=prepare,
                                                            shown_slot_version=shown)
            except OpRefused as refused:
                await self.session.rollback()
                return _conflict(action, "op_in_flight", str(refused), **ids)
        state = await self.executor.run(op_id)
        logger.info("[ledger-ops] %s of slot %s: op %s %s", action, slot_id, op_id, state.value if state else None)
        return await self.answer(action, op_id, state, **ids)

    async def answer(self, action: str, op_id: int, state: Optional[OpState], **ids) -> Decision:
        """What an op that ran says: an op stopped for the owner brings its
        ``error_code`` and ``error_detail`` (read in a turn of its own)."""
        result = _RESULT_OF_STATE.get(state, Result.WAITING)
        code, detail = None, ""
        if state is OpState.NEEDS_OWNER:
            async with self._turn():
                op = await self.session.get(LedgerOp, op_id, populate_existing=True)
                if op is not None:
                    code, detail = op.error_code, op.error_detail or ""
        return Decision(action, result, op_id=op_id, op_state=state.value if state else None, code=code,
                        detail=detail, **ids)

    # Replace

    async def replace(self, slot_id: int, member_id: int, shown_slot_version: Optional[int], *,
                      trigger: OpTrigger = OpTrigger.OWNER,
                      classification: Optional[Classification] = None) -> Decision:
        action = Action.REPLACE.value
        async with downloader_lane():
            async with self._turn():
                gathered = await self._replace_inputs(slot_id, member_id, shown_slot_version)
                if not isinstance(gathered, Decision):
                    await self._wanted_again(member_id)
            if isinstance(gathered, Decision):
                return gathered
            refused = await self._out_of_scope(action, gathered, slot_id=slot_id, member_id=member_id)
            if refused is not None:
                return refused
            versions_id = await self.drive.create_child_folder(gathered.versions_parent, VERSIONS_FOLDER)
            taken = await self._shelf_taken(versions_id)
            if taken is None:
                return Decision(action, Result.WAITING, slot_id, member_id, code="listing_incomplete",
                                detail=f"{versions_id} is not listed in full")
            f = gathered.files
            target = SlotTarget(slot_id, gathered.official_name, gathered.season_id, versions_id, taken)
            plan = plan_replace(
                target, f["incoming"], f["outgoing"], trigger=trigger, multi_version=f["multi_version"],
                sibling_videos=f["siblings"], incoming_subtitles=f["incoming_subtitles"],
                outgoing_subtitles=f["outgoing_subtitles"], classification=classification,
            )
            if isinstance(plan, Refused):
                return _refused(action, plan.reason, plan.detail, slot_id=slot_id, member_id=member_id)
            return await self.run_planned(action, plan, gathered, slot_id=slot_id, member_id=member_id,
                                   shown=shown_slot_version, reserve=True,
                                   check=lambda: self._replace_inputs(slot_id, member_id, shown_slot_version))

    async def _wanted_again(self, member_id: int) -> None:
        """Inside a turn: the release of a version the owner takes is no
        longer excluded (``TorrentRepository.lift_exclusion``; a ``fill``
        does it once its video is official, ``LedgerExecutor._bind_member``)."""
        member = await self.session.get(SlotMember, member_id)
        if member is not None and member.torrent_id is not None:
            await TorrentRepository(self.session).lift_exclusion(member.torrent_id)

    async def _replace_inputs(self, slot_id: int, member_id: int,
                              shown: Optional[int]) -> Union[Decision, Planned]:
        action = Action.REPLACE.value
        ids = dict(slot_id=slot_id, member_id=member_id)
        found = await self._slot(action, slot_id, member_id, shown)
        if isinstance(found, Decision):
            return found
        slot, member = found
        if slot.op_id is not None:
            return _conflict(action, "op_in_flight", f"op {slot.op_id} is changing this episode", **ids)
        if MemberDisposition(member.disposition) is not MemberDisposition.AWAITING_OWNER or member.file_ref is None:
            return _refused(action, "not_awaiting", "this version is not waiting for a decision", **ids)
        incoming = await self.session.get(CloudFile, member.file_ref, populate_existing=True)
        if (incoming is None or Placement(incoming.placement) is not Placement.INBOX
                or FileKind(incoming.kind) is not FileKind.VIDEO or incoming.op_id is not None):
            return _refused(action, "not_in_inbox", "the new version is no longer in the inbox", **ids)
        official = await self._official(action, slot, **ids)
        if isinstance(official, Decision):
            return official
        active, outgoing = official
        siblings = await self._rows(
            CloudFile.attempt_id == incoming.attempt_id, CloudFile.slot_id == slot.id,
            CloudFile.placement == Placement.INBOX, CloudFile.kind == FileKind.VIDEO,
            CloudFile.id != incoming.id, CloudFile.op_id.is_(None))
        stems = {video_stem(ledger_file(r).name) for r in [incoming, *siblings]}
        incoming_subtitles = [r for r in await self._rows(
            CloudFile.attempt_id == incoming.attempt_id, CloudFile.slot_id == slot.id,
            CloudFile.placement == Placement.INBOX, CloudFile.kind == FileKind.SUBTITLE, CloudFile.op_id.is_(None))
            if subtitle_stem(ledger_file(r).name) in stems]
        outgoing_subtitles = await self._rows(
            CloudFile.slot_id == slot.id, CloudFile.placement == Placement.OFFICIAL,
            CloudFile.kind == FileKind.SUBTITLE, CloudFile.op_id.is_(None))
        slot_videos = await self._rows(CloudFile.slot_id == slot.id, CloudFile.kind == FileKind.VIDEO,
                                       CloudFile.placement.in_([Placement.OFFICIAL, Placement.SHELF]))
        members = await self._members_by_file([incoming.id, outgoing.id, *(r.id for r in siblings)])
        rows = [incoming, outgoing, *siblings, *incoming_subtitles, *outgoing_subtitles]
        return Planned(
            files={
                "incoming": ledger_file(incoming, members.get(incoming.id)),
                "outgoing": ledger_file(outgoing, members.get(outgoing.id)),
                "siblings": [ledger_file(r, members.get(r.id)) for r in siblings],
                "incoming_subtitles": [ledger_file(r) for r in incoming_subtitles],
                "outgoing_subtitles": [ledger_file(r) for r in outgoing_subtitles],
                "multi_version": is_multi_version([ledger_file(r, members.get(r.id)) for r in slot_videos],
                                                  1 + len(siblings)),
                "active_member": active.id,
            },
            positions={r.id: (r.seen_parent_id, r.seen_name) for r in rows},
            season_id=outgoing.seen_parent_id, versions_parent=outgoing.seen_parent_id,
            official_name=slot.official_name, bound_old=bound_old(outgoing),
        )

    # Shelve

    async def shelve(self, slot_id: int, member_id: int, shown_slot_version: Optional[int]) -> Decision:
        """Keep one release waiting in the inbox beside the official video:
        it goes to the Season folder's ``.versions/`` (``plan_shelve``) and
        the official video stays. The episode's official video must be the
        ledger's, in a Season folder still under the library."""
        action = Action.SHELVE.value
        ids = dict(slot_id=slot_id, member_id=member_id)
        async with downloader_lane():
            async with self._turn():
                gathered = await self._shelve_inputs(slot_id, member_id, shown_slot_version)
            if isinstance(gathered, Decision):
                return gathered
            refused = await self._out_of_scope(action, gathered, **ids)
            if refused is not None:
                return refused
            inside = await folder_under_root(self.drive, gathered.versions_parent, self.executor.library)
            if inside is None:
                return Decision(action, Result.WAITING, slot_id, member_id, code="season_folder_not_visible",
                                detail=f"where {gathered.versions_parent} is cannot be read now")
            if not inside:
                return _refused(action, "season_folder_outside_library",
                                "the official video's folder is no longer in the library; nothing was moved", **ids)
            versions_id = await self.drive.create_child_folder(gathered.versions_parent, VERSIONS_FOLDER)
            taken = await self._shelf_taken(versions_id)
            if taken is None:
                return Decision(action, Result.WAITING, slot_id, member_id, code="listing_incomplete",
                                detail=f"{versions_id} is not listed in full")
            target = SlotTarget(slot_id, gathered.official_name, gathered.season_id, versions_id, taken)
            plan = plan_shelve(target, gathered.files["video"])
            if isinstance(plan, Refused):
                return _refused(action, plan.reason, plan.detail, **ids)
            return await self.run_planned(action, plan, gathered, slot_id=slot_id, member_id=member_id,
                                          shown=shown_slot_version, reserve=False,
                                          check=lambda: self._shelve_inputs(slot_id, member_id, shown_slot_version),
                                          prepare=lambda _repo, _op_id: self._moved_version(slot_id))

    async def _moved_version(self, slot_id: int) -> bool:
        """In the turn that opens a shelve: the episode's version moves, so a
        page that still shows the release waiting in the inbox cannot send a
        decision about it (a reject would trash it from the shelf)."""
        moved = await self.session.execute(
            update(EpisodeSlot).where(EpisodeSlot.id == slot_id).values(version=EpisodeSlot.version + 1)
            .execution_options(synchronize_session=False))
        return moved.rowcount == 1

    async def _shelve_inputs(self, slot_id: int, member_id: int,
                             shown: Optional[int]) -> Union[Decision, Planned]:
        action = Action.SHELVE.value
        ids = dict(slot_id=slot_id, member_id=member_id)
        found = await self._slot(action, slot_id, member_id, shown)
        if isinstance(found, Decision):
            return found
        slot, member = found
        if slot.op_id is not None:
            return _conflict(action, "op_in_flight", f"op {slot.op_id} is changing this episode", **ids)
        if (member.id == slot.active_member_id or member.file_ref is None
                or MemberDisposition(member.disposition) is not MemberDisposition.AWAITING_OWNER):
            return _refused(action, "not_awaiting", "this version is not waiting for a decision", **ids)
        video = await self.session.get(CloudFile, member.file_ref, populate_existing=True)
        if (video is None or Placement(video.placement) is not Placement.INBOX
                or FileKind(video.kind) is not FileKind.VIDEO or video.slot_id != slot.id):
            return _refused(action, "not_in_inbox", "the new version is no longer in the inbox", **ids)
        if video.account_key != self.drive.account_key:
            return _refused(action, "legacy_unconfirmed", "the new version is of another account", **ids)
        if video.op_id is not None:
            return _conflict(action, "op_in_flight", f"op {video.op_id} holds this version", **ids)
        official = await self._official(action, slot, **ids)
        if isinstance(official, Decision):
            return official
        _, current = official
        return Planned(
            files={"video": ledger_file(video, member)},
            positions={r.id: (r.seen_parent_id, r.seen_name) for r in (video, current)},
            season_id=current.seen_parent_id, versions_parent=current.seen_parent_id,
            official_name=slot.official_name, bound_old=bound_old(current),
        )

    # Switch

    async def switch(self, slot_id: int, member_id: int, shown_slot_version: Optional[int]) -> Decision:
        action = Action.SWITCH.value
        async with downloader_lane():
            async with self._turn():
                gathered = await self._switch_inputs(slot_id, member_id, shown_slot_version)
                if not isinstance(gathered, Decision):
                    await self._wanted_again(member_id)
            if isinstance(gathered, Decision):
                return gathered
            refused = await self._out_of_scope(action, gathered, slot_id=slot_id, member_id=member_id)
            if refused is not None:
                return refused
            f = gathered.files
            taken = await self._shelf_taken(gathered.versions_parent)
            if taken is None:
                return Decision(action, Result.WAITING, slot_id, member_id, code="listing_incomplete")
            taken = taken - {f["wanted"].name}
            target = SlotTarget(slot_id, gathered.official_name, gathered.season_id, gathered.versions_parent, taken)
            plan = plan_switch(target, f["wanted"], f["current"], current_label=f["current_label"],
                               outgoing_subtitles=f["outgoing_subtitles"],
                               incoming_subtitles=f["incoming_subtitles"], kept_names=f["kept_names"])
            if isinstance(plan, Refused):
                return _refused(action, plan.reason, plan.detail, slot_id=slot_id, member_id=member_id)
            return await self.run_planned(action, plan, gathered, slot_id=slot_id, member_id=member_id,
                                   shown=shown_slot_version, reserve=True,
                                   check=lambda: self._switch_inputs(slot_id, member_id, shown_slot_version))

    async def _switch_inputs(self, slot_id: int, member_id: int,
                             shown: Optional[int]) -> Union[Decision, Planned]:
        action = Action.SWITCH.value
        ids = dict(slot_id=slot_id, member_id=member_id)
        found = await self._slot(action, slot_id, member_id, shown)
        if isinstance(found, Decision):
            return found
        slot, member = found
        if slot.op_id is not None:
            return _conflict(action, "op_in_flight", f"op {slot.op_id} is changing this episode", **ids)
        if member.id == slot.active_member_id:
            return _refused(action, "already_official", "this version is the official one", **ids)
        wanted = None if member.file_ref is None else await self.session.get(CloudFile, member.file_ref,
                                                                              populate_existing=True)
        if (wanted is None or Placement(wanted.placement) is not Placement.SHELF or wanted.slot_id != slot.id
                or wanted.op_id is not None or wanted.seen_parent_id is None):
            return _refused(action, "not_on_the_shelf", "this version is not kept in .versions/", **ids)
        official = await self._official(action, slot, **ids)
        if isinstance(official, Decision):
            return official
        active, current = official
        label = active.edition_label or (current.edition_label if current.edition_label else None)
        official_subtitles = await self._rows(
            CloudFile.slot_id == slot.id, CloudFile.placement == Placement.OFFICIAL,
            CloudFile.kind == FileKind.SUBTITLE, CloudFile.op_id.is_(None))
        outgoing = [s for s in official_subtitles if await self.ties.of(s, slot.id, current)]
        wanted_stem = video_stem(ledger_file(wanted).name)
        incoming = [s for s in await self._rows(
            CloudFile.slot_id == slot.id, CloudFile.placement == Placement.SHELF,
            CloudFile.kind == FileKind.SUBTITLE, CloudFile.op_id.is_(None))
            if subtitle_stem(ledger_file(s).name) == wanted_stem]
        if wanted.attempt_id is not None:
            incoming += [s for s in await self._rows(
                CloudFile.attempt_id == wanted.attempt_id, CloudFile.placement == Placement.INBOX,
                CloudFile.kind == FileKind.SUBTITLE, CloudFile.op_id.is_(None))
                if s.slot_id in (None, slot.id) and await self.ties.of(s, slot.id, wanted)]
        leaving = {s.id for s in outgoing}
        kept = [s for s in official_subtitles if s.id not in leaving]
        rows = [wanted, current, *outgoing, *incoming]
        return Planned(
            files={"wanted": ledger_file(wanted, member), "current": ledger_file(current, active),
                   "current_label": label,
                   "outgoing_subtitles": [ledger_file(s) for s in outgoing],
                   "incoming_subtitles": [ledger_file(s) for s in incoming],
                   "kept_names": frozenset(ledger_file(s).name for s in kept)},
            positions={r.id: (r.seen_parent_id, r.seen_name) for r in rows},
            season_id=current.seen_parent_id, versions_parent=wanted.seen_parent_id,
            official_name=slot.official_name, bound_old=bound_old(current, wanted),
        )

    # Reject, keep, take back

    async def reject(self, slot_id: int, member_id: int, shown_slot_version: Optional[int]) -> Decision:
        action = Action.REJECT.value
        async with downloader_lane():
            async with self._turn():
                gathered = await self._reject_inputs(slot_id, member_id, shown_slot_version)
            if isinstance(gathered, Decision):
                return gathered
            refused = await self._out_of_scope(action, gathered, slot_id=slot_id, member_id=member_id)
            if refused is not None:
                return refused
            plan = gathered.files["plan"]
            return await self.run_planned(action, plan, gathered, slot_id=slot_id, member_id=member_id,
                                   shown=shown_slot_version, reserve=False,
                                   check=lambda: self._reject_inputs(slot_id, member_id, shown_slot_version))

    async def reject_in_turn(self, slot_id: int, member_id: int, *, only: Collection[str]) -> Decision:
        """Inside the turn that decides about a whole pack: open the REJECT of
        one of its releases waiting in the inbox (``waiting``, with its op);
        the caller runs it after the turn. ``only``: the cloud file IDs that
        may go; a subtitle of the release that is not one of them stays, and
        another cut among them goes in the same turn."""
        action = Action.REJECT.value
        gathered = await self._reject_inputs(slot_id, member_id, None, only)
        if isinstance(gathered, Decision):
            return gathered
        op_id = await self.executor.open_op_in_turn(gathered.files["plan"], positions=gathered.positions)
        return Decision(action, Result.WAITING, slot_id, member_id, op_id=op_id, op_state=OpState.PLANNED.value)

    async def _reject_inputs(self, slot_id: int, member_id: int, shown: Optional[int],
                             only: Optional[Collection[str]] = None) -> Union[Decision, Planned]:
        action = Action.REJECT.value
        ids = dict(slot_id=slot_id, member_id=member_id)
        found = await self._slot(action, slot_id, member_id, shown)
        if isinstance(found, Decision):
            return found
        slot, member = found
        if member.id == slot.active_member_id:
            return _refused(action, "cannot_reject_official", "the official video is never rejected", **ids)
        row = None if member.file_ref is None else await self.session.get(CloudFile, member.file_ref,
                                                                           populate_existing=True)
        if row is None or FileKind(row.kind) is not FileKind.VIDEO or row.op_id is not None:
            return _refused(action, "not_rejectable", "this version has no ledger file free to reject", **ids)
        placement = Placement(row.placement)
        stem = video_stem(ledger_file(row).name)
        if placement is Placement.INBOX:
            others = await self._rows(CloudFile.attempt_id == row.attempt_id, CloudFile.slot_id == slot.id,
                                      CloudFile.placement == Placement.INBOX, CloudFile.kind == FileKind.VIDEO,
                                      CloudFile.id != row.id)
            if only is not None:  # the cuts whose REJECT the same turn opened are gone
                others = [o for o in others if o.op_id is None or o.file_id not in only]
            subtitles = [s for s in await self._rows(
                CloudFile.attempt_id == row.attempt_id, CloudFile.slot_id == slot.id,
                CloudFile.placement == Placement.INBOX, CloudFile.kind == FileKind.SUBTITLE,
                CloudFile.op_id.is_(None)) if (not others or subtitle_stem(ledger_file(s).name) == stem)
                and (only is None or s.file_id in only)]
            plan = plan_reject([ledger_file(row), *(ledger_file(s) for s in subtitles)])
        elif placement is Placement.SHELF:
            if slot.op_id is not None:
                return _conflict(action, "op_in_flight", f"op {slot.op_id} is changing this episode", **ids)
            subtitles = [s for s in await self._rows(
                CloudFile.slot_id == slot.id, CloudFile.placement == Placement.SHELF,
                CloudFile.kind == FileKind.SUBTITLE, CloudFile.op_id.is_(None))
                if subtitle_stem(ledger_file(s).name) == stem]
            target = SlotTarget(slot.id, slot.official_name, "", row.seen_parent_id or "")
            plan = plan_reject_shelved(target, ledger_file(row, member), [ledger_file(s) for s in subtitles])
        else:
            return _refused(action, "not_rejectable", f"the file is {placement.value}", **ids)
        if isinstance(plan, Refused):
            return _refused(action, plan.reason, plan.detail, **ids)
        rows = [row, *subtitles]
        return Planned(files={"plan": plan}, positions={r.id: (r.seen_parent_id, r.seen_name) for r in rows},
                        bound_old=bound_old(row))

    async def keep(self, slot_id: int, member_id: int, shown_slot_version: Optional[int]) -> Decision:
        """Keep the official video over one release waiting in the inbox,
        as the page showed it: the member's ``kept_current_at`` is written
        (once) and nothing else; no file moves."""
        async with self._turn():
            return await self.keep_in_turn(slot_id, member_id, shown_slot_version)

    async def keep_in_turn(self, slot_id: int, member_id: int, shown_slot_version: Optional[int] = None) -> Decision:
        """``keep`` inside a turn the caller holds."""
        action = Action.KEEP.value
        ids = dict(slot_id=slot_id, member_id=member_id)
        found = await self._slot(action, slot_id, member_id, shown_slot_version)
        if isinstance(found, Decision):
            return found
        slot, member = found
        if (member.id == slot.active_member_id or member.file_ref is None
                or MemberDisposition(member.disposition) is not MemberDisposition.AWAITING_OWNER):
            return _refused(action, "not_awaiting", "this version is not waiting for a decision", **ids)
        row = await self.session.get(CloudFile, member.file_ref, populate_existing=True)
        if row is None or Placement(row.placement) is not Placement.INBOX:
            return _refused(action, "not_in_inbox", "the new version is no longer in the inbox", **ids)
        if row.op_id is not None:
            return _conflict(action, "op_in_flight", f"op {row.op_id} holds this version", **ids)
        if member.kept_current_at is None:
            member.kept_current_at = datetime.now(timezone.utc)
            await self.session.flush()
        return Decision(action, Result.KEPT, slot_id, member_id)

    async def take_back(self, slot_id: int, member_id: int, shown_slot_version: Optional[int]) -> Decision:
        """A rejected release back from the trash into its inbox folder."""
        action = Action.TAKE_BACK.value
        async with downloader_lane():
            async with self._turn():
                gathered = await self._take_back_inputs(slot_id, member_id, shown_slot_version)
            if isinstance(gathered, Decision):
                return gathered
            return await self.run_planned(action, gathered.files["plan"], gathered, slot_id=slot_id, member_id=member_id,
                                   shown=shown_slot_version, reserve=False,
                                   check=lambda: self._take_back_open(slot_id, member_id, shown_slot_version))

    async def _take_back_open(self, slot_id: int, member_id: int, shown: Optional[int]) -> Union[Decision, Planned]:
        """``_take_back_inputs`` in the turn that opens the op: the release
        comes back as a new version, so an old keep of it is forgotten."""
        found = await self._take_back_inputs(slot_id, member_id, shown)
        if not isinstance(found, Decision):
            member = await self.session.get(SlotMember, member_id, populate_existing=True)
            if member is not None and member.kept_current_at is not None:
                member.kept_current_at = None
                await self.session.flush()
        return found

    async def _take_back_inputs(self, slot_id: int, member_id: int,
                                shown: Optional[int]) -> Union[Decision, Planned]:
        action = Action.TAKE_BACK.value
        ids = dict(slot_id=slot_id, member_id=member_id)
        found = await self._slot(action, slot_id, member_id, shown)
        if isinstance(found, Decision):
            return found
        _, member = found
        if MemberDisposition(member.disposition) is not MemberDisposition.REJECTED or member.file_ref is None:
            return _refused(action, "not_rejected", "this version was not rejected", **ids)
        op = (await self.repo.inbox_rejections([member.file_ref])).get(member.file_ref)
        if op is None:
            return _refused(action, "cannot_take_back",
                            "only a release rejected from the inbox comes back; restore it in PikPak", **ids)
        if await gone_folders(self.session, [op.attempt_id]):
            return _refused(action, "download_folder_cleaned",
                            "the inbox folder the release came from is gone; restore it in PikPak", **ids)
        steps = (await self.session.execute(
            select(LedgerStep).where(LedgerStep.op_id == op.id, LedgerStep.action == StepAction.TRASH,
                                     LedgerStep.state == StepState.VERIFIED))).scalars().all()
        places = {s.file_ref: (s.from_parent_id, s.from_name) for s in steps}
        rows = [r for r in await self.repo.files(places) if Placement(r.placement) is Placement.TRASH
                and r.op_id is None]
        plan = plan_untrash([ledger_file(r) for r in rows], places)
        if isinstance(plan, Refused):
            return _refused(action, plan.reason, plan.detail, **ids)
        return Planned(files={"plan": plan}, positions={r.id: (r.seen_parent_id, r.seen_name) for r in rows})

    # Ops that stopped

    async def retry(self, op_id: int) -> Decision:
        """Also the end of a deletion given up whose end was not saved."""
        return await self._owner_answer("retry", op_id, self.executor.retry)

    async def rollback(self, op_id: int) -> Decision:
        return await self._owner_answer("rollback", op_id, self.executor.rollback)

    async def discard(self, op_id: int) -> Decision:
        """The owner gives up a stopped op (``owner_refusals``). Of a PLACE of
        one episode they keep the file that holds the official name: the op
        rolls back, its files back in the inbox and waiting for the owner,
        then one REJECT trashes them (a reject the owner may take back).
        ``done`` only once both finished; a rollback that stopped answers as
        it stopped, and its files stay waiting in New, never placed again. A
        take-back or the restore of an old swap just ends, nothing moved. A
        PURGE or a REJECT ends too: what it did not trash stays, and the answer
        that ends it names it (``_ended``)."""
        action = "discard"
        async with downloader_lane():
            async with self._turn():
                op = await self.repo.get_op(op_id)
            try:
                if op is not None and rules_of(op).discard_skips:
                    return await self._ended(action, op_id, await self.executor.give_up(op_id))
                state = await self.executor.rollback(op_id, discard=True)
            except OwnerRefused as refused:
                return Decision(action, Result.REFUSED, op_id=op_id, code=refused.code, detail=refused.detail)
            if state is not OpState.ROLLED_BACK:
                return await self.answer(action, op_id, state)
            async with self._turn():
                if not rules_of(await self.repo.get_op(op_id)).discard_trashes:
                    return Decision(action, Result.DONE, op_id=op_id,
                                    detail="what did not come back stays in the trash")
                gathered = await self._discard_inputs(op_id)
            if isinstance(gathered, Decision):
                return gathered
            plan, positions, slot_id = gathered
            async with self._turn():
                again = await self._discard_inputs(op_id)
                if isinstance(again, Decision):
                    return again
                if again[1] != positions:
                    return _conflict(action, "changed", "the files moved while the reject was planned",
                                     slot_id=slot_id, op_id=op_id)
                try:
                    reject_id = await self.executor.open_op_in_turn(plan, positions=positions)
                except OpRefused as refused:
                    await self.session.rollback()
                    return _conflict(action, "op_in_flight", str(refused), slot_id=slot_id)
            state = await self.executor.run(reject_id)
            adopted = Outcome.NONE
            if state is OpState.COMMITTED:
                try:
                    adopted = await NameHolders(self.session, self.drive,
                                                library_path=self.executor.library).adopt(slot_id)
                except DriveError as e:
                    logger.warning("[ledger-ops] discard of op %s: the kept file waits for the tick: %s", op_id, e)
                    adopted = Outcome.WAITING
        logger.info("[ledger-ops] discard of op %s: reject op %s %s, kept file %s", op_id, reject_id,
                    state.value if state else None, adopted.value)
        decision = await self.answer(action, reject_id, state, slot_id=slot_id)
        if adopted is Outcome.ADOPTED:
            decision.detail = "the existing file is the episode's official video now"
        return decision

    async def _discard_inputs(self, op_id: int) -> Union[Decision, tuple[OpPlan, dict, int]]:
        """Inside a turn: the REJECT of the files a discarded op left in the
        inbox, waiting for the owner and held by no op."""
        action = "discard"
        steps = await self.repo.steps(op_id)
        slot_id = next((s.target_slot_id for s in steps if s.target_slot_id is not None), None)
        rows = [r for r in await self.repo.files({s.file_ref for s in steps})
                if Placement(r.placement) is Placement.INBOX and r.op_id is None and r.slot_id == slot_id]
        if not rows:
            return Decision(action, Result.DONE, slot_id=slot_id, op_id=op_id,
                            detail="nothing of the download is left in the inbox")
        plan = plan_reject([ledger_file(r) for r in rows])
        if isinstance(plan, Refused):
            return _refused(action, plan.reason, plan.detail, slot_id=slot_id, op_id=op_id)
        return plan, {r.id: (r.seen_parent_id, r.seen_name) for r in rows}, slot_id

    # An episode with no official video

    async def place(self, slot_id: int, member_id: int, shown_slot_version: Optional[int]) -> Decision:
        """Put a waiting release of an episode that has no official video
        under its official name: the tidy runs now on the release's files of
        the episode (``held``), as for a download that just completed, with
        the picked video as the episode's official one (``plan_place``
        ``chosen``): the release's other cuts go to ``.versions/``. The files
        stay bound and waiting until the turn that opens the PLACE, so a read
        of the cloud that cannot tell (``waiting_for_files``, ``drive_error``)
        leaves the release waiting in New and no later tidy takes it with its
        own pick. Its PLACE moves nothing over a file that holds the name
        (``name_taken``)."""
        action = Action.PLACE.value
        ids = dict(slot_id=slot_id, member_id=member_id)
        if self.retidy is None:
            return _refused(action, "unsupported_action", "no tidy runs here", **ids)
        async with downloader_lane():
            async with self._turn():
                found = await self._place_inputs(slot_id, member_id, shown_slot_version)
                if not isinstance(found, Decision):
                    await self._wanted_again(member_id)
            if isinstance(found, Decision):
                return found
            attempt_id, refs, video_ref = found
            result = await self.retidy(attempt_id, chosen={slot_id: video_ref}, held=refs)
        return await self._placed(action, slot_id, member_id, result)

    async def _place_inputs(self, slot_id: int, member_id: int,
                            shown: Optional[int]) -> Union[Decision, tuple[int, list[int], int]]:
        action = Action.PLACE.value
        ids = dict(slot_id=slot_id, member_id=member_id)
        found = await self._slot(action, slot_id, member_id, shown)
        if isinstance(found, Decision):
            return found
        slot, member = found
        if slot.op_id is not None:
            return _conflict(action, "op_in_flight", f"op {slot.op_id} is changing this episode", **ids)
        official = await self._rows(CloudFile.slot_id == slot.id, CloudFile.placement == Placement.OFFICIAL,
                                    CloudFile.kind == FileKind.VIDEO)
        if slot.active_member_id is not None or official:
            return _refused(action, "episode_has_official", "the episode has an official video; replace it", **ids)
        if MemberDisposition(member.disposition) is not MemberDisposition.AWAITING_OWNER or member.file_ref is None:
            return _refused(action, "not_awaiting", "this version is not waiting for a decision", **ids)
        video = await self.session.get(CloudFile, member.file_ref, populate_existing=True)
        if (video is None or Placement(video.placement) is not Placement.INBOX or FileKind(video.kind) is not FileKind.VIDEO
                or video.slot_id != slot.id or video.attempt_id is None):
            return _refused(action, "not_in_inbox", "the new version is no longer in the inbox", **ids)
        if video.account_key != self.drive.account_key:
            return _refused(action, "legacy_unconfirmed", "the new version is of another account", **ids)
        if video.op_id is not None:
            return _conflict(action, "op_in_flight", f"op {video.op_id} holds this version", **ids)
        attempt = await self.session.get(DownloadAttempt, video.attempt_id, populate_existing=True)
        torrent = None if attempt is None or attempt.torrent_id is None else await self.session.get(
            Torrent, attempt.torrent_id, populate_existing=True)
        if torrent is None or torrent.bangumi_id is None:
            return _refused(action, "torrent_gone", "the release's torrent is no longer in a card", **ids)
        rows = await self._rows(CloudFile.attempt_id == video.attempt_id, CloudFile.slot_id == slot.id,
                                CloudFile.placement == Placement.INBOX, CloudFile.op_id.is_(None))
        return video.attempt_id, [r.id for r in rows], video.id

    async def _placed(self, action: str, slot_id: int, member_id: int, result: Any) -> Decision:
        """What the tidy did with the release ``place`` gave back to it."""
        ids = dict(slot_id=slot_id, member_id=member_id)
        if result is not None and result.problem is not None:
            return Decision(action, Result.NEEDS_OWNER, code=result.problem.value, op_id=result.op_id, **ids)
        if result is not None and result.op_id is not None:
            return await self.answer(action, result.op_id, result.op_state, **ids)
        if result is not None and slot_id in result.waiting_slots:
            return Decision(action, Result.NEEDS_OWNER, code="awaiting_decision",
                            detail="the episode is taken again; the release waits in the version center", **ids)
        return Decision(action, Result.WAITING, code="waiting_for_files",
                        detail="the tidy places the release on its next pass", **ids)

    async def _owner_answer(self, action: str, op_id: int, call) -> Decision:
        try:
            state = await call(op_id)
        except OwnerRefused as refused:
            return Decision(action, Result.REFUSED, op_id=op_id, code=refused.code, detail=refused.detail)
        return await self._ended(action, op_id, state)

    async def _ended(self, action: str, op_id: int, state: Optional[OpState]) -> Decision:
        """``answer``, with the files the owner gave up (``left``) of an op
        that is over: one that is not may still be ended another way."""
        decision = await self.answer(action, op_id, state)
        if state is OpState.COMMITTED:
            decision.left = await self.executor.left_of(op_id)
        return decision

    async def retry_subtitles(self, slot_id: int) -> Decision:
        """The subtitles ``pending_subtitles`` finds for the slot's official
        video now: another cut's or release's still holding an official name
        go to the shelf beside their video, then the official video's own
        take the official names. ``done`` only when none is left pending;
        an op that committed with one still out of place answers
        ``needs_owner`` (``subtitle_failed``), and it stays listed."""
        action = "retry_subtitles"
        async with downloader_lane():
            async with self._turn():
                gathered = await self._subtitle_inputs(slot_id)
            if isinstance(gathered, Decision):
                return gathered
            decision = await self.run_planned(action, gathered.files["plan"], gathered, slot_id=slot_id, member_id=None,
                                       shown=None, reserve=False, check=lambda: self._subtitle_inputs(slot_id))
        if decision.result is not Result.DONE:
            return decision
        async with self._turn():
            left = await pending_subtitles(self.session, slot_id)
            failed = [] if not left else (await self.session.execute(
                select(LedgerStep.detail).where(LedgerStep.op_id == decision.op_id, LedgerStep.state == StepState.FAILED,
                                                LedgerStep.file_ref.in_(left)))).scalars().all()
        if not left:
            return decision
        return Decision(action, Result.NEEDS_OWNER, slot_id=slot_id, op_id=decision.op_id,
                        op_state=decision.op_state, code=SUBTITLE_FAILED,
                        detail="; ".join(d for d in failed if d) or f"files {left} are still out of place")

    async def _subtitle_inputs(self, slot_id: int) -> Union[Decision, Planned]:
        action = "retry_subtitles"
        slot = await self.session.get(EpisodeSlot, slot_id, populate_existing=True)
        if slot is None:
            return _refused(action, "not_found", slot_id=slot_id)
        if slot.op_id is not None:
            return _conflict(action, "op_in_flight", slot_id=slot_id)
        official = await self._official(action, slot, slot_id=slot_id)
        if isinstance(official, Decision):
            return official
        _, video = official
        pending = await self.ties.pending(slot, video)
        if not pending.files:
            return _refused(action, "nothing_to_retry", slot_id=slot_id)
        target = SlotTarget(slot.id, slot.official_name, video.seen_parent_id, "")
        shelving = [(ledger_file(f), folder, name) for f, folder, name in pending.leaving]
        plan = plan_subtitles(target, ledger_file(video), [ledger_file(r) for r in pending.incoming], shelving)
        if isinstance(plan, Refused):
            return _refused(action, plan.reason, plan.detail, slot_id=slot_id)
        return Planned(files={"plan": plan},
                        positions={r.id: (r.seen_parent_id, r.seen_name) for r in pending.files})

    # Purge

    async def purge_in_turn(self, rows: Sequence[CloudFile]) -> Optional[int]:
        """Inside the turn that decides it: open the PURGE of these files,
        with what it may touch frozen; its ID, None when there is none. A
        card's delete calls it while the torrents' rows are still there
        (``purgeable_files``). The caller found no other op holding the files
        and runs the PURGE after the turn (``finish_ops``)."""
        if not rows:
            return None
        approved = {r.id: await approved_scope(self.session, r.id, self.executor.library) for r in rows
                    if CloudOrigin(r.origin) is CloudOrigin.OWNER_CONFIRMED}
        return await self.repo.open_purge(rows, account_key=self.drive.account_key, approved=approved)


async def purgeable_files(session: AsyncSession, account_key: str, torrent_ids: Collection[int]) -> list[CloudFile]:
    """The ledger files of ``torrent_ids`` a card's delete trashes: those of
    their attempts and those their members are bound to, not trashed or gone."""
    ids = [t for t in torrent_ids if t is not None]
    if not ids:
        return []
    attempts = select(DownloadAttempt.id).where(DownloadAttempt.torrent_id.in_(ids))
    bound = select(SlotMember.file_ref).where(SlotMember.torrent_id.in_(ids), SlotMember.file_ref.is_not(None))
    result = await session.execute(
        select(CloudFile).where(
            CloudFile.account_key == account_key,
            CloudFile.attempt_id.in_(attempts) | CloudFile.id.in_(bound),
            CloudFile.placement.not_in([Placement.TRASH, Placement.GONE]),
        ).order_by(CloudFile.id).execution_options(populate_existing=True))
    return list(result.scalars())


async def gone_folders(session: AsyncSession, attempt_ids: Collection[int]) -> set[int]:
    """Of ``attempt_ids``, those whose inbox folder is gone
    (``InventoryNote.folder_gone``): a file taken back would return into the
    trash."""
    result = await session.execute(select(DownloadAttempt.id, DownloadAttempt.problem_detail)
                                   .where(DownloadAttempt.id.in_(set(attempt_ids))))
    return {attempt_id for attempt_id, note in result.all() if InventoryNote.read(note).folder_gone()}


def failed_subtitle_steps(slot_id: int) -> Select:
    """Each failed step of a committed op that moved a subtitle of the slot,
    with the subtitle, oldest first: the subtitles ``SubtitleTies.pending``
    judges by the slot's official video now."""
    return (
        select(LedgerStep, CloudFile).join(LedgerOp, LedgerOp.id == LedgerStep.op_id)
        .join(CloudFile, CloudFile.id == LedgerStep.file_ref)
        .where(LedgerStep.target_slot_id == slot_id, LedgerStep.state == StepState.FAILED,
               LedgerStep.required.is_(False), detail_says_subtitle_failed(),
               LedgerOp.state == OpState.COMMITTED, CloudFile.kind == FileKind.SUBTITLE,
               CloudFile.placement.not_in([Placement.TRASH, Placement.GONE]))
        .order_by(LedgerStep.id).execution_options(populate_existing=True)
    )


async def pending_subtitles(session: AsyncSession, slot_id: int) -> list[int]:
    """The subtitles ``retry_subtitles`` would move for the slot now (none
    while the slot has no official video the ledger shows in its Season
    folder)."""
    slot = await session.get(EpisodeSlot, slot_id, populate_existing=True)
    official = None if slot is None else await official_video(session, slot)
    if official is None:
        return []
    return sorted(f.id for f in (await SubtitleTies(session).pending(slot, official)).files)


async def official_video(session: AsyncSession, slot: EpisodeSlot) -> Optional[CloudFile]:
    """The slot's official video by its ledger file, when the ledger shows it
    official in its Season folder."""
    if slot.active_member_id is None:
        return None
    active = await session.get(SlotMember, slot.active_member_id, populate_existing=True)
    row = None if active is None or active.file_ref is None else await session.get(
        CloudFile, active.file_ref, populate_existing=True)
    if (row is None or Placement(row.placement) is not Placement.OFFICIAL or FileKind(row.kind) is not FileKind.VIDEO
            or row.slot_id != slot.id or row.seen_parent_id is None):
        return None
    return row


async def _rows(session: AsyncSession, *where) -> list[CloudFile]:
    result = await session.execute(
        select(CloudFile).where(*where).order_by(CloudFile.id).execution_options(populate_existing=True))
    return list(result.scalars())


async def _members_by_file(session: AsyncSession, refs: Iterable[int]) -> dict[int, SlotMember]:
    refs = list(refs)
    if not refs:
        return {}
    result = await session.execute(select(SlotMember).where(SlotMember.file_ref.in_(refs)))
    return {m.file_ref: m for m in result.scalars()}


def _name_stem(name: str) -> str:
    extension = known_extension(name)
    return name[: len(name) - len(extension)] if extension else name


@dataclass(frozen=True)
class PendingSubtitles:
    """The subtitles a committed op left out of place that the slot's
    official video now wants moved: ``incoming``, its own (in the inbox,
    on the shelf, or in an op's ``prepared/``) to their official names;
    ``leaving``, another cut's or release's still under an official name,
    each with the folder and name it goes to on the shelf."""

    incoming: tuple[CloudFile, ...] = ()
    leaving: tuple[tuple[CloudFile, str, str], ...] = ()

    @property
    def files(self) -> list[CloudFile]:
        return [*(f for f, _, _ in self.leaving), *self.incoming]


class SubtitleTies:
    """Which video a subtitle is of, as its attempt's first tidy tied it by
    its path in the torrent, read by file ID from the ledger."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def of(self, subtitle: CloudFile, slot_id: int, video: CloudFile) -> bool:
        """Whether a subtitle is ``video``'s own: of this slot's episode, then
        of that video, or of its edition alone. A subtitle of another
        episode, of the whole episode, of another attempt or put in the
        Season folder by the owner is no video's own."""
        if subtitle.attempt_id is None or subtitle.attempt_id != video.attempt_id or not subtitle.source_rel_path:
            return False
        return await self._ties(await self.first_tie(subtitle), slot_id, video)

    async def _ties(self, tied: Optional[EpisodeVerdict], slot_id: int, video: CloudFile) -> bool:
        if tied is None or tied.slot_id != slot_id:
            return False
        if tied.video_ref is not None:
            return tied.video_ref == video.id
        if tied.edition is None:
            return False
        member = (await _members_by_file(self.session, [video.id])).get(video.id)
        return tied.edition is ledger_file(video, member).edition_kind

    async def first_tie(self, subtitle: CloudFile) -> Optional[EpisodeVerdict]:
        """The subtitle's verdict among every video of its attempt, read as
        tidy read the attempt (its torrent's title, its rule's season, the
        owner's assigned episode)."""
        if subtitle.attempt_id is None or not subtitle.source_rel_path:
            return None
        attempt = await self.session.get(DownloadAttempt, subtitle.attempt_id)
        if attempt is None:
            return None
        torrent = None if attempt.torrent_id is None else await self.session.get(Torrent, attempt.torrent_id)
        bangumi = None if torrent is None or torrent.bangumi_id is None else await BangumiRepository(
            self.session).get_by_id(torrent.bangumi_id)
        videos = await _rows(self.session, CloudFile.attempt_id == attempt.id, CloudFile.kind == FileKind.VIDEO)
        files = [AttemptFile(r.id, r.source_rel_path or (r.seen_name or ""), r.size, FileKind.VIDEO)
                 for r in videos]
        files.append(AttemptFile(subtitle.id, subtitle.source_rel_path, subtitle.size, FileKind.SUBTITLE))
        classify = attempt_classifier(
            files, (torrent.name or "") if torrent is not None else "",
            season=None if bangumi is None else bangumi.season,
            assigned_episode=InventoryNote.read(attempt.problem_detail).assigned())
        return subtitle_verdict(classify, subtitle.id, {r.id: r.slot_id for r in videos if r.slot_id is not None})

    async def _official_own(self, subtitle: CloudFile, slot_id: int, official: CloudFile) -> bool:
        """Whether the official video wants ``subtitle`` under an official
        name: one of its own, or of the whole episode of its release. One
        whose tie cannot be read counts only while it is in the inbox, as
        the official video's attempt's."""
        if subtitle.attempt_id is None or subtitle.attempt_id != official.attempt_id:
            return False
        tied = await self.first_tie(subtitle)
        if tied is None:
            return Placement(subtitle.placement) is Placement.INBOX
        if tied.slot_id != slot_id:
            return False
        if tied.video_ref is None and tied.edition is None:
            return True
        return await self._ties(tied, slot_id, official)

    async def _beside_its_video(self, subtitle: CloudFile, slot_id: int) -> Optional[tuple[str, str]]:
        """The folder and name beside the one shelved video of the slot the
        subtitle is of: that video's name with the subtitle's suffix."""
        tied = await self.first_tie(subtitle)
        if tied is None or tied.slot_id != slot_id or (tied.video_ref is None and tied.edition is None):
            return None
        shelved = await _rows(self.session, CloudFile.attempt_id == subtitle.attempt_id,
                              CloudFile.slot_id == slot_id, CloudFile.kind == FileKind.VIDEO,
                              CloudFile.placement == Placement.SHELF, CloudFile.op_id.is_(None))
        owners = [v for v in shelved if v.seen_parent_id and await self._ties(tied, slot_id, v)]
        if len(owners) != 1:
            return None
        (video,) = owners
        return video.seen_parent_id, _name_stem(ledger_file(video).name) + subtitle_suffix(ledger_file(subtitle).name)

    async def pending(self, slot: EpisodeSlot, official: CloudFile) -> PendingSubtitles:
        """Each subtitle a committed op of the slot failed to move, judged by
        the official video now and the ledger's file IDs, never by which op
        failed: one the official video wants and that is not under its
        official name comes in; another's still under an official name goes
        beside its video on the shelf (else where its failed shelving step
        put it); any other is left where it is and not pending (the next
        switch to its cut takes it). A shared, manual or other episode's
        subtitle is never one."""
        last: dict[int, tuple[CloudFile, LedgerStep]] = {}
        for step, f in (await self.session.execute(failed_subtitle_steps(slot.id))).all():
            last[f.id] = (f, step)
        season = official.seen_parent_id
        incoming: list[CloudFile] = []
        leaving: list[tuple[CloudFile, str, str]] = []
        for f, step in last.values():
            if f.op_id is not None:
                continue
            placement = Placement(f.placement)
            if await self._official_own(f, slot.id, official):
                name = slot.official_name + subtitle_suffix(ledger_file(f).name)
                if not (placement is Placement.OFFICIAL and f.seen_parent_id == season and f.seen_name == name):
                    incoming.append(f)
            elif placement is Placement.OFFICIAL:
                beside = await self._beside_its_video(f, slot.id)
                if beside is None and Placement(step.to_placement) is Placement.SHELF and step.to_parent_id \
                        and step.to_name:
                    beside = (step.to_parent_id, step.to_name)
                if beside is not None:
                    leaving.append((f, *beside))
        moving = {f.id for f in incoming} | {f.id for f, _, _ in leaving}
        held = {r.seen_name for r in await _rows(
            self.session, CloudFile.slot_id == slot.id, CloudFile.placement == Placement.OFFICIAL,
            CloudFile.kind == FileKind.SUBTITLE, CloudFile.seen_parent_id == season) if r.id not in moving}
        incoming = [f for f in incoming if slot.official_name + subtitle_suffix(ledger_file(f).name) not in held]
        return PendingSubtitles(tuple(incoming), tuple(leaving))
