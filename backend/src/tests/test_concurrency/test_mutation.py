"""The one change queue (``module/concurrency/mutation.py``)."""
import asyncio

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from module.concurrency.mutation import (
    MutationOutsideLock,
    checked_entry,
    mutation,
    mutation_held,
    serialized,
)
from module.domain.models.rss import RSSItem

pytestmark = pytest.mark.asyncio


async def _feed(session, url="https://a.example/rss"):
    session.add(RSSItem(id=1, name="feed", url=url, aggregate=False))
    await session.commit()


async def test_a_request_writing_a_feed_outside_the_queue_fails(db_session):
    await _feed(db_session)
    with checked_entry("POST /test"):
        (await db_session.get(RSSItem, 1)).name = "renamed"
        with pytest.raises(MutationOutsideLock, match="POST /test wrote rssitem"):
            await db_session.flush()
    await db_session.rollback()


async def test_a_bulk_update_outside_the_queue_fails_too(db_session):
    await _feed(db_session)
    with checked_entry("job rss_refresh"):
        with pytest.raises(MutationOutsideLock):
            await db_session.execute(update(RSSItem).where(RSSItem.id == 1).values(name="x"))
    await db_session.rollback()


async def test_writes_inside_the_queue_and_outside_any_entry_pass(db_session):
    await _feed(db_session)
    with checked_entry("POST /test"):
        async with serialized(db_session):
            (await db_session.get(RSSItem, 1)).name = "inside"
            await db_session.commit()
    (await db_session.get(RSSItem, 1)).name = "test setup"
    await db_session.commit()


async def test_the_queue_is_reentrant_in_one_task_and_others_wait():
    order = []

    async def other():
        async with mutation():
            order.append("other")

    async with mutation():
        task = asyncio.create_task(other())
        async with mutation():
            assert mutation_held()
            await asyncio.sleep(0.02)
            order.append("nested")
        assert not task.done()
    await task
    assert order == ["nested", "other"]
    assert not mutation_held()


async def test_a_row_read_before_the_wait_shows_what_is_committed_inside(db_session):
    await _feed(db_session)
    row = await db_session.get(RSSItem, 1)
    assert row.url == "https://a.example/rss"
    other = async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False)()
    async with other:
        (await other.get(RSSItem, 1)).url = "https://b.example/rss"
        await other.commit()
    async with serialized(db_session):
        from sqlalchemy import select

        again = (await db_session.execute(select(RSSItem).where(RSSItem.id == 1))).scalar_one()
        assert again is row and again.url == "https://b.example/rss"
