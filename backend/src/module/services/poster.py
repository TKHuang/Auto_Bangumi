"""Poster service: refresh a bangumi poster from Mikan, then TMDB."""

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import cards_free, serialized
from module.concurrency.seen import NETWORK_TIMEOUT, look, still
from module.conf.config import settings
from module.domain.parser.title_parser import TitleParser
from module.repositories import BangumiRepository, RSSRepository, TorrentRepository
from module.repositories.bangumi import SeriesPatch

if TYPE_CHECKING:
    from module.domain.models import Bangumi  # noqa: F401

logger = logging.getLogger(__name__)

# Poster storage directory
POSTERS_DIR = Path("data/posters")


class PosterService:
    """Service for fetching and caching anime posters."""

    session: AsyncSession
    bangumi_repo: BangumiRepository

    def __init__(self, session: AsyncSession):
        """Initialize poster service.

        Args:
            session: AsyncSession for database operations
        """
        self.session = session
        self.bangumi_repo = BangumiRepository(session)
        self.rss_repo = RSSRepository(session)
        self.torrent_repo = TorrentRepository(session)

    async def fetch_poster(
        self, official_title: str, season: int = 1
    ) -> str | None:
        """Fetch poster URL for an anime from TMDB.

        Implements poster caching:
        - Searches TMDB for the anime
        - Downloads and caches poster image locally
        - Returns relative path to cached poster

        Args:
            official_title: Official anime title to search
            season: Season number (for reference, not used in search)

        Returns:
            Relative path to cached poster (e.g., "posters/abc123.jpg") or None if not found

        Raises:
            httpx.HTTPError: If TMDB API or image download fails
            IOError: If file save fails
        """
        logger.debug(f"Fetching poster for: {official_title} (season {season})")

        # Import here to avoid circular dependencies
        from module.domain.parser.analyser.tmdb_parser import tmdb_parser

        # Query TMDB for anime info
        language = settings.rss_parser.language
        tmdb_info = await asyncio.to_thread(tmdb_parser, official_title, language)

        if not tmdb_info or not tmdb_info.poster_link:
            logger.warning(f"No poster found on TMDB for: {official_title}")
            return None

        logger.debug(f"TMDB found poster: {tmdb_info.poster_link}")
        return tmdb_info.poster_link

    async def refresh_poster(self, bangumi_id: int) -> dict[str, Any]:
        """Refresh poster for a specific bangumi.

        Tries the Mikan episode page of the bangumi's newest torrent first
        (Mikan RSS only), then TMDB. Saves the first poster found.

        Args:
            bangumi_id: ID of bangumi to refresh

        Returns:
            Dictionary with refresh result:
            - success: True if poster was updated
            - poster_link: New poster link or None
            - message: Status message

        Raises:
            ValueError: If bangumi not found
        """
        logger.info(f"Refreshing poster for bangumi_id={bangumi_id}")
        # A save moving this card's files is finished first: the poster is
        # looked up for the card as that save left it.
        await self.session.commit()
        await cards_free([bangumi_id])

        # Get bangumi
        bangumi = await self.bangumi_repo.get_by_id(bangumi_id)
        if not bangumi:
            logger.error(f"Bangumi not found: {bangumi_id}")
            raise ValueError(f"Bangumi not found: {bangumi_id}")

        _title = bangumi.title
        _season = bangumi.season
        # The card and the show the poster is fetched for, as they are now
        # (concurrency/seen.py): a card moved to another show, or a show
        # renamed, while the fetch ran gets no poster from it.
        seen = await look(self.session, cards=[bangumi.id], series=[bangumi.series_id])
        await self.session.commit()
        try:
            async with asyncio.timeout(NETWORK_TIMEOUT):
                poster_link = await self._fetch_mikan_poster(bangumi, _title)
                if not poster_link:
                    poster_link = await self.fetch_poster(_title, _season)
            if poster_link:
                # The fetch is network; the write is one change.
                async with serialized(self.session, cards=[bangumi.id]):
                    if not await still(self.session, seen):
                        logger.info(f"[Poster] {_title} changed while its poster was fetched; not saved")
                        return {
                            "success": False,
                            "poster_link": None,
                            "message": f"{_title} changed while its poster was fetched; try again",
                        }
                    await self.bangumi_repo.update_simple(
                        bangumi.id, series=SeriesPatch(poster_url=poster_link)
                    )
                    await self.session.commit()
                logger.info(f"Updated poster for {_title}: {poster_link}")
                return {
                    "success": True,
                    "poster_link": poster_link,
                    "message": f"Poster updated for {_title}",
                }
            else:
                logger.warning(f"No poster found for {_title}")
                return {
                    "success": False,
                    "poster_link": None,
                    "message": f"No poster found for {_title}",
                }
        except Exception as e:
            logger.error(f"Error refreshing poster for {bangumi_id}: {e}")
            return {
                "success": False,
                "poster_link": None,
                "message": f"Error: {str(e)}",
            }

    async def _fetch_mikan_poster(self, bangumi, title: str) -> str | None:
        if not bangumi.rss_id:
            return None
        rss = await self.rss_repo.get_by_id(bangumi.rss_id)
        if not rss or rss.parser != "mikan":
            return None
        torrent = await self.torrent_repo.get_by_bangumi_with_homepage(bangumi.id)
        if not torrent or not torrent.homepage:
            return None
        try:
            result = await asyncio.to_thread(
                TitleParser().mikan_parser_with_rss, torrent.homepage
            )
        except Exception as e:
            logger.warning(f"[Poster] Mikan parser failed for {title}: {e}")
            return None
        return result.poster_link or None


def poster_needs_refresh(bangumi) -> bool:
    """Return True when a bangumi poster should be refreshed.

    We treat missing local poster cache files as stale even when the DB still
    points to a `posters/*.jpg` path. This is the migration/cache-loss case the
    old UI button failed to recover from.

    A bare Mikan-relative path (e.g. `/images/Bangumi/...`, stored when local
    caching failed at resolve time) is also stale: the WebUI loads it from its
    own origin and 404s. Only a present `posters/*` cache file or a full
    `http(s)://` URL renders, so anything else needs a refresh.
    """
    poster = bangumi.poster
    if not poster:
        return True
    if isinstance(poster, str) and poster.startswith("posters/"):
        return not (Path("data") / poster).exists()
    if isinstance(poster, str) and poster.startswith(("http://", "https://")):
        return False
    return True


async def refresh_stale_posters(session: AsyncSession) -> None:
    bangumi_repo = BangumiRepository(session)
    poster_service = PosterService(session)

    bangumis = await bangumi_repo.get_all()
    for bangumi in bangumis:
        if poster_needs_refresh(bangumi):
            await poster_service.refresh_poster(bangumi.id)

    await session.commit()


async def refresh_poster_of(session: AsyncSession, bangumi_id: int) -> bool:
    """Refresh one bangumi's poster; False when the bangumi does not exist."""
    bangumi_repo = BangumiRepository(session)

    bangumi = await bangumi_repo.get_by_id(bangumi_id)
    if not bangumi:
        return False

    await PosterService(session).refresh_poster(bangumi_id)

    await session.commit()
    return True
