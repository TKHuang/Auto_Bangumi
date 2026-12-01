from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.models.rss import RSSItem


class RSSRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_id(self, id: int) -> Optional[RSSItem]:
        result = await self.session.get(RSSItem, id)
        return result

    async def get_all(self) -> list[RSSItem]:
        stmt = select(RSSItem)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_enabled(self) -> list[RSSItem]:
        stmt = select(RSSItem).where(RSSItem.enabled == True)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def create(self, data: dict) -> RSSItem:
        rss = RSSItem(**data)
        self.session.add(rss)
        await self.session.flush()
        await self.session.refresh(rss)
        return rss

    async def update(self, id: int, data: dict) -> RSSItem:
        rss = await self.get_by_id(id)
        if not rss:
            raise ValueError(f"RSSItem with id {id} not found")

        for key, value in data.items():
            if hasattr(rss, key) and key not in ["id", "version"]:
                setattr(rss, key, value)

        await self.session.flush()
        await self.session.refresh(rss)
        return rss

    async def update_status(
        self, id: int, status: str, error: Optional[str]
    ) -> RSSItem:
        rss = await self.get_by_id(id)
        if not rss:
            raise ValueError(f"RSSItem with id {id} not found")

        rss.last_status = status
        rss.last_error = error
        rss.last_update = datetime.now(timezone.utc).isoformat()

        await self.session.flush()
        await self.session.refresh(rss)
        return rss

    async def delete(self, id: int) -> None:
        rss = await self.get_by_id(id)
        if not rss:
            raise ValueError(f"RSSItem with id {id} not found")
        
        await self.session.delete(rss)
        await self.session.flush()

    async def get_by_url(self, url: str) -> Optional[RSSItem]:
        stmt = select(RSSItem).where(RSSItem.url == url)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def enable(self, id: int) -> bool:
        rss = await self.get_by_id(id)
        if not rss:
            return False
        rss.enabled = True
        await self.session.flush()
        return True

    async def disable(self, id: int) -> bool:
        rss = await self.get_by_id(id)
        if not rss:
            return False
        rss.enabled = False
        await self.session.flush()
        return True

    async def get_aggregate(self) -> list[RSSItem]:
        stmt = select(RSSItem).where(
            and_(RSSItem.aggregate == True, RSSItem.enabled == True)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def _collect_cascade_bangumi_ids(self, rss: RSSItem) -> list[int]:
        """Resolve bangumi IDs reachable via this RSS, direct and by URL fallback.

        The fallback matches ``rss.url`` exactly against the whole
        ``rss_link`` or one of its comma-separated URLs, so subgroup ``12``
        never picks up ``123`` and a URL that itself contains commas still
        matches.
        """
        from module.domain.models.bangumi import Bangumi

        direct = await self.session.execute(
            select(Bangumi.id).where(Bangumi.rss_id == rss.id)
        )
        ids: list[int] = list(direct.scalars().all())
        candidates = await self.session.execute(
            select(Bangumi.id, Bangumi.rss_link).where(
                and_(
                    Bangumi.rss_id.is_(None),
                    func.instr(Bangumi.rss_link, rss.url) > 0,
                )
            )
        )
        for bangumi_id, rss_link in candidates.all():
            links = {rss_link.strip(), *(link.strip() for link in rss_link.split(","))}
            if rss.url in links:
                ids.append(bangumi_id)
        return ids

    async def cascade_bangumi_ids(self, id: int) -> list[int]:
        """The bangumi ``cascade_delete`` removes with this RSS."""
        rss = await self.get_by_id(id)
        return await self._collect_cascade_bangumi_ids(rss) if rss else []

    async def collect_cascade_hashes(self, id: int, only: Optional[set[int]] = None) -> list[str]:
        """Collect torrent hashes reachable from this RSS for file deletion.

        Includes torrents linked directly by ``rss_id`` and indirectly via
        descendant bangumi rows (both direct and rss_link fallback). EXCLUDED
        sentinel rows are skipped, and so are hashes a bangumi outside this RSS
        also owns: they share one downloader task and its files.
        """
        from module.domain.models.torrent import Torrent, TorrentState
        from module.repositories.torrent import TorrentRepository

        rss = await self.get_by_id(id)
        if not rss:
            return []

        bangumi_ids = await self._collect_cascade_bangumi_ids(rss)
        reach = (Torrent.rss_id == id) | (Torrent.bangumi_id.in_(bangumi_ids))
        if only is not None:
            bangumi_ids = [i for i in bangumi_ids if i in only]
            reach = (
                (Torrent.rss_id == id)
                & (Torrent.bangumi_id.is_(None) | Torrent.bangumi_id.in_(bangumi_ids))
            ) | Torrent.bangumi_id.in_(bangumi_ids)

        hash_stmt = select(Torrent.hash).where(
            and_(
                Torrent.hash.is_not(None),
                Torrent.hash != "",
                Torrent.state != TorrentState.EXCLUDED,
                reach,
            )
        )
        result = await self.session.execute(hash_stmt)
        seen: set[str] = set()
        hashes: list[str] = []
        for raw in result.scalars():
            if raw and raw not in seen:
                seen.add(raw)
                hashes.append(raw)
        shared = await TorrentRepository(self.session).get_hashes_owned_elsewhere(
            hashes, set(bangumi_ids)
        )
        return [h for h in hashes if h not in shared]

    async def cascade_delete(self, id: int, only: Optional[set[int]] = None) -> bool:
        """Delete the feed with its bangumi. With ``only``, a bangumi of the
        feed outside it keeps its row and torrents and only loses the feed."""
        from module.domain.models.bangumi import Bangumi
        from module.domain.models.series import Series
        from module.domain.models.torrent import Torrent

        rss = await self.get_by_id(id)
        if not rss:
            return False

        bangumi_ids = await self._collect_cascade_bangumi_ids(rss)
        if only is not None:
            spared = [i for i in bangumi_ids if i not in only]
            bangumi_ids = [i for i in bangumi_ids if i in only]
            if spared:
                await self.session.execute(
                    update(Bangumi)
                    .where(Bangumi.id.in_(spared), Bangumi.rss_id == id)
                    .values(rss_id=None, version=Bangumi.version + 1)
                    .execution_options(synchronize_session=False)
                )
        await self.session.execute(
            delete(Torrent).where(
                and_(
                    Torrent.rss_id == id,
                    Torrent.bangumi_id.is_(None)
                    | Torrent.bangumi_id.in_(bangumi_ids),
                )
            )
        )
        await self.session.execute(
            update(Torrent).where(Torrent.rss_id == id).values(rss_id=None)
        )

        affected_series_ids: set[int] = set()
        if bangumi_ids:
            series_rows = await self.session.execute(
                select(Bangumi.series_id).where(Bangumi.id.in_(bangumi_ids))
            )
            affected_series_ids = {
                row for row in series_rows.scalars().all() if row is not None
            }
        for bangumi_id in bangumi_ids:
            await self.session.execute(
                delete(Torrent).where(Torrent.bangumi_id == bangumi_id)
            )
            await self.session.execute(
                delete(Bangumi).where(Bangumi.id == bangumi_id)
            )

        # GC any series left without a surviving bangumi — otherwise deleted
        # RSS feeds leave phantom series rows that still own canonical titles
        # and break a "fresh" re-subscription.
        for series_id in affected_series_ids:
            remaining = await self.session.execute(
                select(func.count())
                .select_from(Bangumi)
                .where(Bangumi.series_id == series_id)
            )
            if remaining.scalar_one() == 0:
                await self.session.execute(
                    delete(Series).where(Series.id == series_id)
                )

        await self.session.execute(
            delete(RSSItem).where(RSSItem.id == id)
        )
        await self.session.flush()
        return True

    async def delete_keeping_bangumi(self, id: int) -> list[int]:
        """Delete the feed and keep every bangumi ``cascade_delete`` would
        remove with it: they lose ``rss_id`` and keep their torrents and
        files. Torrent rows of this feed that belong to no bangumi go, the
        others only lose ``rss_id``; queued enrichments go with the feed
        (ON DELETE CASCADE). Returns the kept bangumi ids, or [] when the
        feed does not exist.

        Bangumi linked only through ``rss_link`` already have no ``rss_id``
        and stay as they are."""
        from module.domain.models.bangumi import Bangumi
        from module.domain.models.torrent import Torrent

        rss = await self.get_by_id(id)
        if not rss:
            return []
        kept = await self._collect_cascade_bangumi_ids(rss)
        await self.session.execute(
            update(Bangumi)
            .where(Bangumi.rss_id == id)
            .values(rss_id=None, version=Bangumi.version + 1)
            .execution_options(synchronize_session=False)
        )
        await self.session.execute(
            delete(Torrent).where(Torrent.rss_id == id, Torrent.bangumi_id.is_(None))
        )
        await self.session.execute(
            update(Torrent).where(Torrent.rss_id == id).values(rss_id=None)
        )
        await self.session.execute(delete(RSSItem).where(RSSItem.id == id))
        await self.session.flush()
        return kept

    async def get_by_urls(self, urls: list[str]) -> list[RSSItem]:
        """The feeds whose URL is one of ``urls``, in one query."""
        if not urls:
            return []
        result = await self.session.execute(select(RSSItem).where(RSSItem.url.in_(urls)))
        return list(result.scalars().all())

    async def get_all_aggregate(self) -> list[RSSItem]:
        """Every aggregate feed, enabled or not."""
        result = await self.session.execute(
            select(RSSItem).where(RSSItem.aggregate == True)  # noqa: E712
        )
        return list(result.scalars().all())

    async def set_status(self, id: int, status: str) -> bool:
        rss = await self.get_by_id(id)
        if not rss:
            return False
        rss.last_status = status
        await self.session.flush()
        return True
