"""MikanEpisodeRefRepository - Mikan page scrape cache with health metrics.

upsert() is the single write path. parse_status='ok' and 'owner' clear
last_error. Health queries feed the Dashboard Mikan banner; they count what
Mikan answered, never what the owner named.
"""
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.models.mikan_ref import MikanEpisodeRef
from module.mikan.parser import MikanRef


class MikanEpisodeRefRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(self, info_hash: str) -> Optional[MikanEpisodeRef]:
        return await self.session.get(MikanEpisodeRef, info_hash)

    async def upsert(
        self,
        info_hash: str,
        parse_status: str,
        mikan_bangumi_id: Optional[int] = None,
        mikan_subgroup_id: Optional[int] = None,
        canonical_title: Optional[str] = None,
        poster_url: Optional[str] = None,
        last_error: Optional[str] = None,
    ) -> MikanEpisodeRef:
        """Create or update a cache row and return it as it is now. Increments
        attempt_count each call. One statement, so a fetch that answers after
        the owner named the show (``owner``) never replaces it."""
        written = {
            "parse_status": parse_status,
            "last_error": last_error,
            "fetched_at": datetime.now(timezone.utc),
        }
        if parse_status in ("ok", "owner"):
            written |= {
                "mikan_bangumi_id": mikan_bangumi_id,
                "mikan_subgroup_id": mikan_subgroup_id,
                "canonical_title": canonical_title,
                "poster_url": poster_url,
                "last_error": None,
            }
        await self.session.execute(
            sqlite_insert(MikanEpisodeRef)
            .values(info_hash=info_hash, attempt_count=1, **written)
            .on_conflict_do_update(
                index_elements=["info_hash"],
                set_={**written, "attempt_count": MikanEpisodeRef.attempt_count + 1},
                where=None if parse_status == "owner" else MikanEpisodeRef.parse_status != "owner",
            )
        )
        return (
            await self.session.execute(
                select(MikanEpisodeRef)
                .where(MikanEpisodeRef.info_hash == info_hash)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()

    async def named_by_owner(self, info_hash: str) -> Optional[MikanRef]:
        """The show the owner named for this torrent, as it is in the database now."""
        row = (
            await self.session.execute(
                select(
                    MikanEpisodeRef.mikan_bangumi_id,
                    MikanEpisodeRef.mikan_subgroup_id,
                    MikanEpisodeRef.canonical_title,
                    MikanEpisodeRef.poster_url,
                ).where(MikanEpisodeRef.info_hash == info_hash, MikanEpisodeRef.parse_status == "owner")
            )
        ).one_or_none()
        return None if row is None else MikanRef(*row)

    async def last_success_at(self) -> Optional[datetime]:
        stmt = (
            select(func.max(MikanEpisodeRef.fetched_at))
            .where(MikanEpisodeRef.parse_status == "ok")
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def consecutive_failures(self) -> int:
        """Count failed entries since the most recent success.

        Used for Mikan health 'down' detection (spec §12.2).
        """
        last_ok = await self.last_success_at()
        stmt = select(func.count()).where(MikanEpisodeRef.parse_status == "failed")
        if last_ok is not None:
            stmt = stmt.where(MikanEpisodeRef.fetched_at > last_ok)
        result = await self.session.execute(stmt)
        return int(result.scalar_one())
