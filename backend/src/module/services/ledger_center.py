"""The ledger's version center: what the WebUI reads about episodes, their
versions and what waits for the owner, and the owner's answers to an
attempt that stopped.

Reads touch only the database (``overview``, ``episode``, ``attention``).
An episode (slot) shows its official version (``active``), the versions
kept in ``.versions/`` (``shelf``), the new releases waiting in the inbox
for a decision (``awaiting``: "this episode has a new version"), those the
owner kept the official video over (``set_aside``: still in the inbox, no
longer new) and the rejected ones; ``slot_version`` is what a decision sends back
(``shown_slot_version``). ``legacy_without_file_id`` marks an official
video the ledger holds no confirmed file ID of: it is never replaced
until the owner binds its file; ``legacy_binding`` then says what is on
record and what the last audit of its Season folder showed
(``services/legacy_binding.py``).

``attention`` gathers everything that waits for the owner: ops stopped
``needs_owner``, attempts with a problem (``ambiguous_episode``,
``manifest_missing``, ``no_media``, ``no_extension``, the listing ones, a
failed attempt, a download whose task PikPak no longer lists, ``task_gone``),
episodes with a new release whose official video is still
unbound (``legacy_bindings``), subtitles a committed op could not move, and leftover
version swaps of before the ledger. Each item names the actions it takes.

``AttemptActions`` answers an attempt: confirm its files (no manifest,
``InboxService.confirm_seen_files``, #5), check again, assign the episode
of an ``ambiguous_episode`` attempt (``InventoryNote.assigned_episode``,
then the tidy runs), or abandon it, still downloading too (its files stay
where they are).
"""

from __future__ import annotations

import ast
import logging
import posixpath
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import serialized
from module.domain.episode_versions import group_label
from module.domain.ledger_states import (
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
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot, SlotMember, VersionSwap
from module.domain.models.ledger import CloudFile, DownloadAttempt, LedgerOp, LedgerStep
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.domain.relocate import Relocation
from module.repositories.batching import in_chunks
from module.repositories.ledger import LedgerRepository
from module.services import pack_view
from module.services.downloader.cloud_drive import DriveError
from module.services.inbox import (
    InboxService,
    InventoryNote,
    offered_files,
    owner_manifest,
)
from module.services.ledger_executor import ROLLBACK_KINDS, discardable, writes_may_land
from module.services.ledger_ops import (
    Decision,
    LedgerOps,
    Result,
    inbox_rejections,
    pending_subtitles,
)
from module.services.legacy_binding import binding_views, old_subtitle_views
from module.services.legacy_swaps import open_leftover, swap_json
from module.services.relocate import progress
from module.services.version_center import episode_label, member_labels

logger = logging.getLogger(__name__)

_HOLDS_THE_NAME = re.compile(r"name_taken: ('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\") \(([^()\s]+)\) holds the name")
_HOLDS_NAME = re.compile(r"('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\") \(([^()\s]+)\)")
"""The file an op's ``name_taken`` stop read under the name it wanted."""


def _literal(quoted: str) -> Optional[str]:
    try:
        return ast.literal_eval(quoted)
    except (ValueError, SyntaxError):
        return None

ATTENTION_STATES = (AttemptState.DOWNLOADING, AttemptState.INVENTORYING, AttemptState.COMPLETE, AttemptState.FAILED)
"""Attempts in these states with a problem wait for the owner. A
``downloading`` one has a problem only while its task is missing from the
task list and its folder is not provably empty (``task_gone``)."""
ABANDONABLE = frozenset({AttemptState.DOWNLOADING, AttemptState.INVENTORYING, AttemptState.COMPLETE,
                         AttemptState.FAILED})
"""What the owner may abandon: any attempt past its submit that is not abandoned yet."""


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
        takeable = await self._takeable([m.file_ref for m in members
                                         if MemberDisposition(m.disposition) is MemberDisposition.REJECTED])
        by_id = {m.id: m for m in members}
        unbound = await binding_views(self.session, [
            (s.id, active, files.get(active.file_ref) if active.file_ref else None)
            for s in slots if (active := by_id.get(s.active_member_id)) is not None])
        old_subtitles = await old_subtitle_views(self.session, [
            (s.id, m, m.id == s.active_member_id) for s in slots for m in members_by_slot[s.id]
            if m.file_ref is not None and (row := files.get(m.file_ref)) is not None
            and CloudOrigin(row.origin) is CloudOrigin.OWNER_CONFIRMED])
        return [dict(self.slot_json(s, members_by_slot[s.id], files, torrents, takeable),
                     legacy_binding=unbound.get(s.id), legacy_subtitles=old_subtitles.get(s.id)) for s in slots]

    async def _takeable(self, refs: Iterable[Optional[int]]) -> set[int]:
        """The rejected files ``take_back`` brings back: those last trashed by
        a REJECT of a release in the inbox (never one rejected from the shelf)."""
        return set(await inbox_rejections(self.session, refs))

    def slot_json(self, slot: EpisodeSlot, members: list[SlotMember], files: dict[int, CloudFile],
                  torrents: dict[int, Torrent], takeable: Collection[int] = frozenset()) -> dict[str, Any]:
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
                   and where(m) is Placement.INBOX]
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
            "rejected": [{**member(m), "can_take_back": self._can_take_back(m, files, takeable)} for m in others
                         if MemberDisposition(m.disposition) is MemberDisposition.REJECTED],
            "has_new_version": any(not m["in_pack"] for m in awaiting),
        }


    @staticmethod
    def _can_take_back(m: SlotMember, files: dict[int, CloudFile], takeable: Collection[int]) -> bool:
        row = files.get(m.file_ref) if m.file_ref else None
        return (row is not None and m.file_ref in takeable and Placement(row.placement) is Placement.TRASH
                and row.op_id is None)


async def overview(session: AsyncSession, *, inbox_path: Optional[str], bangumi_id: Optional[int] = None,
                   waiting_only: bool = False) -> dict[str, Any]:
    """Every rule's episodes, grouped by series and season (rules sharing a
    folder share its episodes), and every pack (``collections``);
    ``waiting_only``: only episodes and packs with a new release waiting for
    the owner. A waiting pack counts once in ``waiting_count``, its episodes
    not at all."""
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
        "op_id": op.id, "kind": OpKind(op.kind).value, "trigger": op.trigger.value
        if hasattr(op.trigger, "value") else op.trigger, "state": OpState(op.state).value,
        "attempt_id": op.attempt_id, "shown_slot_version": op.shown_slot_version,
        "error_code": op.error_code, "error_detail": op.error_detail, "legacy_swap_id": op.legacy_swap_id,
        "created_at": _iso(op.created_at), "finished_at": _iso(op.finished_at),
    }


async def _waiting_op(session: AsyncSession, op: LedgerOp) -> dict[str, Any]:
    steps = list((await session.execute(
        select(LedgerStep).where(LedgerStep.op_id == op.id).order_by(LedgerStep.seq))).scalars())
    files = await _rows(session, CloudFile, CloudFile.id, (s.file_ref for s in steps))
    rolling = any(s.compensates is not None for s in steps)
    placed = any(s.compensates is None and s.target_slot_id is not None
                 and Placement(s.to_placement) is Placement.OFFICIAL and StepState(s.state) is StepState.VERIFIED
                 and FileKind(files[s.file_ref].kind) is FileKind.VIDEO for s in steps)
    recovery = any(s.compensates is None and Placement(s.to_placement) is Placement.RECOVERY for s in steps)
    actions = ["retry"]
    if not rolling and not placed and recovery and OpKind(op.kind) in ROLLBACK_KINDS and not writes_may_land(steps):
        actions += ["rollback", "restore"]
    rel = Relocation.read(op.relocation) if OpKind(op.kind) is OpKind.RELOCATE else None
    if rel is not None and not rolling and not writes_may_land(steps):
        actions.append("rollback")
    if discardable(op, steps, {f.id: FileKind(f.kind) for f in files.values()}):
        actions.append("discard")
    taken = _HOLDS_NAME.search(op.error_detail or "") if op.error_code == "name_taken" else None
    item = op_json(op)
    item.update(
        slots=sorted({s.target_slot_id for s in steps if s.target_slot_id is not None}),
        rolling_back=rolling, placed=placed,
        name_taken=None if taken is None else _literal(taken.group(1)),
        in_recovery=[f.id for f in files.values() if Placement(f.placement) is Placement.RECOVERY],
        prepared_folder_id=op.prepared_folder_id, recovery_folder_id=op.recovery_folder_id,
        steps=[{"seq": s.seq, "action": s.action.value if hasattr(s.action, "value") else s.action,
                "state": StepState(s.state).value, "required": bool(s.required), "detail": s.detail,
                "to_placement": Placement(s.to_placement).value, "compensates": s.compensates,
                "file": file_json(files.get(s.file_ref))} for s in steps],
        actions=actions,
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
        "seen_files": [{"path": path, "size": note.foreign_sizes.get(path)} for path in note.foreign],
        "checks_stopped": AttemptState(attempt.state) is AttemptState.INVENTORYING and attempt.next_check_at is None,
    }


async def _attempt_json(session: AsyncSession, attempt: DownloadAttempt,
                        torrents: dict[int, Torrent]) -> dict[str, Any]:
    note = InventoryNote.read(attempt.problem_detail)
    problem = AttemptProblem(attempt.problem) if attempt.problem else None
    state = AttemptState(attempt.state)
    actions = list(_ATTEMPT_ACTIONS.get(problem, _ANY_PROBLEM))
    offered = offered_files(note) if problem is AttemptProblem.MANIFEST_MISSING else None
    if offered is not None and state is AttemptState.INVENTORYING:
        actions.insert(0, "confirm_files")
    if state in (AttemptState.FAILED, AttemptState.DOWNLOADING):
        actions = ["abandon"]
    files = await LedgerRepository(session).files_of_attempt(attempt.id)
    torrent = torrents.get(attempt.torrent_id)
    unmatched = await _unmatched(session, attempt, note) if problem is AttemptProblem.UNMATCHED_FILES else {
        "expected_files": [], "seen_files": [], "checks_stopped": False}
    return {
        "attempt_id": attempt.id, "torrent_id": attempt.torrent_id, "torrent_name": torrent.name if torrent else "",
        "bangumi_id": torrent.bangumi_id if torrent else None, "state": state.value,
        "problem": problem.value if problem else None, "message": note.message,
        "missing": note.missing, "foreign": note.foreign, "downloading": note.downloading, "lost": note.lost,
        "confirmable": note.confirmable, "assigned_episode": note.assigned_episode,
        "candidates": None if "confirm_files" not in actions else {
            "fingerprint": note.fingerprint, "count": len(offered), "total_size": sum(size for _, size in offered),
            "files": [{"path": path, "size": size} for path, size in offered],
        },
        "next_check_at": _iso(attempt.next_check_at), "created_at": _iso(attempt.created_at),
        "files": [file_json(f) for f in files], "actions": actions,
        **unmatched,
    }


async def _blocked_by(session: AsyncSession, account_key: str, detail: Optional[str]) -> Optional[dict[str, Any]]:
    """The file a subtitle's failed step read under its name (``name_taken``),
    and whether the ledger knows it: one it does not (an old subtitle from
    before the ledger) is never moved, and stays beside the new video."""
    found = _HOLDS_THE_NAME.search(detail or "")
    if found is None:
        return None
    try:
        name = ast.literal_eval(found.group(1))
    except (ValueError, SyntaxError):
        return None
    known = await LedgerRepository(session).file_by_cloud_id(account_key, found.group(2))
    return {"name": name, "file_id": found.group(2), "in_ledger": known is not None}


async def _legacy_bindings(session: AsyncSession, in_pack: Collection[int]) -> list[dict[str, Any]]:
    """The old episodes a new release waits for (not one the owner set
    aside) while their official video is unbound: only those ask for the
    owner, never the rest of the library from before the ledger. A waiting
    pack's releases (``in_pack``) are bound where the pack is replaced."""
    waiting = set((await session.execute(
        select(SlotMember.slot_id).join(CloudFile, CloudFile.id == SlotMember.file_ref)
        .where(SlotMember.disposition == MemberDisposition.AWAITING_OWNER, SlotMember.kept_current_at.is_(None),
               SlotMember.id.not_in(in_pack), CloudFile.placement == Placement.INBOX))).scalars())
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
    attempt_query = select(DownloadAttempt).where(DownloadAttempt.state.in_(ATTENTION_STATES),
                                                  DownloadAttempt.problem.is_not(None)).order_by(DownloadAttempt.id)
    if account_key is not None:
        attempt_query = attempt_query.where(DownloadAttempt.account_key == account_key)
    packs = await pack_view.packs(session)
    on_pack_card = {a.id for p in packs if p.status in ("incomplete", "mismatched", "downloading")
                    for a in p.attempts}
    attempts = [a for a in (await session.execute(attempt_query)).scalars() if a.id not in on_pack_card]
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
            select(LedgerStep.file_ref, LedgerStep.detail).where(LedgerStep.file_ref.in_(refs),
                                                                 LedgerStep.state == StepState.FAILED))).all())
        subtitles.append({
            "slot_id": slot_id, "episode_key": slot.episode_key if slot else None,
            "official_name": slot.official_name if slot else None,
            "files": [dict(file_json(r), detail=details.get(r.id),
                           blocked_by=await _blocked_by(session, r.account_key, details.get(r.id))) for r in rows],
            "actions": ["retry_subtitles"],
        })
    swaps = list((await session.execute(select(VersionSwap).order_by(VersionSwap.id))).scalars())
    slots = await _rows(session, EpisodeSlot, EpisodeSlot.id, (w.slot_id for w in swaps))
    leftovers = [swap_json(w, slots.get(w.slot_id), swaps) for w in swaps
                 if open_leftover(w, swaps, slots.get(w.slot_id))]
    bindings = await _legacy_bindings(session, {m for p in packs for m in p.waiting_members()})
    stopped_packs = sum(p.status in ("incomplete", "mismatched") for p in packs)
    return {
        "ops": ops, "attempts": attempt_items, "subtitles": subtitles, "legacy_swaps": leftovers,
        "legacy_bindings": bindings,
        "count": len(ops) + len(attempt_items) + len(subtitles) + len(leftovers) + len(bindings) + stopped_packs,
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
        note = InventoryNote.read(attempt.problem_detail)
        offered = offered_files(note) is not None and AttemptState(attempt.state) is AttemptState.INVENTORYING
        if offered and fingerprint != note.fingerprint:
            return Decision(action, Result.CONFLICT, code="listing_changed",
                            detail="the files are not the ones the page showed; read them again")
        if not offered:
            return Decision(action, Result.REFUSED, code="not_confirmable",
                            detail="no listing read twice the same waits for a confirm")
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
        once complete, what its tidy did; still inventorying, 202 ``waiting``
        with the problem it waits on; failed, 202 ``needs_owner``."""
        if state is AttemptState.COMPLETE:
            return await self._tidied(action, await self.tidy.tidy(attempt_id))
        async with self._turn():
            attempt = await self._attempt(attempt_id)
            problem = attempt.problem.value if attempt is not None and attempt.problem else ""
        if state is AttemptState.FAILED:
            return Decision(action, Result.NEEDS_OWNER, code="attempt_failed", detail=problem)
        return Decision(action, Result.WAITING, code="still_inventorying",
                        detail=problem or (state.value if state else ""))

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
            note.assigned_episode = f"{episode:g}"
            await self.repo.set_attempt_problem(attempt_id, None, note.text(), None)
        return await self._tidied(action, await self.tidy.tidy(attempt_id))

    async def abandon(self, attempt_id: int) -> Decision:
        """The owner gives up on an attempt: it is ``abandoned``; its files
        stay where they are, the ledger places none of them. A
        ``downloading`` one too (its task gone from PikPak, or stuck): a task
        it never proved its own (``root_verified``) leaves it for the note
        (``dropped_task``, ``dropped_root``), as a failure does, and is
        never forgotten. Its torrent can be downloaded again."""
        async with self._turn():
            return await self.abandon_in_turn(attempt_id)

    async def abandon_in_turn(self, attempt_id: int) -> Decision:
        """``abandon`` inside a turn the caller holds."""
        action = "abandon"
        attempt = await self._attempt(attempt_id)
        if attempt is None:
            return Decision(action, Result.REFUSED, code="not_found")
        state = AttemptState(attempt.state)
        if state not in ABANDONABLE:
            return Decision(action, Result.REFUSED, code="cannot_abandon", detail=state.value)
        held = [f.id for f in await self.repo.files_of_attempt(attempt_id) if f.op_id is not None]
        if held:
            return Decision(action, Result.CONFLICT, code="op_in_flight")
        values = {}
        if state is AttemptState.DOWNLOADING:
            note = InventoryNote.read(attempt.problem_detail)
            if not note.root_verified and (attempt.pikpak_task_id or attempt.root_file_id):
                note.dropped_task, note.dropped_root = attempt.pikpak_task_id, attempt.root_file_id
                values = dict(pikpak_task_id=None, root_file_id=None, problem_detail=note.text())
        if not await self.repo.advance_attempt(attempt_id, state, AttemptState.ABANDONED, **values):
            return Decision(action, Result.CONFLICT, code="changed")
        if state is AttemptState.DOWNLOADING:
            logger.info("[ledger] attempt %s abandoned by the owner while downloading", attempt_id)
        return Decision(action, Result.DONE)


@dataclass(frozen=True)
class AnswerItem:
    """One answer to an item of ``attention``: an op (``retry``,
    ``rollback``, ``restore``, ``discard``), an attempt (``recheck``,
    ``abandon``) or an episode's subtitles (``retry_subtitles``)."""

    kind: str
    id: int
    action: str


OP_ANSWERS = frozenset({"retry", "rollback", "restore", "discard"})
ATTEMPT_ANSWERS = frozenset({"recheck", "abandon"})


async def answer_many(ops: LedgerOps, attempts: AttemptActions, items: Iterable[AnswerItem]) -> list[Decision]:
    """Each answer on its own, in the order sent, as its own button would
    run it; a drive error answers that item ``waiting`` (``drive_waiting``,
    as its own button does) and the rest go on. ``restore`` is
    ``rollback``: the old video back from ``recovery/``."""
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
        decision = await (ops.retry(item.id) if item.action == "retry" else ops.rollback(item.id))
        decision.action = item.action
        return decision
    if item.kind == "attempt" and item.action in ATTEMPT_ANSWERS:
        return await (attempts.recheck(item.id) if item.action == "recheck" else attempts.abandon(item.id))
    if item.kind == "subtitles" and item.action == "retry_subtitles":
        return await ops.retry_subtitles(item.id)
    return Decision(item.action, Result.REFUSED, code="unsupported_action", detail=f"{item.kind} {item.action}")
