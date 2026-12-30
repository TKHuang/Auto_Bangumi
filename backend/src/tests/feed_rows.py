"""The feeds that a test's cards and torrents name."""

from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.models.rss import RSSItem


async def save_feeds(session: AsyncSession, *ids: int) -> None:
    session.add_all(
        RSSItem(id=feed, name=f"feed {feed}", url=f"https://feeds.example.com/{feed}", aggregate=False)
        for feed in ids)
    await session.flush()
