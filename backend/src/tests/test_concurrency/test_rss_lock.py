"""RssLockRegistry tests (spec §9.1)."""
import asyncio

import pytest

from module.concurrency.mutation import downloader_lane, mutation
from module.concurrency.rss_lock import RssLockRegistry


@pytest.mark.unit
class TestRssLockRegistry:
    async def test_first_acquire_returns_lock(self):
        registry = RssLockRegistry()
        lock = await registry.try_acquire(rss_id=1)
        assert lock is not None
        lock.release()

    async def test_second_acquire_while_held_returns_none(self):
        registry = RssLockRegistry()
        first = await registry.try_acquire(rss_id=1)
        assert first is not None

        second = await registry.try_acquire(rss_id=1)
        assert second is None

        first.release()

    async def test_acquire_returns_lock_after_release(self):
        registry = RssLockRegistry()
        first = await registry.try_acquire(rss_id=1)
        first.release()

        second = await registry.try_acquire(rss_id=1)
        assert second is not None
        second.release()

    async def test_different_rss_ids_are_independent(self):
        registry = RssLockRegistry()
        a = await registry.try_acquire(rss_id=1)
        b = await registry.try_acquire(rss_id=2)
        assert a is not None
        assert b is not None
        a.release()
        b.release()

    async def test_concurrent_acquire_only_one_wins(self):
        """Under concurrent try_acquire on the same rss_id, exactly one wins."""
        registry = RssLockRegistry()

        async def attempt() -> bool:
            lock = await registry.try_acquire(rss_id=42)
            if lock is None:
                return False
            await asyncio.sleep(0.01)
            lock.release()
            return True

        results = await asyncio.gather(*(attempt() for _ in range(5)))
        # Exactly one of the five attempts should win.
        assert sum(results) == 1

    async def test_a_released_lock_with_a_waiter_is_not_waited_for(self):
        registry = RssLockRegistry()
        first = await registry.try_acquire(rss_id=1)
        leave = asyncio.Event()

        async def recreate() -> None:
            async with registry.hold(1):
                await leave.wait()

        waiting = asyncio.create_task(recreate())
        await asyncio.sleep(0)
        first.release()
        try:
            async with asyncio.timeout(1):
                assert await registry.try_acquire(rss_id=1) is None
        finally:
            leave.set()
            await waiting

    async def test_a_lock_nobody_holds_or_waits_for_is_dropped(self):
        """An idle feed's lock does not stay behind (bound to its event loop)."""
        registry = RssLockRegistry()
        lock = await registry.try_acquire(rss_id=1)
        lock.release()
        async with registry.hold(2):
            pass
        assert registry.held_count() == 0

    @pytest.mark.parametrize("held", [mutation, downloader_lane])
    async def test_hold_refuses_to_wait_inside_the_queue_or_the_lane(self, held):
        registry = RssLockRegistry()
        async with held():
            with pytest.raises(RuntimeError, match="before the downloader lane"):
                async with registry.hold(1):
                    pass
        async with registry.hold(1):
            assert registry.held_count() == 1
