"""A card edit of a show's title, season, year or offset with the file
ledger (PikPak): one RELOCATE op moves the show's placed files, by file ID,
to the Season folder and names the edit gives them, and the turn that
commits the op flips the rule, the series and the episode slots' keys at
once (``domain/relocate.py``, ``docs/agents/series-and-season.md``).

Until that turn every reader (the version center, the season scope of an
old video the owner bound, the card's counts) sees the show as it was; from
it, as the edit made it. A rollback never changed the rule, so it only puts
the slots' official names and targets back.

From the turn that opens the op to the one that ends it, the show has its old
identity (its row) and the new one (the op's ``relocation``): an edit of
another show to either is refused, and a feed item of either finds this show
(``SeriesRepository.get_by_fallback``)."""

from __future__ import annotations

import logging
import posixpath
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import delete, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, outside_queue, serialized
from module.domain.inbox_paths import clean_cloud_path
from module.domain.ledger_plan import LedgerFile, Refused
from module.domain.ledger_states import (
    AuditState,
    CloudOrigin,
    FileKind,
    MemberDisposition,
    OpKind,
    OpState,
    Placement,
    Seen,
    StepState,
    TargetState,
)
from module.domain.legacy_binding import Audit
from module.domain.media_types import stem_key
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import (
    CloudFile,
    DownloadAttempt,
    LedgerOp,
    LedgerStep,
    LegacyBindCandidate,
    OfficialTarget,
)
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.domain.relocate import (
    Block,
    Destination,
    Place,
    Relocation,
    SlotFacts,
    SlotMove,
    plan_relocate,
    relocate_blocks,
    shift_key,
    slot_name,
)
from module.domain.value_objects import ResponseModel, folder_below, gen_root_path
from module.repositories.bangumi import BangumiPatch, BangumiRepository, SeriesPatch
from module.repositories.ledger import LedgerRepository, LedgerWriteLost
from module.repositories.series import SeriesRepository, identity_with
from module.services.downloader.cloud_drive import CloudDrive, DriveError
from module.services.empty_folder import EMPTY_TWICE, gap_over, look
from module.services.legacy_scope import folder_chain

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def open_relocations(session: AsyncSession) -> dict[int, tuple[LedgerOp, Relocation]]:
    """Each unfinished RELOCATE op by the series it moves; none without the
    file ledger, which alone opens a RELOCATE."""
    from module.conf import settings
    from module.services.ledger_runtime import ledger_enabled

    return await SeriesRepository(session).moving() if ledger_enabled(settings) else {}


async def relocating_series(session: AsyncSession) -> frozenset[int]:
    """The series an unfinished RELOCATE op moves: the tidy leaves their new
    downloads in the inbox, and a delete, a disable with files, a merge or
    an undo of their cards waits."""
    return frozenset(await open_relocations(session))


async def relocating_cards_of(session: AsyncSession, card_ids: Sequence[int]) -> list[int]:
    """Inside a queue turn: those of ``card_ids`` whose show an unfinished
    RELOCATE moves."""
    moving = await relocating_series(session)
    if not moving or not card_ids:
        return []
    rows = await session.execute(select(Bangumi.id).where(Bangumi.id.in_(list(card_ids)),
                                                          Bangumi.series_id.in_(moving)))
    return sorted(rows.scalars())


def relocating_refusal(card_ids: Sequence[int]) -> ResponseModel:
    """409: a delete (of the card, its feed with files, or an unsubscribe
    that drops the card), a disable with files, a merge or an undo would
    take episode slots or files an unfinished RELOCATE holds."""
    ids = ", ".join(map(str, card_ids))
    return ResponseModel(
        status=False, status_code=409, error_type="relocating",
        msg_en=f"The files of card {ids} are being moved to a new folder; delete, disable with files, merge "
               "or undo it once the move finishes or is rolled back (Needs you).",
        msg_zh=f"卡片 {ids} 的文件正在搬移到新的文件夹，搬完或还原之后才能删除、连同文件停用、合并或撤销合并。")


async def _rekey(session: AsyncSession, moves: tuple[SlotMove, ...], season: int, *, to: bool) -> None:
    """Each slot's season, key and official name, in two writes so a shift
    inside one season never meets ``(series, season, key)`` half done."""
    for move in moves:
        await session.execute(update(EpisodeSlot).where(EpisodeSlot.id == move.slot_id)
                              .values(episode_key=f"~{move.slot_id}")
                              .execution_options(synchronize_session=False))
    for move in moves:
        await session.execute(
            update(EpisodeSlot).where(EpisodeSlot.id == move.slot_id)
            .values(season=season, episode_key=move.to_key if to else move.from_key,
                    official_name=move.to_name if to else move.from_name, version=EpisodeSlot.version + 1)
            .execution_options(synchronize_session=False))


async def _targets(session: AsyncSession, account_key: str, rel: Relocation, *, to: bool) -> None:
    """Each slot that had an official video holds its name as ``current`` in
    the Season folder it plays from, and no other name."""
    repo = LedgerRepository(session)
    folder = (rel.dst if to else rel.src).season_folder_id
    for move in rel.slots:
        key = stem_key(move.to_name if to else move.from_name)
        if to and move.had_official and await repo.settle_official_target(account_key, folder, key, move.slot_id):
            continue
        await session.execute(delete(OfficialTarget).where(OfficialTarget.slot_id == move.slot_id)
                              .execution_options(synchronize_session=False))
        if move.had_official:
            session.add(OfficialTarget(account_key=account_key, season_folder_id=folder, stem_key=key,
                                       slot_id=move.slot_id, state=TargetState.CURRENT))
    await session.flush()


async def commit_relocation(session: AsyncSession, op: LedgerOp, rel: Relocation) -> None:
    """Inside the turn that commits the op (it is ``committed`` already):
    the slots take their new keys and names, the series and the card the
    edit, and every record that names the old Season folder the new one.
    Each write is derived from ``rel``, so a rerun writes the same. An op
    opened before its new identity was held for it may find it another
    show's: that write can never be made, so the op stops for the owner, who
    rolls it back."""
    series = await session.get_one(Series, rel.series_id, populate_existing=True)
    holder = await SeriesRepository(session).identity_holder(series, rel.dst.title, rel.dst.season)
    if holder is not None:
        raise LedgerWriteLost(f"series {holder.id} already is {rel.dst.title!r} season {rel.dst.season}")
    normalized, season, cour = identity_with(series, rel.dst.title, rel.dst.season)
    await _rekey(session, rel.slots, rel.dst.season, to=True)
    await _targets(session, op.account_key, rel, to=True)
    series_values = {"canonical_title": rel.dst.title, "normalized_title": normalized, "season": season,
                     "cour_part": cour, "year": rel.dst.year, "root_path": rel.dst.root_path}
    await session.execute(update(Series).where(Series.id == rel.series_id).values(**series_values)
                          .execution_options(synchronize_session=False))
    await session.execute(update(Bangumi).where(Bangumi.id == rel.bangumi_id).values(offset=rel.dst.offset)
                          .execution_options(synchronize_session=False))
    if rel.clears_path_override:
        await BangumiRepository(session).clear_path_overrides(rel.series_id)
        await _downloads_name(session, rel)
    await _confirmed_scopes(session, rel)
    cleanup = "pending" if rel.moves_folder else "same_folder"
    await session.execute(update(LedgerOp).where(LedgerOp.id == op.id)
                          .values(relocation=rel.with_cleanup(cleanup).text())
                          .execution_options(synchronize_session=False))
    logger.info("[relocate] op %s: series %s now plays from %s", op.id, rel.series_id, rel.dst.season_path)


async def _downloads_name(session: AsyncSession, rel: Relocation) -> None:
    """Every download of the show that names a folder names the new one, as
    ``Bangumi.save_path`` spells it: its files were all in one folder, or the
    edit would have been refused. The old name is not compared: a row spells
    it as the settings do, ``rel`` from the root."""
    cards = select(Bangumi.id).where(Bangumi.series_id == rel.series_id)
    await session.execute(
        update(Torrent).where(Torrent.bangumi_id.in_(cards), Torrent.pikpak_cloud_path.is_not(None))
        .values(pikpak_cloud_path=f"{rel.dst.root_path}/Season {rel.dst.season}")
        .execution_options(synchronize_session=False))


async def _confirmed_scopes(session: AsyncSession, rel: Relocation) -> None:
    """The owner's confirm of each old video of the show approved the old
    Season folder; the op read every one of them back in the new folder by
    its ID, on the owner's own edit, so their scope is now the new folder."""
    slot_ids = [m.slot_id for m in rel.slots]
    rows = (await session.execute(
        select(LegacyBindCandidate)
        .join(SlotMember, SlotMember.id == LegacyBindCandidate.slot_member_id)
        .join(CloudFile, CloudFile.id == SlotMember.file_ref)
        .where(SlotMember.slot_id.in_(slot_ids), CloudFile.origin == CloudOrigin.OWNER_CONFIRMED,
               LegacyBindCandidate.audit_state == AuditState.CONFIRMED))).scalars().all()
    for row in rows:
        audit = Audit.read(row.evidence_note)
        if audit is None or audit.season_folder_id != rel.src.season_folder_id:
            continue
        row.evidence_note = replace(audit, season_folder_id=rel.dst.season_folder_id,
                                    season_path=rel.dst.season_path).text()
    await session.flush()


async def restore_relocation(session: AsyncSession, op: LedgerOp, rel: Relocation) -> None:
    """Inside the turn that ends the op ``rolled_back``: every file is back
    under its old name in the old folder and the rule never changed, so the
    slots get their old official names and targets back."""
    for move in rel.slots:
        await session.execute(update(EpisodeSlot).where(EpisodeSlot.id == move.slot_id)
                              .values(official_name=move.from_name, version=EpisodeSlot.version + 1)
                              .execution_options(synchronize_session=False))
    await _targets(session, op.account_key, rel, to=False)
    logger.info("[relocate] op %s rolled back: series %s stays in %s", op.id, rel.series_id,
                rel.src.season_path)


def _place_json(place: Place) -> dict[str, Any]:
    return {"title": place.title, "season": place.season, "year": place.year, "offset": place.offset,
            "path": place.season_path}


def progress(op: LedgerOp, rel: Relocation, steps: Sequence[LedgerStep]) -> dict[str, Any]:
    """What the card and Needs you show of a RELOCATE: how many of its moves
    are done, where from and where to, and the old folder's cleanup."""
    originals = [s for s in steps if s.compensates is None]
    return {
        "op_id": op.id, "state": OpState(op.state).value, "error_code": op.error_code,
        "done": sum(StepState(s.state) is StepState.VERIFIED for s in originals), "total": len(originals),
        "from": _place_json(rel.src), "to": _place_json(rel.dst), "cleanup": rel.cleanup,
    }


async def relocating_cards(session: AsyncSession) -> dict[int, dict[str, Any]]:
    """Each card whose show an unfinished RELOCATE moves, with its progress."""
    found: dict[int, dict[str, Any]] = {}
    for series_id, (op, rel) in (await open_relocations(session)).items():
        steps = list((await session.execute(
            select(LedgerStep).where(LedgerStep.op_id == op.id).order_by(LedgerStep.seq))).scalars())
        view = progress(op, rel, steps)
        cards = (await session.execute(select(Bangumi.id).where(Bangumi.series_id == series_id))).scalars()
        for card in cards:
            found[card] = view
    return found


# Starting a relocate: the card edit

VERSIONS_FOLDER = ".versions"
_LOCATION_SERIES = {"canonical_title", "season", "year", "root_path"}


@dataclass(frozen=True)
class Edit:
    """Where the card edit puts the show."""

    title: str
    season: int
    year: Optional[int]
    offset: int
    moves_location: bool
    """The title, season or year changes (a new Season folder)."""


@dataclass(frozen=True)
class _Survey:
    """What one queue turn read of the show."""

    versions: tuple[int, int]
    moves: tuple[SlotMove, ...]
    files: tuple[LedgerFile, ...]
    file_ids: dict[int, str]
    positions: dict[int, tuple[Optional[str], Optional[str]]]
    src: Optional[Place]
    dst_root: str
    dst_season_path: str


def _refusal(code: str, status: int, en: str, zh: str, **data: Any) -> ResponseModel:
    return ResponseModel(status=False, status_code=status, msg_en=en, msg_zh=zh, error_type=code,
                         data=data or None)


def _blocked(blocks: list[Block]) -> ResponseModel:
    first = blocks[0]
    en = "; ".join(b.detail for b in blocks)
    return _refusal(first.code, first.status, en[:1].upper() + en[1:] + ". Nothing was saved.",
                    "；".join(b.detail_zh for b in blocks) + "。本次修改未保存。",
                    blocks=[b.code for b in blocks])


def _changed() -> ResponseModel:
    return _refusal("version_conflict", 409,
                    "This bangumi was changed elsewhere while its files were read; nothing was saved. "
                    "Reload the page and edit again.",
                    "读取文件时该番剧已在别处被修改，未保存任何修改，请重新加载页面后再编辑。")


class RelocateService:
    """Starts the RELOCATE of one card's show (``update_rule`` with PikPak)."""

    def __init__(self, session: AsyncSession, drive: CloudDrive, *, library_path: str):
        self.session = session
        self.drive = drive
        self.library_path = library_path

    async def start(self, row: Bangumi, edit: Edit, columns: dict, series_fields: dict) -> ResponseModel:
        """Inside the caller's queue turn, which holds the downloader lane:
        refuse (409, 422) with nothing written, save only the database when
        no file of the show is in the library (200, the slots re-keyed in
        the same turn), or make the new Season folder, then open the op in
        a second turn and answer 202. The tick runs it."""
        survey = await self._survey(row, edit)
        if isinstance(survey, ResponseModel):
            await self.session.commit()
            return survey
        if not survey.files:
            return await self._database_only(row, edit, survey, columns, series_fields)
        await self.session.commit()
        try:
            async with outside_queue(self.session):
                dst = await self._destination(edit, survey)
        except (DriveError, TimeoutError) as e:
            logger.warning("[relocate] bangumi %s: the new folder could not be made or read: %s", row.id, e)
            return _refusal("drive_error", 502,
                            f"PikPak could not be read or written now ({e}); nothing was saved and no file was "
                            "moved. An empty new Season folder may be left in PikPak; the next Apply uses it. "
                            "Apply again.",
                            "云端暂时无法读写，修改未保存，也没有搬动任何文件。云端可能留下一个新的空文件夹，"
                            "再次保存时会用到它。请再保存一次。")
        if isinstance(dst, ResponseModel):
            return dst
        return await self._open(row, edit, survey, dst, columns, series_fields)

    async def _survey(self, row: Bangumi, edit: Edit) -> _Survey | ResponseModel:
        """Inside a turn, reading only the database."""
        series = row.series
        open_ops = await open_relocations(self.session)
        if series.id in open_ops:
            op_id = open_ops[series.id][0].id
            return _refusal("relocating", 409,
                            f"The files of {row.title} are being moved (op #{op_id}); its title, season, year and "
                            "offset change again only once that finishes or is rolled back.",
                            f"这部番的文件正在搬移（op #{op_id}），完成或还原之前不能再改标题、季度、年份或偏移。",
                            op_id=op_id)
        slots = list((await self.session.execute(
            select(EpisodeSlot).where(EpisodeSlot.series_id == series.id).order_by(EpisodeSlot.id)
            .execution_options(populate_existing=True))).scalars())
        slot_ids = [s.id for s in slots]
        members = list((await self.session.execute(
            select(SlotMember).where(SlotMember.slot_id.in_(slot_ids)))).scalars()) if slot_ids else []
        files = list((await self.session.execute(
            select(CloudFile).where(CloudFile.slot_id.in_(slot_ids),
                                    CloudFile.placement.in_([Placement.OFFICIAL, Placement.SHELF]))
            .order_by(CloudFile.id).execution_options(populate_existing=True))).scalars()) if slot_ids else []
        refs = {f.id: f for f in files}
        facts = []
        for slot in slots:
            active = next((m for m in members if m.id == slot.active_member_id), None)
            unbound = None
            if active is not None:
                own = refs.get(active.file_ref) or await self._file(active.file_ref)
                if own is None:
                    unbound = "no_file_id"
                elif own.account_key != self.drive.account_key:
                    unbound = "legacy_account"
            loose = sum(1 for m in members if m.slot_id == slot.id and m.id != slot.active_member_id
                        and m.file_ref is None and m.cloud_file_id is not None
                        and MemberDisposition(m.disposition) not in (MemberDisposition.REJECTED,
                                                                     MemberDisposition.RETIRED))
            facts.append(SlotFacts(slot.id, slot.season, slot.episode_key, slot.op_id, unbound, loose))
        delta = edit.offset - (row.offset or 0)
        blocks = relocate_blocks(
            facts, series_season=series.season, delta=delta, unaccounted=await self._unaccounted(series.id),
            offset_shared=delta != 0 and await self._shared(row),
            foreign_files=[f.file_id for f in files if f.account_key != self.drive.account_key])
        if blocks:
            return _blocked(blocks)
        dst_root = series.root_path
        if edit.title != series.canonical_title or edit.year != series.year:
            dst_root = gen_root_path(self.library_path, edit.title, edit.year)
        if edit.moves_location:
            repo = SeriesRepository(self.session)
            holder = await repo.identity_holder(series, edit.title, edit.season)
            if holder is not None:
                return _refusal(
                    "identity_taken", 409,
                    f"Another show (now saved to {holder.root_path}) already has the title {edit.title} and season "
                    f"{edit.season}, or is being moved to them, so {row.title} was not saved. Pick another title "
                    "or season.",
                    f"另一部番剧（目前保存在 {holder.root_path}）已经使用标题 {edit.title} 和第 {edit.season} 季，"
                    f"或正在改成它们，因此 {row.title} 的修改未保存。请换一个标题或季度。")
            if await repo.holds_folder(dst_root, edit.season, other_than=series.id):
                return self._folder_taken(row, f"{dst_root}/Season {edit.season}")
            dst_season_path = clean_cloud_path(f"{dst_root}/Season {edit.season}")
        else:
            dst_season_path = clean_cloud_path(row.save_path)
        currents = set((await self.session.execute(
            select(OfficialTarget.slot_id).where(OfficialTarget.slot_id.in_(slot_ids),
                                                 OfficialTarget.state == TargetState.CURRENT))).scalars()
                       ) if slot_ids else set()
        moves = tuple(SlotMove(slot.id, slot.episode_key, shift_key(slot.episode_key, delta), slot.official_name,
                               slot_name(edit.title, edit.season, shift_key(slot.episode_key, delta)),
                               slot.id in currents) for slot in slots)
        src = None
        if files:
            folders = {f.seen_parent_id for f in files if Placement(f.placement) is Placement.OFFICIAL}
            shelves = {f.seen_parent_id for f in files if Placement(f.placement) is Placement.SHELF}
            if len(folders) > 1 or len(shelves) > 1 or None in folders | shelves:
                return _refusal("season_folders_disagree", 422,
                                f"The files of {row.title} sit in more than one folder ({sorted(map(str, folders))}); "
                                "nothing was saved.",
                                "这部番的文件分散在多个文件夹，本次修改未保存。")
            if not folders:
                return _refusal("season_folder_unknown", 422,
                                f"{row.title} has versions on the shelf but no official video, so its Season "
                                "folder is not known; nothing was saved.",
                                "这部番只有 .versions 里的版本、没有正式文件，无法确定季度文件夹，本次修改未保存。")
            src = Place(series.canonical_title or row.title, series.season, series.year, row.offset or 0,
                        series.root_path, clean_cloud_path(row.save_path), folders.pop(), next(iter(shelves), None))
        ledger_files = tuple(LedgerFile(
            f.id, FileKind(f.kind), Placement(f.placement), f.seen_name or posixpath.basename(f.source_rel_path or ""),
            slot_id=f.slot_id, attempt_id=f.attempt_id, mime_type=f.mime_type, size=f.size) for f in files)
        return _Survey((row.version, series.version), moves, ledger_files, {f.id: f.file_id for f in files},
                       {f.id: (f.seen_parent_id, f.seen_name) for f in files}, src, dst_root, dst_season_path)

    async def _file(self, ref: Optional[int]) -> Optional[CloudFile]:
        return None if ref is None else await self.session.get(CloudFile, ref, populate_existing=True)

    async def _unaccounted(self, series_id: int) -> list[str]:
        """Downloads of the show that are done and the ledger holds no file
        of: no member of any slot, no attempt of this account."""
        cards = select(Bangumi.id).where(Bangumi.series_id == series_id)
        members = select(SlotMember.torrent_id).where(SlotMember.torrent_id.is_not(None))
        attempts = select(DownloadAttempt.torrent_id).where(
            DownloadAttempt.account_key == self.drive.account_key, DownloadAttempt.torrent_id.is_not(None))
        rows = await self.session.execute(
            select(Torrent.name).where(Torrent.bangumi_id.in_(cards), Torrent.downloaded.is_(True),
                                       Torrent.state != TorrentState.EXCLUDED, Torrent.id.not_in(members),
                                       Torrent.id.not_in(attempts)).order_by(Torrent.id))
        return [name or "" for name in rows.scalars()]

    async def _shared(self, row: Bangumi) -> bool:
        """Another card of the show has downloads (sent, placed or under
        way): the slots, and so the offset that keys them, are every card's."""
        others = select(Torrent.id).where(Torrent.bangumi_id.in_(
            select(Bangumi.id).where(Bangumi.series_id == row.series_id, Bangumi.id != row.id)))
        found = await self.session.scalar(select(or_(
            exists().where(Torrent.id.in_(others), Torrent.downloaded.is_(True)),
            exists().where(SlotMember.torrent_id.in_(others)),
            exists().where(DownloadAttempt.torrent_id.in_(others)))))
        return bool(found)

    @staticmethod
    def _folder_taken(row: Bangumi, folder: str) -> ResponseModel:
        return _refusal("folder_taken", 409,
                        f"Another show already saves to {folder}, so {row.title} was not saved. "
                        "Pick another title, year or season.",
                        f"{folder} 已属于另一部番剧，因此 {row.title} 的修改未保存。请换一个标题、年份或季度。")

    async def _database_only(self, row: Bangumi, edit: Edit, survey: _Survey, columns: dict,
                             series_fields: dict) -> ResponseModel:
        """No file of the show is in the library: the rule, the series and
        the slots' keys and names change in this turn, nothing in the cloud."""
        fields = dict(series_fields)
        if "canonical_title" in fields:
            fields["normalized_title"], _, fields["cour_part"] = identity_with(row.series, edit.title, edit.season)
        if {"canonical_title", "year"} & set(fields) and survey.dst_root != row.series.root_path:
            fields["root_path"] = survey.dst_root
        cards = BangumiRepository(self.session)
        if not await cards.update_if_unchanged(row, BangumiPatch(**columns), SeriesPatch(**fields)):
            await self.session.commit()
            return _changed()
        if edit.moves_location:
            await cards.clear_path_overrides(row.series_id)
        await _rekey(self.session, survey.moves, edit.season, to=True)
        await self.session.commit()
        return ResponseModel(status=True, status_code=200, msg_en=f"Update rule for {edit.title}",
                             msg_zh=f"更新 {edit.title} 规则")

    async def _destination(self, edit: Edit, survey: _Survey) -> Destination | ResponseModel:
        """Out of the queue, in the lane: the Season folder the files go to
        (made when the edit names a new one) and its ``.versions/`` with the
        names in it that are not the show's own."""
        src = survey.src
        shelved = [f for f in survey.files if f.placement is Placement.SHELF]
        if not edit.moves_location:
            season, versions = src.season_folder_id, src.versions_folder_id
        else:
            season = await self.drive.ensure_folder(survey.dst_season_path)
            versions = (await self.drive.ensure_folder(f"{survey.dst_season_path}/{VERSIONS_FOLDER}")
                        if shelved else None)
        taken: frozenset[str] = frozenset()
        if versions:
            listing = await self.drive.children(versions)
            if not listing.exhaustive:
                raise DriveError(f"{versions} is not listed in full")
            own = set(survey.file_ids.values())
            taken = frozenset(e.name for _, e in listing.entries if e.file_id not in own)
        return Destination(season, versions, taken)

    async def _open(self, row: Bangumi, edit: Edit, survey: _Survey, dst: Destination, columns: dict,
                    series_fields: dict) -> ResponseModel:
        """Back in the queue: the show read again must be the one surveyed;
        then, in this one turn, the op with every step and claim, the new
        names reserved, the old ones let go of, and the other fields saved."""
        from module.services.ledger_executor import (
            LedgerExecutor,
            OpRefused,
            Reservation,
        )

        fresh = await BangumiRepository(self.session).get_by_id(row.id, fresh=True)
        if fresh is None or (fresh.version, fresh.series.version) != survey.versions:
            await self.session.commit()
            return _changed()
        again = await self._survey(fresh, edit)
        if isinstance(again, ResponseModel):
            await self.session.commit()
            return again
        if (again.moves, again.files, again.positions) != (survey.moves, survey.files, survey.positions):
            await self.session.commit()
            return _changed()
        foreign = await self.session.scalar(
            select(OfficialTarget.slot_id).join(EpisodeSlot, EpisodeSlot.id == OfficialTarget.slot_id)
            .where(OfficialTarget.season_folder_id == dst.season_folder_id,
                   EpisodeSlot.series_id != fresh.series_id).limit(1))
        if foreign is not None:
            await self.session.commit()
            return self._folder_taken(fresh, survey.dst_season_path)
        plan = plan_relocate(survey.moves, list(survey.files), dst)
        if isinstance(plan, Refused):
            await self.session.commit()
            return _refusal(plan.reason, 422, f"The files cannot be moved whole: {plan.reason} {plan.detail}. "
                                              "Nothing was saved.",
                            f"无法完整搬移这部番的文件（{plan.reason}），本次修改未保存。")
        src = survey.src
        rel = Relocation(
            fresh.series_id, fresh.id, src,
            Place(edit.title, edit.season, edit.year, edit.offset, survey.dst_root, survey.dst_season_path,
                  dst.season_folder_id, dst.versions_folder_id),
            survey.moves, edit.moves_location)
        others = {k: v for k, v in columns.items() if k != "offset"}
        other_series = {k: v for k, v in series_fields.items() if k not in _LOCATION_SERIES}
        if (others or other_series) and not await BangumiRepository(self.session).update_if_unchanged(
                fresh, BangumiPatch(**others), SeriesPatch(**other_series)):
            await self.session.rollback()
            return _changed()

        async def keep(repo: LedgerRepository, op_id: int) -> bool:
            moved = await self.session.execute(update(LedgerOp).where(LedgerOp.id == op_id)
                                               .values(relocation=rel.text())
                                               .execution_options(synchronize_session=False))
            return moved.rowcount == 1

        await self.session.execute(delete(OfficialTarget).where(OfficialTarget.slot_id.in_(
            [m.slot_id for m in survey.moves])).execution_options(synchronize_session=False))
        executor = LedgerExecutor(self.session, self.drive, library_path=self.library_path)
        reservations = [Reservation(dst.season_folder_id, m.to_name, m.slot_id) for m in survey.moves
                        if m.had_official]
        try:
            op_id = await executor.open_op_in_turn(plan, positions=survey.positions, reservations=reservations,
                                                   prepare=keep)
        except OpRefused as refused:
            await self.session.rollback()
            return _refusal("op_in_flight", 409, f"An operation holds an episode or a file of {row.title} "
                                                 f"({refused}); nothing was saved.",
                            "这部番有集数或文件被其他操作占用，本次修改未保存。")
        await self.session.commit()
        logger.info("[relocate] bangumi %s: op %s moves %d files to %s", row.id, op_id, len(survey.files),
                    survey.dst_season_path)
        steps = len(plan.steps)
        return ResponseModel(
            status=True, status_code=202,
            msg_en=f"Moving {len(survey.files)} files of {edit.title} to {survey.dst_season_path} in the "
                   "background; new episodes of the show wait in the inbox until it is done.",
            msg_zh=f"已开始在后台把 {edit.title} 的 {len(survey.files)} 个文件依序搬到 {survey.dst_season_path}；"
                   "搬完之前这部番的新集数会先留在收件匣。",
            data={"relocating": {"op_id": op_id, "state": OpState.PLANNED.value, "error_code": None, "done": 0,
                                 "total": steps, "from": _place_json(rel.src), "to": _place_json(rel.dst),
                                 "cleanup": None}})



# After the commit: the old Season folder

CLEANUP_PER_TICK = 5
"""Old Season folders ``clean_old_folders`` looks at in one ledger tick."""
TRASH_SENT = "pending:trash_sent"
"""The old Season folder's trash was sent, or is about to be: only read it."""
TRASH_NOT_TAKEN = "pending:trash_not_taken"
"""It read live on a later pass: it is looked at from the start."""
SHOW_FOLDER = "pending:show_folder"
"""The old Season folder reads trashed; the old show folder is next."""
SHOW_TRASH_SENT = "pending:show_trash_sent"
"""``TRASH_SENT`` of the old show folder."""
_REACHED = frozenset({TRASH_SENT, SHOW_FOLDER, SHOW_TRASH_SENT})
"""How far a cleanup got: a pass that could tell nothing leaves it there."""


async def clean_old_folders(session: AsyncSession, drive: CloudDrive, *, library_path: str,
                            limit: int = CLEANUP_PER_TICK, now_fn: Callable[[], datetime] = _now) -> None:
    """The last step of the ledger tick: the Season folder each committed
    RELOCATE of this account left behind goes to PikPak's trash once it is
    empty by the rule an inbox folder goes by (``services/empty_folder.py``:
    found so twice, a day apart, ``pending:empty_once`` between) and the
    ledger does not use it, then a read shows it trashed or gone
    (``trashed``). A file in it (the owner's old
    subtitle) keeps it for good (``kept:not_empty (...)``); a walk that is
    not full or a read that fails looks again next tick (``pending:...``).
    A folder that no longer reads at its old path (moved or renamed, by its
    ID up its chain) is the owner's now and kept (``kept:moved``). Once
    ``pending:trash_sent`` is written only reads follow, and one that cannot
    tell (not visible, a drive error) keeps that state. A pass that reads the
    folder live starts over with the two looks: the trash was not taken, and
    a day is longer than one without an answer is on its way. When the title or the year changed, the old show folder then goes
    the same way by its own ID, its own states (``pending:show_...``) and its
    own day, and the end tells both: ``trashed (old show folder trashed)``."""
    now = now_fn()
    async with serialized(session):
        rows = (await session.execute(
            select(LedgerOp).where(LedgerOp.kind == OpKind.RELOCATE, LedgerOp.state == OpState.COMMITTED,
                                   LedgerOp.account_key == drive.account_key)
            .order_by(LedgerOp.id))).scalars().all()
        due = [(op.id, rel) for op in rows if (rel := Relocation.read(op.relocation)) is not None
               and rel.cleanup is not None and rel.cleanup.startswith("pending")
               and (rel.empty_at is None or gap_over(datetime.fromisoformat(rel.empty_at), now))][:limit]
        await session.commit()
    library = clean_cloud_path(library_path)
    for op_id, rel in due:
        cleanup = _Cleanup(session, drive, library, op_id, rel, now)
        async with downloader_lane():
            try:
                outcome = await cleanup.run()
            except DriveError as e:
                outcome = f"pending:drive_error ({e})"
            if not outcome.startswith("pending") or cleanup.rel.cleanup not in _REACHED:
                await cleanup.note(outcome)
        logger.info("[relocate] op %s: the old folder %s: %s", op_id, rel.src.season_path, cleanup.rel.cleanup)


class _Cleanup:
    """The cleanup after one RELOCATE, in the downloader lane. ``rel`` is the
    op's relocation as it is stored: each state is written before the call it
    allows, so a pass after a crash goes on from there."""

    def __init__(self, session: AsyncSession, drive: CloudDrive, library: str, op_id: int, rel: Relocation,
                 now: datetime):
        self.session = session
        self.drive = drive
        self.library = library
        self.op_id = op_id
        self.rel = rel
        self.now = now

    async def note(self, cleanup: str, **values: Any) -> None:
        self.rel = replace(self.rel, cleanup=cleanup, **values)
        async with serialized(self.session):
            await self.session.execute(update(LedgerOp).where(LedgerOp.id == self.op_id)
                                       .values(relocation=self.rel.text())
                                       .execution_options(synchronize_session=False))
            await self.session.commit()

    async def run(self) -> str:
        src = self.rel.src
        if self.rel.cleanup not in (SHOW_FOLDER, SHOW_TRASH_SENT):
            season = await self._trash(src.season_folder_id, src.season_path, TRASH_SENT)
            if season != "trashed" or self.rel.show_folder_id is None:
                return season
            await self.note(SHOW_FOLDER, empty_at=None)
        show = await self._trash(self.rel.show_folder_id, src.root_path, SHOW_TRASH_SENT)
        return show if show.startswith("pending") else f"trashed (old show folder {show})"

    async def _trash(self, folder: str, path: str, sent: str) -> str:
        """``trashed`` once ``folder`` reads trashed or gone; else why it is
        kept, or ``pending...``. ``sent`` is noted before its trash is sent;
        a later pass that finds the folder live looks at it afresh."""
        found = await self.drive.stat(folder)
        if found.seen is Seen.NOT_VISIBLE:
            return "pending:not_visible"
        if found.seen in (Seen.TRASHED, Seen.CONFIRMED_GONE):
            return "trashed"
        if self.rel.cleanup == sent:
            await self.note(SHOW_FOLDER if sent == SHOW_TRASH_SENT else TRASH_NOT_TAKEN, empty_at=None)
        async with serialized(self.session):
            used, known = await self._in_ledger(folder)
            await self.session.commit()
        if used:
            return "kept:in_ledger"
        chain = await folder_chain(self.drive, folder)
        if chain is None:
            return "pending:not_visible"
        if chain.broken or not folder_below(self.library, chain.path):
            return "kept:outside_library"
        if not chain.is_at(path):
            return "kept:moved"
        first = None if self.rel.empty_at is None else datetime.fromisoformat(self.rel.empty_at)
        seen = await look(self.drive, folder, known, first_empty_at=first, now=self.now)
        if seen.files:
            shown = ", ".join(seen.files[:3]) + (", ..." if len(seen.files) > 3 else "")
            return f"kept:not_empty ({len(seen.files)} files: {shown})"
        if seen.empty_at is not None:
            await self.note(self.rel.cleanup, empty_at=seen.empty_at.isoformat())
        if seen.reason != EMPTY_TWICE:
            return f"pending:{seen.reason}"
        noted = {}
        if sent == TRASH_SENT and clean_cloud_path(self.rel.src.root_path) != clean_cloud_path(
                self.rel.dst.root_path):
            noted["show_folder_id"] = found.entry.parent_id
        await self.note(sent, **noted)
        await self.drive.trash(folder)
        after = await self.drive.stat(folder)
        return "trashed" if after.seen in (Seen.TRASHED, Seen.CONFIRMED_GONE) else sent

    async def _in_ledger(self, folder: str) -> tuple[bool, list[str]]:
        """Inside a turn: whether the ledger uses the folder (it places a file
        there, holds an official name there, or an unfinished RELOCATE moves a
        show there: the owner may have edited this one back since), and the
        cloud ID of every other file it last read there."""
        placed = CloudFile.placement.in_([Placement.OFFICIAL, Placement.SHELF])
        if folder == self.rel.show_folder_id:
            inside, root = {folder}, self.rel.src.root_path
            moving = await SeriesRepository(self.session).moving()
            used = any(rel.dst.root_path == root for _, rel in moving.values()) or await self.session.scalar(select(
                exists().where(CloudFile.slot_id == EpisodeSlot.id, EpisodeSlot.series_id == Series.id,
                               Series.root_path == root, placed)))
        else:
            inside = {folder, self.rel.src.versions_folder_id} - {None}
            used = await self.session.scalar(select(or_(
                exists().where(CloudFile.seen_parent_id.in_(inside), placed),
                exists().where(OfficialTarget.season_folder_id == folder))))
        known = (await self.session.execute(
            select(CloudFile.file_id).where(CloudFile.seen_parent_id.in_(inside), ~placed)
            .order_by(CloudFile.id))).scalars()
        return bool(used), list(known)
