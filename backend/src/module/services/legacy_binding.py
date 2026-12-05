"""Videos from before the file ledger: audited on demand, read-only, and
bound only when the owner confirms one file.

An episode needs it while its official version has no ledger file, or one
migration 0020 recorded for an unconfirmed account (``legacy``). Its Season
folder is read only when a new release of that episode arrives
(``audit_arrivals``, from the tidy) or the owner asks (``audit``); nothing
scans at startup or across the library. ``legacy_bind_candidate`` keeps the
last audit of each such version.

Neither the audit nor ``confirm`` writes to the cloud: they call only
``find_folder``, ``children`` and ``stat``. ``confirm`` binds the one file
the owner chose from the audit the page showed, after reading the folder and
that file again; it moves nothing and starts no op.

``fill`` is for an old version with no file ID whose audit found no video
under the official name: the owner picks one new release waiting in the
inbox, and one PLACE op (``ledger_plan.plan_fill``) puts that video alone
under the official name. The Season folder is read again first, the same
way, and must still show no video or unknown file of the official name's
stem, no other video of the episode and no subtitle of the official name
(``fill_blocks``: such a subtitle is another version's, and a player would
show it with the new video; it is named, never claimed, moved or deleted);
a stored audit only says the page may offer it. The op keeps the Season
folder it approved (``ledger_op.season_scope``), which the executor reads
again before each write of the op, a retry's included. The old version and
its audit stay on record, never written to the cloud. Once the fill op
committed, the same request shelves the release's other cuts of the
episode still waiting in the inbox, one ``LedgerOps.shelve`` op each (as
Plan B shelves them): a separate op after the fill, so a fill that stops
leaves them waiting, and a cut that cannot be shelved stays waiting with
its reason in the answer's ``followups``.

The Season folder is the one path the season's rules name, found by that
path and read back up its parent chain by IDs: a folder whose chain is not
that path (renamed, or moved whole with its ID) is ``season_folder_moved``.
``confirm`` binds only within the scope the page showed (``SeasonScope``):
the same account, folder ID and path, the rules naming that path alone, and
the chain read again after the file itself. Every op that would touch the
video later checks the same scope first (``services/legacy_scope.py``).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Collection, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.inbox_paths import clean_cloud_path
from module.domain.ledger_plan import OpPlan, Refused, SlotTarget, plan_fill
from module.domain.ledger_states import (
    AuditState,
    CloudOrigin,
    FileKind,
    MemberBinding,
    MemberDisposition,
    Placement,
    Seen,
)
from module.domain.legacy_binding import (
    BINDABLE_REASONS,
    UNREAD_REASONS,
    Audit,
    AuditReason,
    Expected,
    FillBlock,
    FillScope,
    ListedFile,
    OutOfScope,
    SeasonScope,
    Why,
    fill_blocks,
    judge,
    out_of_scope,
)
from module.domain.media_types import stem_key
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapStep,
    VersionSwap,
)
from module.domain.models.ledger import (
    CloudFile,
    LedgerOp,
    LegacyBindCandidate,
    OfficialTarget,
)
from module.repositories.batching import in_chunks
from module.repositories.ledger import LedgerRepository
from module.services.downloader.cloud_drive import CloudDrive, DriveError
from module.services.ledger_ops import Decision, LedgerOps, Planned, Result, ledger_file
from module.services.legacy_scope import folder_chain, season_rule_paths
from module.services.legacy_swaps import unsettled_swap_clauses

logger = logging.getLogger(__name__)

LEGACY_ACCOUNT = "legacy"
"""The account of the files migration 0020 carried over, never confirmed."""

AUDIT = "legacy_audit"
BIND = "legacy_bind"
FILL = "legacy_fill"


def unbound_kind(member: Optional[SlotMember], file: Optional[CloudFile]) -> Optional[str]:
    """Why an episode's official version needs the owner to bind its file:
    ``no_file_id``, ``legacy_account``, or None when it does not."""
    if member is None:
        return None
    if member.file_ref is None or file is None:
        return "no_file_id"
    return "legacy_account" if file.account_key == LEGACY_ACCOUNT else None


@dataclass(frozen=True)
class _Target:
    """An unbound official version as one turn read it."""

    slot_id: int
    slot_version: int
    member_id: int
    series_id: int
    season: int
    file_ref: Optional[int]
    expected: Expected
    season_paths: frozenset[str]
    ledger_parents: frozenset[str]
    """The Season folders this account's official videos of the season sit in."""


@dataclass(frozen=True)
class _Season:
    """One read of a season's folder: its files, or why there are none to judge."""

    path: Optional[str] = None
    folder_id: Optional[str] = None
    files: tuple[ListedFile, ...] = ()
    failed: Optional[AuditReason] = None


class _Refuse(Exception):
    """Ends a turn with nothing written."""

    def __init__(self, decision: Decision):
        super().__init__(decision.code)
        self.decision = decision


class LegacyBinding:
    """Audits and binds the old official videos of one drive's account."""

    def __init__(self, session: AsyncSession, drive: CloudDrive, *, library_path: str,
                 ops: Optional[LedgerOps] = None):
        self.session = session
        self.drive = drive
        self.repo = LedgerRepository(session)
        self.library = clean_cloud_path(library_path)
        self.ops = ops

    @asynccontextmanager
    async def _turn(self) -> AsyncIterator[None]:
        async with serialized(self.session):
            try:
                yield
            except BaseException:
                await self.session.rollback()
                raise
            await self.session.commit()

    # Reads

    async def _target(self, action: str, slot_id: int) -> _Target:
        """Inside a turn; raises ``_Refuse`` when the episode has nothing to bind."""

        def refuse(result: Result, code: str, detail: str = "") -> _Refuse:
            return _Refuse(Decision(action, result, slot_id, code=code, detail=detail))

        slot = await self.session.get(EpisodeSlot, slot_id, populate_existing=True)
        if slot is None:
            raise refuse(Result.REFUSED, "not_found", "no such episode")
        if slot.op_id is not None:
            raise refuse(Result.CONFLICT, "op_in_flight", f"op {slot.op_id} is changing this episode")
        member = None if slot.active_member_id is None else await self.session.get(
            SlotMember, slot.active_member_id, populate_existing=True)
        file = None if member is None or member.file_ref is None else await self.session.get(
            CloudFile, member.file_ref, populate_existing=True)
        kind = unbound_kind(member, file)
        if kind is None:
            raise refuse(Result.REFUSED, "not_legacy", "the episode's video needs no binding")
        if file is not None and file.op_id is not None:
            raise refuse(Result.CONFLICT, "op_in_flight", f"op {file.op_id} holds the file")
        required = file.file_id if kind == "legacy_account" else None
        season_slots = select(EpisodeSlot.id).where(EpisodeSlot.series_id == slot.series_id,
                                                    EpisodeSlot.season == slot.season)
        parents = (await self.session.execute(
            select(CloudFile.seen_parent_id).where(
                CloudFile.account_key == self.drive.account_key, CloudFile.slot_id.in_(season_slots),
                CloudFile.kind == FileKind.VIDEO, CloudFile.placement == Placement.OFFICIAL,
                CloudFile.seen_parent_id.is_not(None)).distinct())).scalars()
        swap = await self.session.scalar(
            select(VersionSwap.id).where(
                VersionSwap.slot_id == slot.id, VersionSwap.step != SwapStep.DONE,
                VersionSwap.retired_file_id.is_not(None),
                *unsettled_swap_clauses()).limit(1))
        return _Target(
            slot.id, slot.version, member.id, slot.series_id, slot.season, member.file_ref,
            Expected(slot.official_name, slot.season, slot.episode_key, member.file_size,
                     required or member.cloud_file_id, required, swap is not None),
            frozenset(await season_rule_paths(self.session, slot.series_id, slot.season, self.library)),
            frozenset(parents),
        )

    async def _read_season(self, target: _Target) -> _Season:
        """Out of the queue: the one Season folder of the episode, listed
        alone (no subfolder, no other season), never made."""
        if len(target.season_paths) != 1:
            return _Season(failed=AuditReason.SEASON_FOLDERS_DISAGREE if target.season_paths
                           else AuditReason.SEASON_FOLDER_UNKNOWN)
        (path,) = target.season_paths
        try:
            folder = await self.drive.find_folder(path)
            if folder is None:
                return _Season(path, failed=AuditReason.SEASON_FOLDER_MISSING)
            if target.ledger_parents - {folder}:
                return _Season(path, folder, failed=AuditReason.SEASON_FOLDERS_DISAGREE)
            chain = await folder_chain(self.drive, folder)
            if chain is None:
                return _Season(path, folder, failed=AuditReason.SEASON_FOLDER_NOT_VISIBLE)
            if chain.broken:
                return _Season(path, folder, failed=AuditReason.SEASON_FOLDER_OUTSIDE_LIBRARY)
            if not chain.is_at(path):
                return _Season(path, folder, failed=AuditReason.SEASON_FOLDER_MOVED)
            listing = await self.drive.children(folder)
        except DriveError as e:
            logger.info("[legacy-binding] %s cannot be read: %s", path, e)
            return _Season(path, failed=AuditReason.READ_FAILED)
        if not listing.exhaustive:
            return _Season(path, folder, failed=AuditReason.LISTING_INCOMPLETE)
        files = tuple(ListedFile(e.file_id, e.name, e.size, e.mime_type, e.complete)
                      for _, e in listing.entries if not e.is_folder)
        return _Season(path, folder, files)

    async def _judge(self, target: _Target, season: _Season) -> Audit:
        """Inside a turn: the read judged against what the ledger holds now."""
        if season.failed is not None:
            return Audit(self.drive.account_key, season.failed, season.path, season.folder_id)
        taken: set[str] = set()
        for chunk in in_chunks([f.file_id for f in season.files]):
            taken.update((await self.session.execute(
                select(CloudFile.file_id).where(CloudFile.account_key == self.drive.account_key,
                                                CloudFile.file_id.in_(chunk)))).scalars())
        return judge(target.expected, season.files, account_key=self.drive.account_key,
                     season_path=season.path, season_folder_id=season.folder_id, taken=taken)

    async def _record(self, target: _Target, audit: Audit, state: Optional[AuditState] = None) -> None:
        only = audit.candidates[0] if len(audit.candidates) == 1 else None
        await self.repo.save_candidate(
            target.member_id, state or audit.state, file_id=only.file_id if only else None,
            name=only.name if only else None, size=only.size if only else None,
            parent_id=audit.season_folder_id if only else None, evidence_note=audit.text(),
        )

    # Audit

    async def audit(self, slot_id: int) -> Decision:
        """The owner asks: read the episode's Season folder and keep what it
        shows. ``done`` once read (``code`` says what), ``waiting`` when it
        could not be read."""
        try:
            async with self._turn():
                target = await self._target(AUDIT, slot_id)
            season = await self._read_season(target)
            async with self._turn():
                audit = await self._unchanged(AUDIT, target, season)
                await self._record(target, audit)
        except _Refuse as refused:
            return refused.decision
        result = Result.WAITING if audit.reason in UNREAD_REASONS else Result.DONE
        return Decision(AUDIT, result, slot_id, target.member_id, code=audit.reason.value)

    async def _unchanged(self, action: str, target: _Target, season: _Season) -> Audit:
        """Inside a turn: the episode is still what was read for; its audit."""
        now = await self._target(action, target.slot_id)
        if now != target:
            raise _Refuse(Decision(action, Result.CONFLICT, target.slot_id, target.member_id, code="changed",
                                   detail="the episode changed while its folder was read"))
        return await self._judge(now, season)

    async def audit_arrivals(self, slot_ids: Collection[int]) -> None:
        """New releases of these episodes arrived: audit those whose official
        video is unbound, reading each season's folder once. It only adds
        evidence, so a failure never stops the caller."""
        try:
            targets: list[_Target] = []
            async with self._turn():
                for slot_id in slot_ids:
                    try:
                        targets.append(await self._target(AUDIT, slot_id))
                    except _Refuse:
                        continue
            seasons: dict[tuple, _Season] = {}
            for target in targets:
                key = (target.series_id, target.season, target.season_paths, target.ledger_parents)
                if key not in seasons:
                    seasons[key] = await self._read_season(target)
                try:
                    async with self._turn():
                        await self._record(target, await self._unchanged(AUDIT, target, seasons[key]))
                except _Refuse as refused:
                    logger.info("[legacy-binding] slot %s: %s", target.slot_id, refused.decision.code)
        except Exception:
            logger.exception("[legacy-binding] the audit of slots %s failed", list(slot_ids))

    # Confirm

    async def confirm(self, slot_id: int, member_id: int, file_id: str, fingerprint: str,
                      shown_slot_version: int) -> Decision:
        """The owner says ``file_id`` is the episode's official video, as
        the audit with ``fingerprint`` showed it."""
        ids = dict(slot_id=slot_id, member_id=member_id)
        try:
            async with downloader_lane():
                async with self._turn():
                    target = await self._target(BIND, slot_id)
                    shown = await self._shown(target, member_id, file_id, fingerprint, shown_slot_version)
                season = await self._read_season(target)
                async with self._turn():
                    fresh = await self._unchanged(BIND, target, season)
                    if fresh.reason in UNREAD_REASONS:
                        return Decision(BIND, Result.WAITING, code=fresh.reason.value, **ids)
                    stale = fresh.reason not in BINDABLE_REASONS or fresh.fingerprint != shown.fingerprint
                    stale = stale or fresh.season_path != shown.season_path
                    if stale:
                        await self._record(target, fresh)
                if stale:
                    return Decision(BIND, Result.CONFLICT, code="listing_changed",
                                    detail="the Season folder is not what the page showed; read it again", **ids)
                await self._same_file(target, fresh, file_id)
                await self._in_scope(target, fresh)
                async with self._turn():
                    again = await self._unchanged(BIND, target, season)
                    if again.fingerprint != fresh.fingerprint:
                        raise _Refuse(Decision(BIND, Result.CONFLICT, code="changed",
                                               detail="the ledger took a file of the folder meanwhile", **ids))
                    await self._bind(target, again, file_id)
        except _Refuse as refused:
            decision = refused.decision
            decision.member_id = member_id
            return decision
        logger.info("[legacy-binding] slot %s: member %s bound to %s by the owner", slot_id, member_id, file_id)
        return Decision(BIND, Result.DONE, **ids)

    async def _shown(self, target: _Target, member_id: int, file_id: str, fingerprint: str,
                     shown_slot_version: int) -> Audit:
        """Inside a turn: the stored audit, when it is the one the page
        showed and ``file_id`` may be bound from it."""

        def refuse(result: Result, code: str, detail: str) -> _Refuse:
            return _Refuse(Decision(BIND, result, target.slot_id, code=code, detail=detail))

        if target.slot_version != shown_slot_version:
            raise refuse(Result.CONFLICT, "version_conflict",
                         f"the episode is at version {target.slot_version}, the page showed {shown_slot_version}")
        if target.member_id != member_id:
            raise refuse(Result.CONFLICT, "changed", "the episode has another official version")
        (row,) = await self.repo.candidates([member_id]) or [None]
        audit = None if row is None else Audit.read(row.evidence_note)
        if row is None or audit is None or AuditState(row.audit_state) not in (AuditState.CANDIDATE,
                                                                               AuditState.AMBIGUOUS):
            raise refuse(Result.REFUSED, "not_audited", "no audit of this episode offers a file")
        if audit.account_key != self.drive.account_key:
            raise refuse(Result.REFUSED, "account_changed", "the audit read another account; audit again")
        if audit.fingerprint != fingerprint:
            raise refuse(Result.CONFLICT, "listing_changed", "a later audit replaced the one the page showed")
        candidate = audit.candidate(file_id)
        if candidate is None or candidate.blocked is not None:
            raise refuse(Result.REFUSED, "not_bindable",
                         candidate.blocked if candidate else "the audit did not offer this file")
        return audit

    async def _same_file(self, target: _Target, audit: Audit, file_id: str) -> None:
        """Out of the queue: the file itself, read back by its ID, is still
        what the audit lists, in the Season folder."""

        def refuse(result: Result, code: str, detail: str) -> _Refuse:
            return _Refuse(Decision(BIND, result, target.slot_id, code=code, detail=detail))

        try:
            found = await self.drive.stat(file_id)
        except DriveError as e:
            raise refuse(Result.WAITING, "read_failed", str(e)) from e
        if found.seen is Seen.NOT_VISIBLE:
            raise refuse(Result.WAITING, "file_not_visible", "the file cannot be read now")
        listed, entry = audit.candidate(file_id), found.entry
        if (found.seen is not Seen.LIVE or entry is None or entry.file_id != file_id or entry.is_folder
                or not entry.complete or entry.parent_id != audit.season_folder_id or entry.name != listed.name
                or entry.size != listed.size):
            raise refuse(Result.CONFLICT, "file_changed", f"the file reads {found.seen.value} or has changed")

    async def _in_scope(self, target: _Target, audit: Audit) -> None:
        """Out of the queue, after the file's own read: the Season folder,
        read up its parent chain by IDs again, is still the scope the audit
        read and the rules name, so a folder renamed or moved whole binds
        nothing."""
        scope = SeasonScope(audit.account_key, audit.season_path or "", audit.season_folder_id or "")
        chain = await folder_chain(self.drive, audit.season_folder_id)
        reason = out_of_scope(scope, account_key=self.drive.account_key, rule_paths=target.season_paths,
                              chain=chain)
        if reason is None:
            return
        if reason is OutOfScope.NOT_VISIBLE:
            result, code = Result.WAITING, "season_folder_not_visible"
        elif reason is OutOfScope.ACCOUNT_CHANGED:
            result, code = Result.REFUSED, "account_changed"
        else:
            result, code = Result.CONFLICT, "season_folder_moved"
        raise _Refuse(Decision(BIND, result, target.slot_id, code=code,
                               detail=f"{reason.value}: the Season folder is not where the audit read it"))

    async def _bind(self, target: _Target, audit: Audit, file_id: str) -> None:
        """Inside a turn: the official name, the ledger file, the member and
        the episode's version, all or nothing."""

        def refuse(result: Result, code: str, detail: str) -> _Refuse:
            return _Refuse(Decision(BIND, result, target.slot_id, code=code, detail=detail))

        account, name = self.drive.account_key, target.expected.official_name
        listed = audit.candidate(file_id)
        if await self.repo.file_by_cloud_id(account, file_id) is not None:
            raise refuse(Result.REFUSED, "file_already_bound", "the ledger already holds this file")
        other = await self.session.scalar(select(CloudFile.id).where(
            CloudFile.slot_id == target.slot_id, CloudFile.kind == FileKind.VIDEO,
            CloudFile.placement == Placement.OFFICIAL, CloudFile.id.is_distinct_from(target.file_ref)).limit(1))
        if other is not None:
            raise refuse(Result.REFUSED, "episode_has_another_official", f"ledger file {other} is its official video")
        key = stem_key(name)
        if not (await self.repo.reserve_official_target(account, audit.season_folder_id, key, target.slot_id)
                and await self.repo.settle_official_target(account, audit.season_folder_id, key, target.slot_id)):
            raise refuse(Result.REFUSED, "official_name_taken", "the ledger gives this name to another episode")
        known = dict(
            account_key=account, origin=CloudOrigin.OWNER_CONFIRMED, kind=FileKind.VIDEO,
            placement=Placement.OFFICIAL, slot_id=target.slot_id, size=listed.size, mime_type=listed.mime_type,
        )
        if target.expected.required_file_id == file_id:
            file_ref = target.file_ref
            result = await self.session.execute(
                update(CloudFile)
                .where(CloudFile.id == file_ref, CloudFile.account_key == LEGACY_ACCOUNT,
                       CloudFile.file_id == file_id, CloudFile.op_id.is_(None))
                .values(seen=Seen.LIVE, seen_parent_id=audit.season_folder_id, seen_name=listed.name,
                        seen_at=datetime.now(timezone.utc), **known)
                .execution_options(synchronize_session=False))
            if result.rowcount != 1:
                raise refuse(Result.CONFLICT, "changed", "the ledger file changed meanwhile")
        else:
            row = await self.repo.record_file(file_id=file_id, parent_id=audit.season_folder_id,
                                              name=listed.name, **known)
            if row is None:
                raise refuse(Result.CONFLICT, "changed", "the ledger refused the file")
            file_ref = row.id
        member = await self.session.get(SlotMember, target.member_id, populate_existing=True)
        member.file_ref = file_ref
        member.binding = MemberBinding.VERIFIED
        member.cloud_file_id = file_id
        member.file_state = MemberFileState.READY
        await self.session.flush()
        moved = await self.session.execute(
            update(EpisodeSlot)
            .where(EpisodeSlot.id == target.slot_id, EpisodeSlot.version == target.slot_version)
            .values(version=EpisodeSlot.version + 1)
            .execution_options(synchronize_session=False))
        if moved.rowcount != 1:
            raise refuse(Result.CONFLICT, "version_conflict", "the episode changed meanwhile")
        await self._record(target, audit, AuditState.CONFIRMED)

    # Fill

    async def fill(self, slot_id: int, member_id: int, shown_active_member_id: int, fingerprint: str,
                   shown_slot_version: int) -> Decision:
        """The owner puts the waiting release ``member_id`` under the official
        name of an episode whose old version (``shown_active_member_id``) has
        no file ID and whose audit with ``fingerprint`` found no video there."""
        ids = dict(slot_id=slot_id, member_id=member_id)
        try:
            async with downloader_lane():
                async with self._turn():
                    target = await self._target(FILL, slot_id)
                    self._fillable(target, shown_active_member_id, shown_slot_version)
                    await self._shown_empty(target, fingerprint)
                    gathered = await self._fill_inputs(target, member_id, "")
                season = await self._read_season(target)
                async with self._turn():
                    fresh = await self._unchanged(FILL, target, season)
                    await self._record(target, fresh)
                plan, gathered, scope = self._planned(target, fresh, fingerprint, season, gathered)
                decision = await self.ops.run_planned(
                    FILL, plan, gathered, shown=shown_slot_version, reserve=True,
                    check=lambda: self._fill_check(target, member_id, gathered.season_id),
                    prepare=lambda _repo, op_id: self._keep_scope(op_id, scope), **ids)
        except _Refuse as refused:
            decision = refused.decision
            decision.member_id = member_id
            return decision
        logger.info("[legacy-binding] slot %s: the owner fills the official place with member %s: %s %s", slot_id,
                    member_id, decision.result.value, decision.code or "")
        if decision.result is Result.DONE:
            decision.followups = await self._shelve_siblings(slot_id, member_id)
        return decision

    async def _shelve_siblings(self, slot_id: int, member_id: int) -> list[dict[str, Any]]:
        """After a fill committed: the picked release's other videos of the
        episode still waiting in the inbox (its other cuts) go to
        ``.versions/``, one shelve op each. Each answer is kept; one that
        did not shelve leaves its cut waiting in the inbox."""
        async with self._turn():
            picked = await self.session.get(SlotMember, member_id, populate_existing=True)
            placed = None if picked is None or picked.file_ref is None else await self.session.get(
                CloudFile, picked.file_ref, populate_existing=True)
            if placed is None or placed.attempt_id is None:
                return []
            siblings = list((await self.session.execute(
                select(SlotMember.id).join(CloudFile, CloudFile.id == SlotMember.file_ref)
                .where(SlotMember.slot_id == slot_id, SlotMember.id != member_id,
                       SlotMember.disposition == MemberDisposition.AWAITING_OWNER,
                       CloudFile.attempt_id == placed.attempt_id, CloudFile.slot_id == slot_id,
                       CloudFile.placement == Placement.INBOX, CloudFile.kind == FileKind.VIDEO)
                .order_by(SlotMember.id))).scalars())
        answers = []
        for sibling in siblings:
            try:
                shelved = await self.ops.shelve(slot_id, sibling, None)
            except DriveError as e:
                shelved = Decision("shelve", Result.WAITING, slot_id, sibling, code="drive_error", detail=str(e))
            logger.info("[legacy-binding] slot %s: the fill shelves member %s: %s %s", slot_id, sibling,
                        shelved.result.value, shelved.code or "")
            answers.append(shelved.json())
        return answers

    def _fillable(self, target: _Target, shown_active_member_id: int, shown_slot_version: int) -> None:
        def refuse(result: Result, code: str, detail: str) -> _Refuse:
            return _Refuse(Decision(FILL, result, target.slot_id, code=code, detail=detail))

        if self.ops is None:
            raise refuse(Result.REFUSED, "unsupported_action", "no ledger op runs here")
        if target.slot_version != shown_slot_version:
            raise refuse(Result.CONFLICT, "version_conflict",
                         f"the episode is at version {target.slot_version}, the page showed {shown_slot_version}")
        if target.member_id != shown_active_member_id:
            raise refuse(Result.CONFLICT, "changed", "the episode has another official version")
        if target.file_ref is not None:
            raise refuse(Result.REFUSED, "not_fillable", "the old version has a file ID on record; bind it")
        if target.expected.old_swap_unfinished:
            raise refuse(Result.REFUSED, "old_swap_unfinished",
                         "a swap from before the ledger never finished for this episode")

    async def _shown_empty(self, target: _Target, fingerprint: str) -> None:
        """Inside a turn: the stored audit is this account's, found no video
        under the official name, and is the one the page showed."""
        (row,) = await self.repo.candidates([target.member_id]) or [None]
        audit = None if row is None else Audit.read(row.evidence_note)
        if audit is None or audit.reason is not AuditReason.NO_FILE:
            raise _Refuse(Decision(FILL, Result.REFUSED, target.slot_id, code="not_audited",
                                   detail="no audit of this episode found its official place empty"))
        if audit.account_key != self.drive.account_key:
            raise _Refuse(Decision(FILL, Result.REFUSED, target.slot_id, code="account_changed",
                                   detail="the audit read another account; audit again"))
        if audit.fingerprint != fingerprint:
            raise _Refuse(Decision(FILL, Result.CONFLICT, target.slot_id, code="listing_changed",
                                   detail="a later audit replaced the one the page showed"))

    async def _fill_inputs(self, target: _Target, member_id: int, season_id: str) -> Planned:
        """Inside a turn: the picked release is a video of this episode
        waiting in the inbox, of this account, that no op holds."""

        def refuse(code: str, detail: str) -> _Refuse:
            return _Refuse(Decision(FILL, Result.REFUSED, target.slot_id, code=code, detail=detail))

        member = await self.session.get(SlotMember, member_id, populate_existing=True)
        if member is None or member.slot_id != target.slot_id:
            raise _Refuse(Decision(FILL, Result.REFUSED, target.slot_id, code="not_found",
                                   detail="no such version of this episode"))
        if MemberDisposition(member.disposition) is not MemberDisposition.AWAITING_OWNER or member.file_ref is None:
            raise refuse("not_awaiting", "this version is not waiting for a decision")
        video = await self.session.get(CloudFile, member.file_ref, populate_existing=True)
        if (video is None or Placement(video.placement) is not Placement.INBOX or FileKind(video.kind) is not FileKind.VIDEO
                or video.slot_id != target.slot_id or video.attempt_id is None):
            raise refuse("not_in_inbox", "the new version is no longer in the inbox")
        if video.account_key != self.drive.account_key:
            raise refuse("legacy_unconfirmed", "the new version is of another account")
        if video.op_id is not None:
            raise _Refuse(Decision(FILL, Result.CONFLICT, target.slot_id, code="op_in_flight",
                                   detail=f"op {video.op_id} holds the new version"))
        return Planned(files={"video": ledger_file(video, member)},
                       positions={video.id: (video.seen_parent_id, video.seen_name)},
                       season_id=season_id, official_name=target.expected.official_name)

    async def _fill_check(self, target: _Target, member_id: int, season_id: str) -> Planned:
        """In the turn that opens the op: the episode, the old version and
        the picked release are still what was read, and the official name in
        that Season folder is no other episode's."""
        now = await self._target(FILL, target.slot_id)
        if now != target:
            raise _Refuse(Decision(FILL, Result.CONFLICT, target.slot_id, code="changed",
                                   detail="the episode changed while its folder was read"))
        held = await self.session.get(OfficialTarget, (self.drive.account_key, season_id,
                                                       stem_key(target.expected.official_name)))
        if held is not None and held.slot_id != target.slot_id:
            raise _Refuse(Decision(FILL, Result.REFUSED, target.slot_id, code="official_name_taken",
                                   detail="the ledger gives this name to another episode"))
        return await self._fill_inputs(target, member_id, season_id)

    async def _keep_scope(self, op_id: int, scope: FillScope) -> bool:
        """In the turn that opens the op: the Season folder this fill
        approved, which the executor reads again before each of its writes."""
        kept = await self.session.execute(
            update(LedgerOp).where(LedgerOp.id == op_id, LedgerOp.season_scope.is_(None))
            .values(season_scope=scope.text()).execution_options(synchronize_session=False))
        return kept.rowcount == 1

    def _planned(self, target: _Target, fresh: Audit, fingerprint: str, season: _Season,
                 gathered: Planned) -> tuple[OpPlan, Planned, FillScope]:
        """The fresh read judged, then the plan: the official name free of any
        video or unknown file of its stem and of the very name, no other
        video of the episode beside it, and no subtitle of the official
        stem, which a player would show with the new video though it is
        another version's (only named; never claimed, moved or deleted).
        Also the scope the op keeps: the folder by its ID at its path."""

        def stop(result: Result, code: str, detail: str) -> _Refuse:
            return _Refuse(Decision(FILL, result, target.slot_id, code=code, detail=detail))

        if fresh.reason in UNREAD_REASONS:
            raise stop(Result.WAITING, fresh.reason.value, "the Season folder cannot be read in full now")
        if fresh.reason is not AuditReason.NO_FILE and fresh.reason not in BINDABLE_REASONS:
            raise stop(Result.REFUSED, fresh.reason.value, "the Season folder is not where the rules put it")
        if fresh.reason is not AuditReason.NO_FILE or fresh.fingerprint != fingerprint:
            raise stop(Result.CONFLICT, "listing_changed",
                       "the Season folder is not what the page showed; read it again")
        slot_target = SlotTarget(target.slot_id, target.expected.official_name, fresh.season_folder_id, "")
        plan = plan_fill(slot_target, gathered.files["video"])
        if isinstance(plan, Refused):
            raise stop(Result.REFUSED, plan.reason, plan.detail)
        name = next(s.to_name for s in plan.steps if s.to_placement is Placement.OFFICIAL)
        blocked = fill_blocks(target.expected, season.files, name=name)
        if blocked is not None:
            block, held = blocked
            names = [f.name for f in held]
            if block is FillBlock.NAME_TAKEN:
                raise stop(Result.CONFLICT, block.value, f"{names!r} hold the official name")
            if block is FillBlock.OTHER_VIDEO:
                raise stop(Result.REFUSED, block.value,
                           f"the Season folder holds {names!r} of this episode; the owner decides first")
            raise stop(Result.REFUSED, block.value,
                       f"the Season folder holds the subtitles {names!r} of the official name, which a player "
                       "would show with the new video; they were left alone: remove or rename them in PikPak, "
                       "then look again")
        scope = FillScope(self.drive.account_key, fresh.season_path or "", fresh.season_folder_id or "",
                          target.slot_id, name)
        return plan, Planned(files=gathered.files, positions=gathered.positions,
                             season_id=fresh.season_folder_id, official_name=gathered.official_name), scope

async def binding_views(
    session: AsyncSession,
    actives: Iterable[tuple[int, SlotMember, Optional[CloudFile]]],
) -> dict[int, dict[str, Any]]:
    """For each ``(slot_id, official member, its file)`` that needs binding:
    what is on record and the last audit. Reads only the database, in one
    batched query."""
    unbound = [(slot_id, member, file, kind) for slot_id, member, file in actives
               if (kind := unbound_kind(member, file)) is not None]
    rows: dict[int, LegacyBindCandidate] = {
        row.slot_member_id: row
        for row in await LedgerRepository(session).candidates([member.id for _, member, _, _ in unbound])
    }
    views = {}
    for slot_id, member, file, kind in unbound:
        row = rows.get(member.id)
        audit = None if row is None else Audit.read(row.evidence_note)
        views[slot_id] = {
            "member_id": member.id, "kind": kind,
            "recorded_file_id": file.file_id if kind == "legacy_account" else member.cloud_file_id,
            "recorded_size": member.file_size,
            "audit": None if audit is None else {**audit.json(), "audited_at": row.audited_at.isoformat()},
        }
    return views


async def old_subtitle_views(
    session: AsyncSession,
    bound: Iterable[tuple[int, SlotMember, bool]],
) -> dict[int, dict[str, Any]]:
    """For each ``(slot_id, member bound to an old video the owner
    confirmed, whether it is the official one)``: the subtitles under the
    episode's official name that the confirmed audit read in the Season
    folder and the ledger never took. Only what that read showed, from the
    database: the folder may hold others now, or none. They are never
    claimed, moved or deleted: a swap leaves them beside the new video,
    where a player may pick one, and one of the new release's name stops
    ``name_taken``."""
    bound = list(bound)
    rows: dict[int, LegacyBindCandidate] = {
        row.slot_member_id: row
        for row in await LedgerRepository(session).candidates([member.id for _, member, _ in bound])
        if AuditState(row.audit_state) is AuditState.CONFIRMED
    }
    views: dict[int, dict[str, Any]] = {}
    for slot_id, member, official in bound:
        row = rows.get(member.id)
        audit = None if row is None else Audit.read(row.evidence_note)
        subtitles = [] if audit is None else [r for r in audit.related if r.why == Why.SUBTITLE.value]
        if subtitles:
            views[slot_id] = {
                "official": official, "season_path": audit.season_path, "audited_at": row.audited_at.isoformat(),
                "files": [{"file_id": r.file_id, "name": r.name, "size": r.size} for r in subtitles],
            }
    return views
