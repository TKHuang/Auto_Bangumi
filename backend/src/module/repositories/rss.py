from collections.abc import Collection
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.models.rss import RSSItem
from module.domain.models.torrent import Torrent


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

    async def cascade_torrents(self, ids: Collection[int], bangumi_ids: Collection[int]) -> list[Torrent]:
        """The torrents ``cascade_delete`` of these feeds removes: those of
        the feeds' bangumi (``bangumi_ids``) and those of the feeds that
        belong to no bangumi."""
        result = await self.session.execute(
            select(Torrent).where(
                Torrent.bangumi_id.in_(bangumi_ids)
                | (Torrent.rss_id.in_(ids) & Torrent.bangumi_id.is_(None))
            ).order_by(Torrent.id)
        )
        return list(result.scalars().all())

    async def collect_cascade_hashes(self, id: int) -> list[str]:
        """The hashes a delete of this RSS with its files removes from the
        downloader, not those a bangumi outside it also owns: they share one
        downloader task and its files. The EXCLUDED sentinels name none."""
        from module.repositories.torrent import TorrentRepository

        cards = set(await self.cascade_bangumi_ids(id))
        hashes = list(dict.fromkeys(
            t.hash for t in await self.cascade_torrents([id], cards)
            if t.hash and not TorrentRepository.is_excluded(t)
        ))
        shared = await TorrentRepository(self.session).get_hashes_owned_elsewhere(hashes, cards)
        return [h for h in hashes if h not in shared]

    async def cascade_delete(self, id: int) -> bool:
        """Delete the feed with its bangumi and their torrents."""
        from module.domain.models.bangumi import Bangumi
        from module.domain.models.series import Series

        rss = await self.get_by_id(id)
        if not rss:
            return False

        bangumi_ids = await self._collect_cascade_bangumi_ids(rss)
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
