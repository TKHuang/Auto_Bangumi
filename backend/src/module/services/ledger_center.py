"""The ledger's version center: what the WebUI reads about episodes, their
versions and what waits for the owner, and the owner's answers to an
attempt that stopped.

Reads touch only the database (``overview``, ``episode``, ``attention``).
An episode (slot) shows its official version (``active``), the versions
kept in ``.versions/`` (``shelf``), the new releases waiting in the inbox
for a decision (``awaiting``: "this episode has a new version"), those the
owner kept the official video over (``set_aside``: still in the inbox, no
longer new) and the rejected ones; a release an op already takes to the trash
is none of them. ``slot_version`` is what a decision sends back
(``shown_slot_version``). ``legacy_without_file_id`` marks an official
video the ledger holds no confirmed file ID of: it is never replaced
until the owner binds its file; ``legacy_binding`` then says what is on
record and what the last audit of its Season folder showed
(``services/legacy_binding.py``). What a given-up download left in the inbox
is listed apart (``leftovers``, ``services/inbox_leftovers.py``).

``attention`` gathers everything that waits for the owner: ops stopped
``needs_owner``, attempts with a problem (``ambiguous_episode``,
``manifest_missing``, ``no_media``, ``no_extension``, the listing ones, a
failed attempt, a download whose task PikPak no longer lists, ``task_gone``),
a download nobody wants any more that does not end by itself
(``unwanted``, ``unwanted_needs_owner``), episodes with a new release whose
official video is still unbound (``legacy_bindings``), subtitles a committed
op could not move, and leftover version swaps of before the ledger. Each item
names the actions it takes,
and a stopped op the facts of its stop (``stop``, each step's
``open_write``; ``domain/stop_record.py``), so no reader takes its sentences
apart.

``AttemptActions`` answers an attempt: confirm its files (no manifest,
``InboxService.confirm_seen_files``, #5), check again, assign the episode
of an ``ambiguous_episode`` attempt (``InventoryNote.assigned_episode``,
then the tidy runs), or abandon it, still downloading too (its files stay
where they are; those an ``unwanted`` one recorded go to the trash).
"""

from __future__ import annotations

import logging
import posixpath
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import serialized
from module.domain.episode_versions import group_label
from module.domain.ledger_states import (
    LIVE_ATTEMPT_STATES,
    AttemptProblem,
    AttemptState,
    CloudOrigin,
    FileKind,
    MemberDisposition,
    OpKind,
    OpState,
    Placement,
    StepAction,
    StepState,
)
from module.domain.legacy_binding import PurgeScope
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot, SlotMember, VersionSwap
from module.domain.models.ledger import CloudFile, DownloadAttempt, LedgerOp, LedgerStep
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.domain.op_kinds import purpose_of
from module.domain.relocate import Relocation
from module.domain.stop_record import read_op, read_step
from module.repositories.batching import in_chunks
from module.repositories.ledger import LedgerRepository
from module.services import pack_view
from module.services.attempt_note import (
    InventoryNote,
    confirm_offer,
    listing_offer,
    name_in_folder,
    owner_manifest,
    unwanted_needs_owner,
)
from module.services.download_removal import finish_ops
from module.services.downloader.cloud_drive import DriveError
from module.services.inbox import InboxService
from module.services.inbox_leftovers import leftovers, outcome
from module.services.ledger_executor import new_video_placed, owner_refusals
from module.services.ledger_ops import (
    Decision,
    LedgerOps,
    Result,
    gone_folders,
    pending_subtitles,
)
from module.services.legacy_binding import binding_views, old_subtitle_views
from module.services.legacy_swaps import open_leftover, swap_json
from module.services.relocate import progress
from module.services.version_center import episode_label, member_labels

logger = logging.getLogger(__name__)

ATTENTION_STATES = (AttemptState.DOWNLOADING, AttemptState.INVENTORYING, AttemptState.COMPLETE, AttemptState.FAILED)
"""Attempts in these states with a problem wait for the owner. A
``downloading`` one has a problem only while its task is missing from the
task list and its folder is not provably empty (``task_gone``)."""
ABANDONABLE = frozenset({AttemptState.DOWNLOADING, AttemptState.INVENTORYING, AttemptState.COMPLETE,
                         AttemptState.FAILED})
"""What the owner may abandon: any attempt past its submit that is not
abandoned yet; one nobody wants, before that too."""


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


async def _rows(session: AsyncSession, model, column, ids: Iterable[int]) -> dict[int, Any]:
    found: dict[int, Any] = {}
    for chunk in in_chunks(set(i for i in ids if i is not None)):
        result = await session.execute(select(model).where(column.in_(chunk)))
        for row in result.scalars():
            found[row.id] = row
    return found


def file_json(row: Optional[CloudFile]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    return {
        "file_ref": row.id, "file_id": row.file_id, "account_key": row.account_key,
        "name": row.seen_name or posixpath.basename(row.source_rel_path or ""),
        "source_rel_path": row.source_rel_path, "size": row.size, "mime_type": row.mime_type,
        "kind": FileKind(row.kind).value, "placement": Placement(row.placement).value, "seen": row.seen.value
        if hasattr(row.seen, "value") else row.seen, "seen_parent_id": row.seen_parent_id,
        "attempt_id": row.attempt_id, "op_id": row.op_id,
    }


def _step_file_json(step: LedgerStep, row: Optional[CloudFile]) -> Optional[dict[str, Any]]:
    """The step's file. One a deletion has not trashed yet is still where the
    ledger had it when the op opened (``PurgeScope``): its row reads ``gone``
    once its episode went with the card."""
    shown, scope = file_json(row), PurgeScope.read(step.scope)
    if shown is not None and scope is not None and Placement(row.placement) is Placement.GONE:
        shown["placement"] = scope.placement.value
    return shown


class _View:
    """One read of the version center: rows fetched in batches. ``in_pack``:
    the waiting members a waiting pack's card decides."""

    def __init__(self, session: AsyncSession, in_pack: Collection[int] = ()):
        self.session = session
        self.in_pack = in_pack

    async def slots_json(self, slots: list[EpisodeSlot]) -> list[dict[str, Any]]:
        members_by_slot: dict[int, list[SlotMember]] = defaultdict(list)
        for chunk in in_chunks([s.id for s in slots]):
            result = await self.session.execute(
                select(SlotMember).where(SlotMember.slot_id.in_(chunk)).order_by(SlotMember.first_seen_at,
                                                                                   SlotMember.id))
            for m in result.scalars():
                members_by_slot[m.slot_id].append(m)
        members = [m for ms in members_by_slot.values() for m in ms]
        files = await _rows(self.session, CloudFile, CloudFile.id, (m.file_ref for m in members))
        torrents = await _rows(self.session, Torrent, Torrent.id, (m.torrent_id for m in members))
        takeable, gone = await self._takeable([m.file_ref for m in members
                                               if MemberDisposition(m.disposition) is MemberDisposition.REJECTED])
        by_id = {m.id: m for m in members}
        unbound = await binding_views(self.session, [
            (s.id, active, files.get(active.file_ref) if active.file_ref else None)
            for s in slots if (active := by_id.get(s.active_member_id)) is not None])
        old_subtitles = await old_subtitle_views(self.session, [
            (s.id, m, m.id == s.active_member_id) for s in slots for m in members_by_slot[s.id]
            if m.file_ref is not None and (row := files.get(m.file_ref)) is not None
            and CloudOrigin(row.origin) is CloudOrigin.OWNER_CONFIRMED])
        return [dict(self.slot_json(s, members_by_slot[s.id], files, torrents, takeable, gone),
                     legacy_binding=unbound.get(s.id), legacy_subtitles=old_subtitles.get(s.id)) for s in slots]

    async def _takeable(self, refs: Iterable[Optional[int]]) -> tuple[set[int], set[int]]:
        """The rejected files ``take_back`` brings back: those last trashed by
        a REJECT of a release in the inbox (never one rejected from the shelf).
        Second, those of them whose inbox folder is gone: it refuses them."""
        rejections = await LedgerRepository(self.session).inbox_rejections(refs)
        gone = await gone_folders(self.session, [op.attempt_id for op in rejections.values()])
        lost = {ref for ref, op in rejections.items() if op.attempt_id in gone}
        return set(rejections) - lost, lost

    def slot_json(self, slot: EpisodeSlot, members: list[SlotMember], files: dict[int, CloudFile],
                  torrents: dict[int, Torrent], takeable: Collection[int] = frozenset(),
                  gone: Collection[int] = frozenset()) -> dict[str, Any]:
        labels = member_labels(members)
        active = next((m for m in members if m.id == slot.active_member_id), None)
        active_file = files.get(active.file_ref) if active is not None and active.file_ref else None
        playing = (active_file if active_file is not None and Placement(active_file.placement) is Placement.OFFICIAL
                   and active_file.attempt_id is not None else None)

        def extra_cut(m: SlotMember) -> bool:
            """A waiting video of the very download whose other cut already
            plays as the official video: only another cut of it."""
            row = files.get(m.file_ref) if m.file_ref else None
            return (playing is not None and m.id != slot.active_member_id and row is not None
                    and Placement(row.placement) is Placement.INBOX and row.attempt_id == playing.attempt_id)

        def member(m: SlotMember) -> dict[str, Any]:
            torrent = torrents.get(m.torrent_id)
            return {
                "member_id": m.id, "torrent_id": m.torrent_id, "torrent_name": torrent.name if torrent else "",
                "bangumi_id": torrent.bangumi_id if torrent else None,
                "group_name": group_label(m.group_key), "label": labels.get(m.id, ""),
                "release_version": m.release_version, "version_marked": m.version_marked,
                "edition_kind": m.edition_kind.value if m.edition_kind else None, "edition_label": m.edition_label,
                "disposition": MemberDisposition(m.disposition).value, "file_state": m.file_state.value
                if hasattr(m.file_state, "value") else m.file_state,
                "is_active": m.id == slot.active_member_id, "first_seen_at": _iso(m.first_seen_at),
                "file_size": m.file_size, "file": file_json(files.get(m.file_ref)) if m.file_ref else None,
                "kept_current_at": _iso(m.kept_current_at),
                "extra_cut": extra_cut(m), "in_pack": m.id in self.in_pack,
            }

        def where(m: SlotMember) -> Optional[Placement]:
            row = files.get(m.file_ref) if m.file_ref else None
            return Placement(row.placement) if row is not None else None

        others = [m for m in members if m.id != slot.active_member_id]
        waiting = [m for m in others if MemberDisposition(m.disposition) is MemberDisposition.AWAITING_OWNER
                   and where(m) is Placement.INBOX and not pack_view.leaving(slot, files[m.file_ref])]
        awaiting = [member(m) for m in waiting if m.kept_current_at is None]
        legacy = active is not None and (active_file is None or Placement(active_file.placement)
                                         is not Placement.OFFICIAL or active_file.account_key == "legacy")
        return {
            "slot_id": slot.id, "series_id": slot.series_id, "season": slot.season,
            "episode_key": slot.episode_key, "label": episode_label(slot.episode_key),
            "official_name": slot.official_name, "slot_version": slot.version, "op_id": slot.op_id,
            "busy": slot.op_id is not None,
            "active": member(active) if active is not None else None,
            "legacy_without_file_id": legacy,
            "shelf": [member(m) for m in others if where(m) is Placement.SHELF],
            "awaiting": awaiting,
            "set_aside": [member(m) for m in waiting if m.kept_current_at is not None],
            "rejected": [{**member(m), "can_take_back": self._in_trash(m, files, takeable),
                          "folder_gone": self._in_trash(m, files, gone)} for m in others
                         if MemberDisposition(m.disposition) is MemberDisposition.REJECTED],
            "has_new_version": any(not m["in_pack"] for m in awaiting),
        }


    @staticmethod
    def _in_trash(m: SlotMember, files: dict[int, CloudFile], refs: Collection[int]) -> bool:
        """Whether the member's file is one of ``refs``, still in the trash and
        held by no op."""
        row = files.get(m.file_ref) if m.file_ref else None
        return (row is not None and m.file_ref in refs and Placement(row.placement) is Placement.TRASH
                and row.op_id is None)


async def overview(session: AsyncSession, *, inbox_path: Optional[str], bangumi_id: Optional[int] = None,
                   waiting_only: bool = False, account_key: Optional[str] = None) -> dict[str, Any]:
    """Every rule's episodes, grouped by series and season (rules sharing a
    folder share its episodes), every pack (``collections``) and what given-up
    downloads of the account left in the inbox (``leftovers``; of every
    account without ``account_key``). ``waiting_only``: only episodes and packs
    with a new release waiting for the owner; that and ``bangumi_id`` leave the
    leftovers out. A waiting pack counts once in ``waiting_count``, its
    episodes not at all."""
    query = select(Bangumi).where(Bangumi.deleted.is_(False)).order_by(Bangumi.id)
    if bangumi_id is not None:
        query = select(Bangumi).where(Bangumi.id == bangumi_id)
    rules = list((await session.execute(query)).scalars())
    series_rows = await _rows(session, Series, Series.id, (r.series_id for r in rules))
    groups: dict[tuple[int, int], list[Bangumi]] = defaultdict(list)
    for rule in rules:
        series = series_rows.get(rule.series_id)
        if series is not None:
            groups[(series.id, series.season if series.season is not None else 1)].append(rule)
    found = [p for p in await pack_view.packs(session) if bangumi_id is None or p.bangumi.id == bangumi_id]
    waiting_packs = [p for p in found if p.status == "waiting"]
    view = _View(session, {m for p in waiting_packs for m in p.waiting_members()})
    shows = []
    for (series_id, season), owners in groups.items():
        slots = list((await session.execute(
            select(EpisodeSlot).where(EpisodeSlot.series_id == series_id, EpisodeSlot.season == season)
            .order_by(EpisodeSlot.episode_key))).scalars())
        episodes = await view.slots_json(slots)
        if waiting_only:
            episodes = [e for e in episodes if e["has_new_version"]]
            if not episodes:
                continue
        shows.append({
            "series_id": series_id, "season": season, "title": series_rows[series_id].canonical_title or "",
            "bangumi_ids": [r.id for r in owners], "waiting_count": sum(e["has_new_version"] for e in episodes),
            "episodes": episodes,
        })
    return {"inbox_path": inbox_path, "shows": shows,
            "collections": [p.json() for p in (waiting_packs if waiting_only else found)],
            "leftovers": [] if waiting_only or bangumi_id is not None else await leftovers(
                session, account_key=account_key, inbox_path=inbox_path,
                held={f.file_id for p in found for f in p.inbox if f.held and f.file_id is not None}),
            "waiting_count": sum(s["waiting_count"] for s in shows) + len(waiting_packs)}


async def episode(session: AsyncSession, slot_id: int) -> Optional[dict[str, Any]]:
    """One episode with its versions and the ledger ops that changed it."""
    slot = await session.get(EpisodeSlot, slot_id, populate_existing=True)
    if slot is None:
        return None
    (detail,) = await _View(session).slots_json([slot])
    op_ids = set((await session.execute(
        select(LedgerStep.op_id).where(LedgerStep.target_slot_id == slot_id).distinct())).scalars())
    ops = await _rows(session, LedgerOp, LedgerOp.id, op_ids)
    detail["ops"] = [op_json(op) for op in sorted(ops.values(), key=lambda o: o.id, reverse=True)[:20]]
    return detail


def op_json(op: LedgerOp) -> dict[str, Any]:
    return {
        "op_id": op.id, "purpose": purpose_of(op).value, "trigger": op.trigger.value
        if hasattr(op.trigger, "value") else op.trigger, "state": OpState(op.state).value,
        "attempt_id": op.attempt_id, "shown_slot_version": op.shown_slot_version,
        "error_code": op.error_code, "error_detail": op.error_detail, "legacy_swap_id": op.legacy_swap_id,
        "created_at": _iso(op.created_at), "finished_at": _iso(op.finished_at),
    }


async def _waiting_op(session: AsyncSession, op: LedgerOp) -> dict[str, Any]:
    steps = list((await session.execute(
        select(LedgerStep).where(LedgerStep.op_id == op.id).order_by(LedgerStep.seq))).scalars())
    files = await _rows(session, CloudFile, CloudFile.id, (s.file_ref for s in steps))
    kinds = {f.id: FileKind(f.kind) for f in files.values()}
    rel = Relocation.read(op.relocation) if OpKind(op.kind) is OpKind.RELOCATE else None
    stop = read_op(op.error_code, op.error_detail)
    writes = {s.id: read_step(StepState(s.state), s.detail).open_write for s in steps}
    item = op_json(op)
    item.update(
        slots=sorted({s.target_slot_id for s in steps if s.target_slot_id is not None}),
        rolling_back=any(s.compensates is not None for s in steps), placed=new_video_placed(steps, kinds),
        name_taken=stop.holder_name,
        stop={"step": stop.step, "dead_read": stop.dead_read.value if stop.dead_read else None,
              "read_in_place": stop.read_in_place,
              "unprovable": stop.unprovable.value if stop.unprovable else None},
        in_recovery=[f.id for f in files.values() if Placement(f.placement) is Placement.RECOVERY],
        prepared_folder_id=op.prepared_folder_id, recovery_folder_id=op.recovery_folder_id,
        steps=[{"seq": s.seq, "action": s.action.value if hasattr(s.action, "value") else s.action,
                "state": StepState(s.state).value, "required": bool(s.required), "detail": s.detail,
                "open_write": writes[s.id]._asdict() if writes[s.id] else None,
                "from_parent_id": s.from_parent_id, "to_placement": Placement(s.to_placement).value,
                "compensates": s.compensates, "file": _step_file_json(s, files.get(s.file_ref))} for s in steps],
        actions=[answer for answer, refused in owner_refusals(op, steps, kinds).items() if refused is None],
    )
    if rel is not None:
        item["relocate"] = progress(op, rel, steps)
    return item


_ATTEMPT_ACTIONS: dict[AttemptProblem, list[str]] = {
    AttemptProblem.AMBIGUOUS_EPISODE: ["assign_episode", "abandon"],
}
_ANY_PROBLEM = ["recheck", "abandon"]
"""Every other problem: check again, or give the attempt up (its files stay
where they are). No attempt that waits for the owner is offered nothing."""


async def _unmatched(session: AsyncSession, attempt: DownloadAttempt, note: InventoryNote) -> dict[str, Any]:
    """Of an ``unmatched_files`` attempt: the files its manifest promises
    (``expected_files``, with sizes and kinds) and the files PikPak showed
    that no entry names (``seen_files``, with the size the walk gave), so
    the owner can compare them; and whether the automatic checks stopped
    (``checks_stopped``: only "check again" looks again)."""
    confirmed, manifest = owner_manifest(note, attempt.info_hash)
    if not confirmed:
        known = await LedgerRepository(session).manifest(attempt.info_hash)
        manifest = None if known is None else known[1]
    return {
        "expected_files": [] if manifest is None else [
            {"path": f.rel_path, "size": f.size, "kind": f.kind.value} for f in manifest.files],
        "seen_files": [{"path": path, "size": size} for path, size in note.foreign_files()],
        "checks_stopped": AttemptState(attempt.state) is AttemptState.INVENTORYING and attempt.next_check_at is None,
    }


async def _attempt_json(session: AsyncSession, attempt: DownloadAttempt,
                        torrents: dict[int, Torrent]) -> dict[str, Any]:
    note = InventoryNote.read(attempt.problem_detail)
    problem = AttemptProblem(attempt.problem) if attempt.problem else None
    state = AttemptState(attempt.state)
    actions = list(_ATTEMPT_ACTIONS.get(problem, _ANY_PROBLEM))
    offer = confirm_offer(attempt)
    if offer is not None:
        actions.insert(0, "confirm_files")
    if state in (AttemptState.FAILED, AttemptState.DOWNLOADING, AttemptState.SUBMITTING):
        actions = ["abandon"]
    files = await LedgerRepository(session).files_of_attempt(attempt.id)
    torrent = torrents.get(attempt.torrent_id)
    name = torrent.name if torrent else ""
    if attempt.unwanted:
        known = await LedgerRepository(session).manifest(attempt.info_hash)
        name = known[1].root_name if known is not None else name_in_folder(attempt)
    unmatched = await _unmatched(session, attempt, note) if problem is AttemptProblem.UNMATCHED_FILES else {
        "expected_files": [], "seen_files": [], "checks_stopped": False}
    return {
        "attempt_id": attempt.id, "torrent_id": attempt.torrent_id, "torrent_name": name,
        "bangumi_id": torrent.bangumi_id if torrent else None, "state": state.value,
        "unwanted": bool(attempt.unwanted),
        "problem": problem.value if problem else None, "message": note.message,
        "duplicate_unverified": note.duplicate_unverified(),
        "missing": note.missing, "foreign": note.foreign, "downloading": note.downloading, "lost": note.lost,
        "confirmable": note.confirmable, "assigned_episode": note.assigned_episode,
        "candidates": None if offer is None else {
            "fingerprint": offer.fingerprint, "count": len(offer.files),
            "total_size": sum(size for _, size in offer.files),
            "files": [{"path": path, "size": size} for path, size in offer.files],
        },
        "next_check_at": _iso(attempt.next_check_at), "created_at": _iso(attempt.created_at),
        "files": [file_json(f) for f in files], "actions": actions,
        **unmatched,
    }


async def _blocked_by(session: AsyncSession, account_key: str, detail: Optional[str]) -> Optional[dict[str, Any]]:
    """The file a subtitle's failed step read under its name (``name_taken``),
    and whether the ledger knows it: one it does not (an old subtitle from
    before the ledger) is never moved, and stays beside the new video."""
    holder = read_step(StepState.FAILED, detail).holder
    if holder is None:
        return None
    known = await LedgerRepository(session).file_by_cloud_id(account_key, holder.file_id)
    return {"name": holder.name, "file_id": holder.file_id, "in_ledger": known is not None}


async def _legacy_bindings(session: AsyncSession, in_pack: Collection[int]) -> list[dict[str, Any]]:
    """The old episodes a new release waits for (not one the owner set
    aside) while their official video is unbound: only those ask for the
    owner, never the rest of the library from before the ledger. A waiting
    pack's releases (``in_pack``) are bound where the pack is replaced."""
    waiting = set((await session.execute(
        select(SlotMember.slot_id).join(CloudFile, CloudFile.id == SlotMember.file_ref)
        .where(SlotMember.disposition == MemberDisposition.AWAITING_OWNER, SlotMember.kept_current_at.is_(None),
               SlotMember.id.not_in(in_pack), CloudFile.placement == Placement.INBOX,
               CloudFile.op_id.is_(None)))).scalars())
    if not waiting:
        return []
    slots = await _rows(session, EpisodeSlot, EpisodeSlot.id, waiting)
    ruled = set()
    for chunk in in_chunks({s.series_id for s in slots.values()}):
        ruled.update((await session.execute(
            select(Bangumi.series_id).where(Bangumi.series_id.in_(chunk), Bangumi.deleted.is_(False)))).scalars())
    shown = [s for _, s in sorted(slots.items()) if s.op_id is None and s.series_id in ruled]
    series = await _rows(session, Series, Series.id, (s.series_id for s in shown))
    return [{"slot_id": e["slot_id"], "series_id": e["series_id"], "season": e["season"],
             "title": series[e["series_id"]].canonical_title or "", "episode": e}
            for e in await _View(session).slots_json(shown) if e["legacy_binding"] is not None]


async def attention(session: AsyncSession, *, account_key: Optional[str] = None) -> dict[str, Any]:
    """What waits for the owner, by kind, each item with its actions."""
    op_query = select(LedgerOp).where(LedgerOp.state == OpState.NEEDS_OWNER).order_by(LedgerOp.id)
    if account_key is not None:
        op_query = op_query.where(LedgerOp.account_key == account_key)
    ops = [await _waiting_op(session, op) for op in (await session.execute(op_query)).scalars()]
    attempt_query = select(DownloadAttempt).where(or_(
        DownloadAttempt.unwanted.is_(True),
        DownloadAttempt.state.in_(ATTENTION_STATES) & DownloadAttempt.problem.is_not(None),
    )).order_by(DownloadAttempt.id)
    if account_key is not None:
        attempt_query = attempt_query.where(DownloadAttempt.account_key == account_key)
    packs = await pack_view.packs(session)
    on_pack_card = {a.id for p in packs if p.status in ("incomplete", "mismatched", "downloading")
                    for a in p.attempts}
    now = datetime.now(timezone.utc)
    attempts = [a for a in (await session.execute(attempt_query)).scalars()
                if a.id not in on_pack_card and (not a.unwanted or unwanted_needs_owner(a, now))]
    torrents = await _rows(session, Torrent, Torrent.id, (a.torrent_id for a in attempts))
    attempt_items = [await _attempt_json(session, a, torrents) for a in attempts]
    subtitle_slots = sorted(set((await session.execute(
        select(LedgerStep.target_slot_id).join(LedgerOp, LedgerOp.id == LedgerStep.op_id)
        .where(LedgerStep.state == StepState.FAILED, LedgerStep.required.is_(False),
               LedgerStep.target_slot_id.is_not(None), LedgerOp.state == OpState.COMMITTED))).scalars()))
    subtitles = []
    for slot_id in subtitle_slots:
        refs = await pending_subtitles(session, slot_id)
        if not refs:
            continue
        slot = await session.get(EpisodeSlot, slot_id)
        rows = await LedgerRepository(session).files(refs)
        details = dict((await session.execute(
            select(LedgerStep.file_ref, LedgerStep.detail)
            .where(LedgerStep.file_ref.in_(refs), LedgerStep.state == StepState.FAILED)
            .order_by(LedgerStep.id))).all())  # the last failure is why
        subtitles.append({
            "slot_id": slot_id, "episode_key": slot.episode_key if slot else None,
            "official_name": slot.official_name if slot else None,
            "files": [dict(file_json(r), code=read_step(StepState.FAILED, details.get(r.id)).code,
                           detail=details.get(r.id),
                           blocked_by=await _blocked_by(session, r.account_key, details.get(r.id))) for r in rows],
            "actions": ["retry_subtitles"],
        })
    swaps = list((await session.execute(select(VersionSwap).order_by(VersionSwap.id))).scalars())
    slots = await _rows(session, EpisodeSlot, EpisodeSlot.id, (w.slot_id for w in swaps))
    open_swaps = [swap_json(w, slots.get(w.slot_id), swaps) for w in swaps
                  if open_leftover(w, swaps, slots.get(w.slot_id))]
    bindings = await _legacy_bindings(session, {m for p in packs for m in p.waiting_members()})
    stopped_packs = sum(p.status in ("incomplete", "mismatched") for p in packs)
    return {
        "ops": ops, "attempts": attempt_items, "subtitles": subtitles, "legacy_swaps": open_swaps,
        "legacy_bindings": bindings,
        "count": len(ops) + len(attempt_items) + len(subtitles) + len(open_swaps) + len(bindings) + stopped_packs,
    }


class AttemptActions:
    """The owner's answers to an attempt that waits; ``inbox`` and ``tidy``
    of the drive's account."""

    def __init__(self, session: AsyncSession, inbox: InboxService, tidy):
        self.session = session
        self.inbox = inbox
        self.tidy = tidy
        self.repo = LedgerRepository(session)

    @asynccontextmanager
    async def _turn(self) -> AsyncIterator[None]:
        async with serialized(self.session):
            try:
                yield
            except BaseException:
                await self.session.rollback()
                raise
            await self.session.commit()

    async def _attempt(self, attempt_id: int) -> Optional[DownloadAttempt]:
        attempt = await self.session.get(DownloadAttempt, attempt_id, populate_existing=True)
        if attempt is None or attempt.account_key != self.inbox.drive.account_key:
            return None
        return attempt

    async def confirm_files(self, attempt_id: int, fingerprint: str) -> Decision:
        """No manifest: "these N files are all of it" (#5), for the files
        the page showed (``candidates.fingerprint``). Files that changed
        since answer ``listing_changed`` (409) and nothing is confirmed;
        the inventory reads them again so the page shows them as they are.
        A confirm that went through answers what the tidy then did, never
        ``done`` before the release is placed."""
        action = "confirm_files"
        async with self._turn():
            attempt = await self._attempt(attempt_id)
        if attempt is None:
            return Decision(action, Result.REFUSED, code="not_found")
        offer = listing_offer(attempt)
        if offer is None:
            return Decision(action, Result.REFUSED, code="not_confirmable",
                            detail="no listing read twice the same waits for a confirm")
        if fingerprint != offer.fingerprint:
            return Decision(action, Result.CONFLICT, code="listing_changed",
                            detail="the files are not the ones the page showed; read them again")
        if not await self.inbox.confirm_seen_files(attempt_id, fingerprint):
            after = await self.inbox.reinventory(attempt_id)
            async with self._turn():
                attempt = await self._attempt(attempt_id)
            now = InventoryNote.read(attempt.problem_detail if attempt else None)
            where = after.value if after else ""
            if now.fingerprint != fingerprint:
                return Decision(action, Result.CONFLICT, code="listing_changed",
                                detail=f"the files changed since the page read them; now {where}")
            return Decision(action, Result.REFUSED, code="not_confirmable",
                            detail=f"the files cannot be confirmed as they are; now {where}")
        async with self._turn():
            attempt = await self._attempt(attempt_id)
            state = AttemptState(attempt.state) if attempt is not None else None
        return await self._settled(action, attempt_id, state)

    async def _settled(self, action: str, attempt_id: int, state: Optional[AttemptState]) -> Decision:
        """Where an attempt stands after the owner's confirm or check again:
        once complete, what its tidy did, or how far the files of an unwanted
        one got to the trash; still inventorying, 202 ``waiting`` with the
        problem it waits on; failed, 202 ``needs_owner``."""
        async with self._turn():
            attempt = await self._attempt(attempt_id)
            problem = attempt.problem.value if attempt is not None and attempt.problem else ""
        if state is AttemptState.COMPLETE:
            if attempt is not None and attempt.unwanted:
                return await self._put_away(action, attempt)
            return await self._tidied(action, await self.tidy.tidy(attempt_id))
        if state is AttemptState.FAILED:
            return Decision(action, Result.NEEDS_OWNER, code="attempt_failed", detail=problem)
        return Decision(action, Result.WAITING, code="still_inventorying",
                        detail=problem or (state.value if state else ""))

    async def _put_away(self, action: str, attempt: DownloadAttempt) -> Decision:
        """An unwanted attempt ended, and the turn that ended it opened the
        PURGE of what it recorded: run it now, as a removal does."""
        async with self._turn():
            rows = [(f.file_id, f.op_id) for f in await self.repo.files_of_attempt(attempt.id)]
        await finish_ops(self.session, self.tidy.executor, sorted({op_id for _, op_id in rows if op_id is not None}))
        async with self._turn():
            told = await outcome(self.session, attempt.account_key, [file_id for file_id, _ in rows])
        return told.answer(action)

    async def _tidied(self, action: str, result) -> Decision:
        """What one tidy of a complete attempt did: 200 ``done`` only once
        its op committed (``LedgerOps.answer``)."""
        if result is not None and result.problem is not None:
            return Decision(action, Result.NEEDS_OWNER, code=result.problem.value, op_id=result.op_id)
        if result is not None and result.op_id is not None:
            return await self.tidy.ops.answer(action, result.op_id, result.op_state)
        if result is not None and result.waiting_slots:
            slot_id = result.waiting_slots[0]
            upgraded = result.upgraded.get(slot_id)
            if upgraded is not None and upgraded.op_id is not None:
                state = OpState(upgraded.op_state) if upgraded.op_state else None
                return await self.tidy.ops.answer(action, upgraded.op_id, state, slot_id=slot_id)
            return Decision(action, Result.NEEDS_OWNER, slot_id=slot_id, code="awaiting_decision",
                            detail="the episode has an official video; the new one waits in the version center")
        return Decision(action, Result.WAITING, code="waiting_for_files",
                        detail="no file of the attempt could be placed now; the tidy tries again")

    async def recheck(self, attempt_id: int) -> Decision:
        """Check again now: the inventory of one still inventorying, the
        tidy of a complete one whose problem the tidy wrote."""
        action = "recheck"
        async with self._turn():
            attempt = await self._attempt(attempt_id)
            if attempt is None:
                return Decision(action, Result.REFUSED, code="not_found")
            state = AttemptState(attempt.state)
            problem = AttemptProblem(attempt.problem) if attempt.problem else None
            if state is AttemptState.COMPLETE and problem is not None:
                await self.repo.set_attempt_problem(attempt_id, None, attempt.problem_detail, None)
        if state is AttemptState.INVENTORYING:
            after = await self.inbox.reinventory(attempt_id)
            return await self._settled(action, attempt_id, after)
        if state is AttemptState.COMPLETE:
            return await self._tidied(action, await self.tidy.tidy(attempt_id))
        return Decision(action, Result.REFUSED, code="nothing_to_check", detail=state.value)

    async def assign_episode(self, attempt_id: int, episode: float) -> Decision:
        """The owner says every video of an ``ambiguous_episode`` attempt is
        ``episode``; the tidy places it so."""
        action = "assign_episode"
        if episode <= 0:
            return Decision(action, Result.REFUSED, code="invalid_episode")
        async with self._turn():
            attempt = await self._attempt(attempt_id)
            if attempt is None:
                return Decision(action, Result.REFUSED, code="not_found")
            if AttemptState(attempt.state) is not AttemptState.COMPLETE or (
                    attempt.problem and AttemptProblem(attempt.problem) is not AttemptProblem.AMBIGUOUS_EPISODE):
                return Decision(action, Result.REFUSED, code="not_ambiguous")
            note = InventoryNote.read(attempt.problem_detail)
            note.assign(episode)
            await self.repo.set_attempt_problem(attempt_id, None, note.text(), None)
        return await self._tidied(action, await self.tidy.tidy(attempt_id))

    async def abandon(self, attempt_id: int) -> Decision:
        """The owner gives up on an attempt: it is ``abandoned``; its files
        stay where they are, the ledger places none of them. A
        ``downloading`` one too (its task gone from PikPak, or stuck): a task
        it never proved its own leaves it for the note
        (``InventoryNote.drop_unproven``), as a failure does, and is
        never forgotten. Its torrent can be downloaded again.

        Giving up an ``unwanted`` one trashes what it recorded, so while it is
        live its task must have stopped (``InboxService.task_writes``):
        refused ``still_downloading`` while the task list shows it running,
        ``waiting`` (``task_unlisted``) while nothing proves it stopped."""
        async with self._turn():
            attempt = await self._attempt(attempt_id)
            unwanted = attempt is not None and attempt.unwanted
            live = unwanted and AttemptState(attempt.state) in LIVE_ATTEMPT_STATES
        if live and (writes := await self.inbox.task_writes(attempt_id)) is not False:
            if writes:
                return Decision("abandon", Result.REFUSED, code="still_downloading")
            return Decision("abandon", Result.WAITING, code="task_unlisted",
                            detail=f"the task list leaves out task {attempt.pikpak_task_id}, which may still run")
        async with self._turn():
            decision = await self.abandon_in_turn(attempt_id)
        if unwanted and decision.result is Result.DONE:
            return await self._put_away(decision.action, attempt)
        return decision

    async def abandon_in_turn(self, attempt_id: int) -> Decision:
        """``abandon`` inside a turn the caller holds."""
        action = "abandon"
        attempt = await self._attempt(attempt_id)
        if attempt is None:
            return Decision(action, Result.REFUSED, code="not_found")
        state = AttemptState(attempt.state)
        if state not in ABANDONABLE and not (attempt.unwanted and state in LIVE_ATTEMPT_STATES):
            return Decision(action, Result.REFUSED, code="cannot_abandon", detail=state.value)
        held = [f.id for f in await self.repo.files_of_attempt(attempt_id) if f.op_id is not None]
        if held:
            return Decision(action, Result.CONFLICT, code="op_in_flight")
        values = {}
        if state is AttemptState.DOWNLOADING:
            note = InventoryNote.read(attempt.problem_detail)
            if note.drop_unproven(attempt.pikpak_task_id, attempt.root_file_id):
                values = dict(pikpak_task_id=None, root_file_id=None, problem_detail=note.text())
        if not await self.repo.advance_attempt(attempt_id, state, AttemptState.ABANDONED, **values):
            return Decision(action, Result.CONFLICT, code="changed")
        if state is AttemptState.DOWNLOADING:
            logger.info("[ledger] attempt %s abandoned by the owner while downloading", attempt_id)
        return Decision(action, Result.DONE)


@dataclass(frozen=True)
class AnswerItem:
    """One answer to an item of ``attention``: an op (``retry``,
    ``rollback``, ``discard``), an attempt (``recheck``, ``abandon``) or an
    episode's subtitles (``retry_subtitles``)."""

    kind: str
    id: int
    action: str


OP_ANSWERS = frozenset({"retry", "rollback", "discard"})
ATTEMPT_ANSWERS = frozenset({"recheck", "abandon"})


async def answer_many(ops: LedgerOps, attempts: AttemptActions, items: Iterable[AnswerItem]) -> list[Decision]:
    """Each answer on its own, in the order sent, as its own button would
    run it; a drive error answers that item ``waiting`` (``drive_waiting``,
    as its own button does) and the rest go on."""
    answers = []
    for item in items:
        try:
            answers.append(await _answer(ops, attempts, item))
        except DriveError as e:
            answers.append(drive_waiting(item.action, e))
    return answers


def drive_waiting(action: str, error: DriveError) -> Decision:
    """What an owner's action answers when the drive failed under it, alone
    or in a batch: ``waiting`` with ``drive_error``; the owner tries again."""
    return Decision(action, Result.WAITING, code="drive_error", detail=str(error))


async def _answer(ops: LedgerOps, attempts: AttemptActions, item: AnswerItem) -> Decision:
    if item.kind == "op" and item.action in OP_ANSWERS:
        if item.action == "discard":
            return await ops.discard(item.id)
        return await (ops.retry(item.id) if item.action == "retry" else ops.rollback(item.id))
    if item.kind == "attempt" and item.action in ATTEMPT_ANSWERS:
        return await (attempts.recheck(item.id) if item.action == "recheck" else attempts.abandon(item.id))
    if item.kind == "subtitles" and item.action == "retry_subtitles":
        return await ops.retry_subtitles(item.id)
    return Decision(item.action, Result.REFUSED, code="unsupported_action", detail=f"{item.kind} {item.action}")
