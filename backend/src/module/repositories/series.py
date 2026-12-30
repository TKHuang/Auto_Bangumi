"""SeriesRepository - identity resolution and CRUD for the series entity.

Identity lookup order (spec §6.4):
  Tier 1  get_by_mikan_id(mikan_bangumi_id)
  Tier 2  get_by_fallback(normalized_title, season, cour_part)
  Tier 3  find_possible_cross_source_merge(...) surfaces merge candidates

A series without a Mikan id is unique by (normalized_title, season,
cour_part). While a RELOCATE moves its files its row keeps the old identity
and the op's ``relocation`` holds the new one: both are that series' until
the op ends, so its commit and its rollback can always be written.
"""
from typing import Optional

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.ledger_states import FINISHED_OP_STATES, OpKind
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot
from module.domain.models.ledger import DownloadAttempt, LedgerOp
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.domain.relocate import Relocation
from module.domain.text.normalize import normalize_title

Identity = tuple[str, int, Optional[str]]
"""``(normalized_title, season, cour_part)``."""


def identity_with(series: Series, title: str, season: int) -> Identity:
    """The identity ``series`` has once it is called ``title`` in ``season``."""
    if title == series.canonical_title:
        return series.normalized_title, season, series.cour_part
    normalized, cour = normalize_title(title)
    return normalized, season, cour


class SeriesRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_id(self, series_id: int) -> Optional[Series]:
        return await self.session.get(Series, series_id)

    async def get_by_mikan_id(self, mikan_bangumi_id: int) -> Optional[Series]:
        stmt = select(Series).where(Series.mikan_bangumi_id == mikan_bangumi_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def holds_files(self, series_id: int) -> bool:
        """Whether the series may have files in the cloud: an episode slot, a
        download attempt of one of its torrents, or a torrent sent to the
        downloader (an excluded one never was)."""
        cards = select(Bangumi.id).where(Bangumi.series_id == series_id)
        torrents = select(Torrent.id).where(Torrent.bangumi_id.in_(cards))
        found = await self.session.scalar(select(or_(
            exists().where(EpisodeSlot.series_id == series_id),
            exists().where(DownloadAttempt.torrent_id.in_(torrents)),
            exists().where(
                Torrent.bangumi_id.in_(cards),
                Torrent.downloaded.is_(True),
                Torrent.state != TorrentState.EXCLUDED,
            ),
        )))
        return bool(found)

    async def moving(self) -> dict[int, tuple[LedgerOp, Relocation]]:
        """Each unfinished RELOCATE op by the series it moves."""
        ops = (await self.session.execute(
            select(LedgerOp).where(LedgerOp.kind == OpKind.RELOCATE, LedgerOp.state.not_in(FINISHED_OP_STATES))
            .order_by(LedgerOp.id))).scalars()
        found: dict[int, tuple[LedgerOp, Relocation]] = {}
        for op in ops:
            rel = Relocation.read(op.relocation)
            if rel is not None:
                found[rel.series_id] = (op, rel)
        return found

    async def holds_folder(self, root_path: str, season: int, *, other_than: int) -> bool:
        """Whether a series other than ``other_than`` saves to
        ``<root_path>/Season <season>``, or is being moved there."""
        found = await self.session.scalar(select(exists().where(
            Series.root_path == root_path,
            Series.season == season,
            Series.id != other_than,
        )))
        return bool(found) or any(
            (rel.dst.root_path, rel.dst.season) == (root_path, season)
            for series_id, (_, rel) in (await self.moving()).items() if series_id != other_than)

    async def identity_holder(self, series: Series, title: str, season: int) -> Optional[Series]:
        """The other series that has the identity ``series`` would take with
        ``title`` and ``season``, or is being moved to it; always None for a
        series with a Mikan id, which is known by that id alone."""
        if series.mikan_bangumi_id is not None:
            return None
        holder = await self.get_by_fallback(*identity_with(series, title, season))
        return None if holder is None or holder.id == series.id else holder

    async def get_by_fallback(
        self,
        normalized_title: str,
        season: int,
        cour_part: Optional[str],
    ) -> Optional[Series]:
        """Tier 2 lookup — intentionally scoped to non-Mikan series only. A
        series being moved is found by its new identity too.

        The partial UNIQUE index (migration 0006) enforces fallback-key
        uniqueness on ``WHERE mikan_bangumi_id IS NULL`` rows, so Tier 2 must
        mirror that scope. Matching a Mikan-sourced row here would cause
        Tier 3 to spawn a duplicate pending_review series instead of
        returning the authoritative Mikan one (review M-3).
        """
        stmt = select(Series).where(
            and_(
                Series.mikan_bangumi_id.is_(None),
                Series.normalized_title == normalized_title,
                Series.season == season,
                (Series.cour_part.is_(None) if cour_part is None
                 else Series.cour_part == cour_part),
            )
        )
        result = await self.session.execute(stmt)
        found = result.scalar_one_or_none()
        if found is not None:
            return found
        wanted = (normalized_title, season, cour_part)
        for series_id, (_, rel) in (await self.moving()).items():
            series = await self.get_by_id(series_id)
            if (series is not None and series.mikan_bangumi_id is None
                    and identity_with(series, rel.dst.title, rel.dst.season) == wanted):
                return series
        return None

    async def find_possible_cross_source_merge(
        self,
        normalized_title: str,
        season: int,
        cour_part: Optional[str],
    ) -> list[Series]:
        """Return Mikan-sourced series whose fallback key matches the input.

        Used when building a non-Mikan series to surface potential duplicates
        for manual user confirmation (spec §6.4 Tier 3).
        """
        stmt = select(Series).where(
            and_(
                Series.mikan_bangumi_id.is_not(None),
                Series.normalized_title == normalized_title,
                Series.season == season,
                (Series.cour_part.is_(None) if cour_part is None
                 else Series.cour_part == cour_part),
            )
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def find_by_canonical_title(self, title: str) -> Optional[Series]:
        """Case-insensitive lookup by canonical_title. Returns first match or None.

        Ordered by id to make the choice deterministic when duplicates exist
        (which can happen during identity migrations and is otherwise hard to
        debug).
        """
        stmt = (
            select(Series)
            .where(func.lower(Series.canonical_title) == title.lower())
            .order_by(Series.id)
        )
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def create(self, data: dict) -> Series:
        series = Series(**data)
        self.session.add(series)
        await self.session.flush()
        await self.session.refresh(series)
        return series

    async def list_pending_review(self) -> list[Series]:
        stmt = select(Series).where(Series.pending_review == True)  # noqa: E712
        result = await self.session.execute(stmt)
        return list(result.scalars().all())
