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
* ``keep``: nothing changes; the release keeps waiting.
* ``take_back``: a rejected release comes back from the trash to its inbox
  folder, waiting for the owner again.
* ``retry`` / ``rollback`` of an op that stopped for the owner
  (``LedgerExecutor``); ``retry_subtitles`` of subtitles a committed op
  could not move.
* ``purge``: the ledger files of torrents a card's delete takes with it go
  to the trash (``plan_purge``); a file the ledger does not know, the
  owner's own subtitle included, is never touched (#7).

A decision a page sent names the slot's version the page showed
(``shown_slot_version``): a slot that changed since is a ``conflict``
(``version_conflict``) and nothing is written. Reads and writes take short
queue turns; each cloud call runs out of the queue, in the downloader lane
(``docs/agents/locks.md``).

``auto_upgrade`` is the tidy's: a later release of a single-version episode
that the version rules call an upgrade of the official one (same line, a
newer version mark: ``ledger_upgrade``) replaces it by itself, the same
safe way.
"""

from __future__ import annotations

import logging
import posixpath
from collections.abc import AsyncIterator, Collection, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional, Union

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.editions import EditionKind
from module.domain.file_classify import (
    AttemptFile,
    Classification,
    EpisodeVerdict,
    attempt_classifier,
    subtitle_verdict,
)
from module.domain.ledger_plan import (
    LedgerFile,
    OpPlan,
    Refused,
    SlotTarget,
    is_multi_version,
    plan_purge,
    plan_reject,
    plan_reject_shelved,
    plan_replace,
    plan_subtitles,
    plan_switch,
    plan_untrash,
    subtitle_stem,
    video_stem,
)
from module.domain.ledger_states import (
    FileKind,
    MemberDisposition,
    OpKind,
    OpState,
    OpTrigger,
    Placement,
    StepAction,
    StepState,
)
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import CloudFile, DownloadAttempt, LedgerOp, LedgerStep
from module.domain.models.torrent import Torrent
from module.repositories.bangumi import BangumiRepository
from module.repositories.batching import in_chunks
from module.repositories.ledger import LedgerRepository
from module.services.downloader.cloud_drive import CloudDrive, DriveError
from module.services.inbox import InventoryNote
from module.services.ledger_executor import (
    SUBTITLE_FAILED,
    LedgerExecutor,
    OpRefused,
    OwnerRefused,
    Reservation,
)

logger = logging.getLogger(__name__)

VERSIONS_FOLDER = ".versions"


class Action(str, Enum):
    REPLACE = "replace"
    REJECT = "reject"
    KEEP = "keep"
    SWITCH = "switch"
    TAKE_BACK = "take_back"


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

    def json(self) -> dict[str, Any]:
        return {
            "action": self.action, "result": self.result.value, "slot_id": self.slot_id,
            "member_id": self.member_id, "op_id": self.op_id, "op_state": self.op_state,
            "code": self.code, "detail": self.detail,
        }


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


@dataclass(frozen=True)
class _Planned:
    """What a decision read in one turn: the plan's inputs, and the folder
    the op needs made or listed out of the queue."""

    files: dict[str, Any]
    positions: dict[int, tuple[Optional[str], Optional[str]]]
    season_id: Optional[str] = None
    versions_parent: Optional[str] = None
    """A Season folder whose ``.versions/`` the op needs (made by ID)."""
    official_name: str = ""


def ledger_file(row: CloudFile, member: Optional[SlotMember] = None) -> LedgerFile:
    """A ledger row as the planners see it: its name as the cloud last
    showed it, its edition as its member's (else its own)."""
    edition_kind = member.edition_kind if member is not None and member.edition_kind else row.edition_kind
    edition_label = member.edition_label if member is not None and member.edition_label else row.edition_label
    return LedgerFile(
        row.id, FileKind(row.kind), Placement(row.placement),
        row.seen_name or posixpath.basename(row.source_rel_path or ""),
        slot_id=row.slot_id, attempt_id=row.attempt_id, mime_type=row.mime_type,
        edition_kind=EditionKind(edition_kind) if edition_kind else None, edition_label=edition_label,
        size=row.size,
    )


def _refused(action: str, code: str, detail: str = "", **ids) -> Decision:
    return Decision(action, Result.REFUSED, code=code, detail=detail, **ids)


def _conflict(action: str, code: str, detail: str = "", **ids) -> Decision:
    return Decision(action, Result.CONFLICT, code=code, detail=detail, **ids)


class LedgerOps:
    """The owner's decisions on one drive's account."""

    def __init__(self, session: AsyncSession, drive: CloudDrive, *, library_path: str,
                 inbox: Optional[str] = None, executor: Optional[LedgerExecutor] = None):
        self.session = session
        self.drive = drive
        self.repo = LedgerRepository(session)
        self.executor = executor or LedgerExecutor(session, drive, library_path=library_path, inbox=inbox)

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
        is then no sibling of a replace), then keeps, switches, replaces;
        answered in the order sent."""
        order = {Action.REJECT: 0, Action.KEEP: 1, Action.TAKE_BACK: 2, Action.SWITCH: 3, Action.REPLACE: 4}
        answers: dict[int, Decision] = {}
        for index in sorted(range(len(items)), key=lambda i: (order[items[i].action], i)):
            item = items[index]
            try:
                answers[index] = await self.decide(item)
            except DriveError as e:
                answers[index] = Decision(item.action.value, Result.WAITING, item.slot_id, item.member_id,
                                          code="drive_error", detail=str(e))
        return [answers[i] for i in range(len(items))]

    async def decide(self, item: DecisionItem) -> Decision:
        handler = {
            Action.REPLACE: self.replace, Action.REJECT: self.reject, Action.KEEP: self.keep,
            Action.SWITCH: self.switch, Action.TAKE_BACK: self.take_back,
        }[Action(item.action)]
        return await handler(item.slot_id, item.member_id, item.shown_slot_version)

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
        result = await self.session.execute(
            select(CloudFile).where(*where).order_by(CloudFile.id).execution_options(populate_existing=True))
        return list(result.scalars())

    async def _members_by_file(self, refs: Iterable[int]) -> dict[int, SlotMember]:
        refs = list(refs)
        if not refs:
            return {}
        result = await self.session.execute(select(SlotMember).where(SlotMember.file_ref.in_(refs)))
        return {m.file_ref: m for m in result.scalars()}

    async def _shelf_taken(self, versions_id: str) -> Optional[frozenset[str]]:
        listing = await self.drive.children(versions_id)
        if not listing.exhaustive:
            return None
        return frozenset(entry.name for _, entry in listing.entries)

    async def _run(self, action: str, plan: OpPlan, gathered: _Planned, *, slot_id: Optional[int],
                   member_id: Optional[int], shown: Optional[int], reserve: bool,
                   check: Any) -> Decision:
        """In one turn: read everything again (``check`` returns the same
        ``_Planned`` or a refusal), open the op; then run it."""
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
                                                            reservations=reservations, shown_slot_version=shown)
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
            if isinstance(gathered, Decision):
                return gathered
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
            return await self._run(action, plan, gathered, slot_id=slot_id, member_id=member_id,
                                   shown=shown_slot_version, reserve=True,
                                   check=lambda: self._replace_inputs(slot_id, member_id, shown_slot_version))

    async def _replace_inputs(self, slot_id: int, member_id: int,
                              shown: Optional[int]) -> Union[Decision, _Planned]:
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
        return _Planned(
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
            official_name=slot.official_name,
        )

    # Switch

    async def switch(self, slot_id: int, member_id: int, shown_slot_version: Optional[int]) -> Decision:
        action = Action.SWITCH.value
        async with downloader_lane():
            async with self._turn():
                gathered = await self._switch_inputs(slot_id, member_id, shown_slot_version)
            if isinstance(gathered, Decision):
                return gathered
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
            return await self._run(action, plan, gathered, slot_id=slot_id, member_id=member_id,
                                   shown=shown_slot_version, reserve=True,
                                   check=lambda: self._switch_inputs(slot_id, member_id, shown_slot_version))

    async def _switch_inputs(self, slot_id: int, member_id: int,
                             shown: Optional[int]) -> Union[Decision, _Planned]:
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
        outgoing = [s for s in official_subtitles if await self._subtitle_of(s, slot.id, current)]
        wanted_stem = video_stem(ledger_file(wanted).name)
        incoming = [s for s in await self._rows(
            CloudFile.slot_id == slot.id, CloudFile.placement == Placement.SHELF,
            CloudFile.kind == FileKind.SUBTITLE, CloudFile.op_id.is_(None))
            if subtitle_stem(ledger_file(s).name) == wanted_stem]
        if wanted.attempt_id is not None:
            incoming += [s for s in await self._rows(
                CloudFile.attempt_id == wanted.attempt_id, CloudFile.placement == Placement.INBOX,
                CloudFile.kind == FileKind.SUBTITLE, CloudFile.op_id.is_(None))
                if s.slot_id in (None, slot.id) and await self._subtitle_of(s, slot.id, wanted)]
        leaving = {s.id for s in outgoing}
        kept = [s for s in official_subtitles if s.id not in leaving]
        rows = [wanted, current, *outgoing, *incoming]
        return _Planned(
            files={"wanted": ledger_file(wanted, member), "current": ledger_file(current, active),
                   "current_label": label,
                   "outgoing_subtitles": [ledger_file(s) for s in outgoing],
                   "incoming_subtitles": [ledger_file(s) for s in incoming],
                   "kept_names": frozenset(ledger_file(s).name for s in kept)},
            positions={r.id: (r.seen_parent_id, r.seen_name) for r in rows},
            season_id=current.seen_parent_id, versions_parent=wanted.seen_parent_id,
            official_name=slot.official_name,
        )

    async def _subtitle_of(self, subtitle: CloudFile, slot_id: int, video: CloudFile) -> bool:
        """Whether a subtitle is ``video``'s own, as the attempt's first tidy
        tied it by its path in the torrent: of this slot's episode, then of
        that video, or of its edition alone. A subtitle of another episode,
        of the whole episode, of another attempt or put in the Season folder
        by the owner is no video's own."""
        if subtitle.attempt_id is None or subtitle.attempt_id != video.attempt_id or not subtitle.source_rel_path:
            return False
        tied = await self._first_tie(subtitle)
        if tied is None or tied.slot_id != slot_id:
            return False
        if tied.video_ref is not None:
            return tied.video_ref == video.id
        if tied.edition is None:
            return False
        member = (await self._members_by_file([video.id])).get(video.id)
        return tied.edition is ledger_file(video, member).edition_kind

    async def _first_tie(self, subtitle: CloudFile) -> Optional[EpisodeVerdict]:
        """The subtitle's verdict among every video of its attempt, read as
        tidy read the attempt (its torrent's title, its rule's season, the
        owner's assigned episode)."""
        attempt = await self.session.get(DownloadAttempt, subtitle.attempt_id)
        if attempt is None:
            return None
        torrent = None if attempt.torrent_id is None else await self.session.get(Torrent, attempt.torrent_id)
        bangumi = None if torrent is None or torrent.bangumi_id is None else await BangumiRepository(
            self.session).get_by_id(torrent.bangumi_id)
        videos = await self._rows(CloudFile.attempt_id == attempt.id, CloudFile.kind == FileKind.VIDEO)
        files = [AttemptFile(r.id, r.source_rel_path or (r.seen_name or ""), r.size, FileKind.VIDEO)
                 for r in videos]
        files.append(AttemptFile(subtitle.id, subtitle.source_rel_path, subtitle.size, FileKind.SUBTITLE))
        classify = attempt_classifier(
            files, (torrent.name or "") if torrent is not None else "",
            season=None if bangumi is None else bangumi.season,
            assigned_episode=InventoryNote.read(attempt.problem_detail).assigned())
        return subtitle_verdict(classify, subtitle.id, {r.id: r.slot_id for r in videos if r.slot_id is not None})

    # Reject, keep, take back

    async def reject(self, slot_id: int, member_id: int, shown_slot_version: Optional[int]) -> Decision:
        action = Action.REJECT.value
        async with downloader_lane():
            async with self._turn():
                gathered = await self._reject_inputs(slot_id, member_id, shown_slot_version)
            if isinstance(gathered, Decision):
                return gathered
            plan = gathered.files["plan"]
            return await self._run(action, plan, gathered, slot_id=slot_id, member_id=member_id,
                                   shown=shown_slot_version, reserve=False,
                                   check=lambda: self._reject_inputs(slot_id, member_id, shown_slot_version))

    async def _reject_inputs(self, slot_id: int, member_id: int,
                             shown: Optional[int]) -> Union[Decision, _Planned]:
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
            subtitles = [s for s in await self._rows(
                CloudFile.attempt_id == row.attempt_id, CloudFile.slot_id == slot.id,
                CloudFile.placement == Placement.INBOX, CloudFile.kind == FileKind.SUBTITLE,
                CloudFile.op_id.is_(None)) if not others or subtitle_stem(ledger_file(s).name) == stem]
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
        return _Planned(files={"plan": plan}, positions={r.id: (r.seen_parent_id, r.seen_name) for r in rows})

    async def keep(self, slot_id: int, member_id: int, shown_slot_version: Optional[int]) -> Decision:
        """Keep the episode as it is: nothing is written, the release keeps
        waiting in the inbox."""
        async with self._turn():
            found = await self._slot(Action.KEEP.value, slot_id, member_id, shown_slot_version)
        if isinstance(found, Decision):
            return found
        return Decision(Action.KEEP.value, Result.KEPT, slot_id, member_id)

    async def take_back(self, slot_id: int, member_id: int, shown_slot_version: Optional[int]) -> Decision:
        """A rejected release back from the trash into its inbox folder."""
        action = Action.TAKE_BACK.value
        async with downloader_lane():
            async with self._turn():
                gathered = await self._take_back_inputs(slot_id, member_id, shown_slot_version)
            if isinstance(gathered, Decision):
                return gathered
            return await self._run(action, gathered.files["plan"], gathered, slot_id=slot_id, member_id=member_id,
                                   shown=shown_slot_version, reserve=False,
                                   check=lambda: self._take_back_inputs(slot_id, member_id, shown_slot_version))

    async def _take_back_inputs(self, slot_id: int, member_id: int,
                                shown: Optional[int]) -> Union[Decision, _Planned]:
        action = Action.TAKE_BACK.value
        ids = dict(slot_id=slot_id, member_id=member_id)
        found = await self._slot(action, slot_id, member_id, shown)
        if isinstance(found, Decision):
            return found
        _, member = found
        if MemberDisposition(member.disposition) is not MemberDisposition.REJECTED or member.file_ref is None:
            return _refused(action, "not_rejected", "this version was not rejected", **ids)
        op = (await inbox_rejections(self.session, [member.file_ref])).get(member.file_ref)
        if op is None:
            return _refused(action, "cannot_take_back",
                            "only a release rejected from the inbox comes back; restore it in PikPak", **ids)
        steps = (await self.session.execute(
            select(LedgerStep).where(LedgerStep.op_id == op.id, LedgerStep.action == StepAction.TRASH,
                                     LedgerStep.state == StepState.VERIFIED))).scalars().all()
        places = {s.file_ref: (s.from_parent_id, s.from_name) for s in steps}
        rows = [r for r in await self.repo.files(places) if Placement(r.placement) is Placement.TRASH
                and r.op_id is None]
        plan = plan_untrash([ledger_file(r) for r in rows], places)
        if isinstance(plan, Refused):
            return _refused(action, plan.reason, plan.detail, **ids)
        return _Planned(files={"plan": plan}, positions={r.id: (r.seen_parent_id, r.seen_name) for r in rows})

    # Ops that stopped

    async def retry(self, op_id: int) -> Decision:
        return await self._owner_answer("retry", op_id, self.executor.retry)

    async def rollback(self, op_id: int) -> Decision:
        return await self._owner_answer("rollback", op_id, self.executor.rollback)

    async def _owner_answer(self, action: str, op_id: int, call) -> Decision:
        try:
            state = await call(op_id)
        except OwnerRefused as refused:
            return Decision(action, Result.REFUSED, op_id=op_id, code=refused.code, detail=refused.detail)
        return await self.answer(action, op_id, state)

    async def retry_subtitles(self, slot_id: int) -> Decision:
        """The official subtitles of a shelved cut go to the shelf beside it,
        then the subtitles of the episode whose move failed
        (``subtitle_failed``) and that are still in the inbox take the
        official names again."""
        action = "retry_subtitles"
        async with downloader_lane():
            async with self._turn():
                gathered = await self._subtitle_inputs(slot_id)
            if isinstance(gathered, Decision):
                return gathered
            return await self._run(action, gathered.files["plan"], gathered, slot_id=slot_id, member_id=None,
                                   shown=None, reserve=False, check=lambda: self._subtitle_inputs(slot_id))

    async def _subtitle_inputs(self, slot_id: int) -> Union[Decision, _Planned]:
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
        failed = (await self.session.execute(failed_subtitle_steps(slot_id))).all()
        rows = list({f.id: f for _, f in failed if Placement(f.placement) is Placement.INBOX
                     and f.op_id is None and f.attempt_id == video.attempt_id}.values())
        leaving = list({f.id: (f, step) for step, f in failed if Placement(f.placement) is Placement.OFFICIAL
                        and f.op_id is None and step.to_parent_id and step.to_name}.values())
        if not rows and not leaving:
            return _refused(action, "nothing_to_retry", slot_id=slot_id)
        target = SlotTarget(slot.id, slot.official_name, video.seen_parent_id, "")
        shelving = [(ledger_file(f), step.to_parent_id, step.to_name) for f, step in leaving]
        plan = plan_subtitles(target, ledger_file(video), [ledger_file(r) for r in rows], shelving)
        if isinstance(plan, Refused):
            return _refused(action, plan.reason, plan.detail, slot_id=slot_id)
        moved = [*rows, *(f for f, _ in leaving)]
        return _Planned(files={"plan": plan}, positions={r.id: (r.seen_parent_id, r.seen_name) for r in moved})

    # Purge

    async def purge(self, torrent_ids: Collection[int]) -> Decision:
        """Trash the ledger files of these torrents (their attempts' files and
        the files their members are bound to) that are not trashed or gone
        yet, by one PURGE op; an unfinished PURGE of them runs first. Done
        when nothing of them is left to trash."""
        action = "purge"
        async with downloader_lane():
            async with self._turn():
                pending = [op.id for op in await self.repo.unfinished_ops()
                           if OpKind(op.kind) is OpKind.PURGE and op.account_key == self.drive.account_key
                           and OpState(op.state) is not OpState.NEEDS_OWNER]
            for op_id in pending:
                await self.executor.run(op_id)
            async with self._turn():
                rows = await purgeable_files(self.session, self.drive.account_key, torrent_ids)
                held = sorted({r.op_id for r in rows if r.op_id is not None})
                if held:
                    return _conflict(action, "op_in_flight", f"ops {held} hold files of these torrents")
                if not rows:
                    return Decision(action, Result.DONE, detail="no ledger file to trash")
                plan = plan_purge([ledger_file(r) for r in rows])
                if isinstance(plan, Refused):
                    return _refused(action, plan.reason, plan.detail)
                positions = {r.id: (r.seen_parent_id, r.seen_name) for r in rows}
                try:
                    op_id = await self.executor.open_op_in_turn(plan, positions=positions)
                except OpRefused as refused:
                    await self.session.rollback()
                    return _conflict(action, "op_in_flight", str(refused))
            state = await self.executor.run(op_id)
        return await self.answer(action, op_id, state)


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


async def inbox_rejections(session: AsyncSession, refs: Iterable[Optional[int]]) -> dict[int, LedgerOp]:
    """The REJECT op of a release in the inbox that trashed each file, when
    it is the last op that trashed it; a file the owner later took back and
    then rejected from the shelf has none."""
    latest: dict[int, LedgerOp] = {}
    for chunk in in_chunks({r for r in refs if r is not None}):
        result = await session.execute(
            select(LedgerStep.file_ref, LedgerOp).join(LedgerOp, LedgerOp.id == LedgerStep.op_id)
            .where(LedgerStep.file_ref.in_(chunk), LedgerStep.action == StepAction.TRASH,
                   LedgerStep.state == StepState.VERIFIED)
            .order_by(LedgerStep.id))
        for ref, op in result.all():
            latest[ref] = op
    return {ref: op for ref, op in latest.items()
            if OpKind(op.kind) is OpKind.REJECT and op.attempt_id is not None}


def failed_subtitle_steps(slot_id: int) -> Select:
    """Each failed step of a committed op that left a subtitle of the slot
    out of place, with the subtitle: still in the inbox, or still official
    when its last step failed to shelve it (the old cut's own of a switch,
    the old release's of a replace)."""
    last = (select(func.max(LedgerStep.id)).where(LedgerStep.file_ref == CloudFile.id)
            .correlate(CloudFile).scalar_subquery())
    return (
        select(LedgerStep, CloudFile).join(LedgerOp, LedgerOp.id == LedgerStep.op_id)
        .join(CloudFile, CloudFile.id == LedgerStep.file_ref)
        .where(LedgerStep.target_slot_id == slot_id, LedgerStep.state == StepState.FAILED,
               LedgerStep.required.is_(False), LedgerStep.detail.like(f"{SUBTITLE_FAILED}%"),
               LedgerOp.state == OpState.COMMITTED,
               (CloudFile.placement == Placement.INBOX)
               | ((CloudFile.placement == Placement.OFFICIAL) & (LedgerStep.to_placement == Placement.SHELF)
                  & (LedgerStep.id == last)))
        .order_by(LedgerStep.id).execution_options(populate_existing=True)
    )


async def failed_subtitles(session: AsyncSession, slot_id: int) -> list[int]:
    """The subtitles ``failed_subtitle_steps`` finds."""
    result = await session.execute(failed_subtitle_steps(slot_id))
    return sorted({step.file_ref for step, _ in result.all()})
