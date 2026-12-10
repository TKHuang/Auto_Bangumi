import asyncio

import pytest

from module.scheduler.engine import (
    AsyncScheduler,
    ScheduleLookupError,
    create_scheduler,
)


async def _test_job():
    pass


def _schedule_tasks() -> list[asyncio.Task]:
    return [t for t in asyncio.all_tasks() if t.get_name().startswith("schedule:")]


class Recorder:
    """A job that counts its runs and how many ran at once."""

    def __init__(self, duration: float = 0.0, fail_first: int = 0):
        self.duration = duration
        self.fail_first = fail_first
        self.runs = 0
        self.finished = 0
        self.active = 0
        self.max_active = 0
        self.cancelled = False

    async def __call__(self) -> None:
        self.runs += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.duration)
            if self.runs <= self.fail_first:
                raise RuntimeError("job failed")
            self.finished += 1
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self.active -= 1


async def _until(condition, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


class TestCreateScheduler:
    def test_create_scheduler_returns_async_scheduler(self):
        assert isinstance(create_scheduler(), AsyncScheduler)

    def test_create_scheduler_multiple_calls_return_different_instances(self):
        assert create_scheduler() is not create_scheduler()


class TestAsyncSchedulerLifecycle:
    async def test_scheduler_starts_and_stops(self):
        scheduler = create_scheduler()
        await scheduler.start()
        assert scheduler.is_running is True
        await scheduler.stop()
        assert scheduler.is_running is False

    async def test_start_and_stop_are_idempotent(self):
        scheduler = create_scheduler()
        await scheduler.start()
        await scheduler.start()
        assert scheduler.is_running is True
        await scheduler.stop()
        await scheduler.stop()
        assert scheduler.is_running is False

    async def test_scheduler_context_manager(self):
        async with create_scheduler() as scheduler:
            assert scheduler.is_running is True
        assert scheduler.is_running is False


class TestAsyncSchedulerRegistration:
    async def test_add_and_get_schedule(self):
        async with create_scheduler() as scheduler:
            added = await scheduler.add_schedule(_test_job, id="job", seconds=1)
            assert added.id == "job"
            assert await scheduler.get_schedule("job") is added
            assert await scheduler.get_schedule("missing") is None

    @pytest.mark.parametrize("seconds", [0, -1])
    async def test_interval_must_be_positive(self, seconds):
        async with create_scheduler() as scheduler:
            with pytest.raises(ValueError):
                await scheduler.add_schedule(_test_job, id="job", seconds=seconds)

    async def test_add_to_stopped_scheduler_raises(self):
        with pytest.raises(RuntimeError):
            await create_scheduler().add_schedule(_test_job, id="job", seconds=1)

    async def test_adding_an_existing_id_keeps_the_first_schedule(self):
        first, second = Recorder(), Recorder()
        async with create_scheduler() as scheduler:
            kept = await scheduler.add_schedule(first, id="job", seconds=60)
            again = await scheduler.add_schedule(second, id="job", seconds=1)
            assert again is kept
            await _until(lambda: first.runs == 1)
            await asyncio.sleep(0.02)
        assert second.runs == 0

    async def test_unknown_ids_raise_lookup_error(self):
        async with create_scheduler() as scheduler:
            with pytest.raises(ScheduleLookupError):
                await scheduler.remove_schedule("missing")
            with pytest.raises(ScheduleLookupError):
                scheduler.wake("missing")


class TestAsyncSchedulerRuns:
    async def test_runs_at_once_then_every_interval(self):
        job = Recorder()
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(job, id="job", seconds=0.05)
            await _until(lambda: job.runs == 1, timeout=0.02)
            await asyncio.sleep(0.23)
            runs = job.runs
        assert 4 <= runs <= 6

    async def test_a_slow_job_never_overlaps_and_skips_missed_ticks(self):
        job = Recorder(duration=0.12)
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(job, id="job", seconds=0.05)
            await asyncio.sleep(0.45)
        assert job.max_active == 1
        # 0.45s of 0.12s runs back to back; queued ticks would add more.
        assert 3 <= job.runs <= 4

    async def test_a_failing_job_keeps_its_schedule(self):
        job = Recorder(fail_first=2)
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(job, id="job", seconds=0.02)
            await _until(lambda: job.finished >= 2)
        assert job.runs >= 4

    async def test_wake_runs_the_job_now(self):
        job = Recorder()
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(job, id="job", seconds=3600)
            await _until(lambda: job.runs == 1)
            scheduler.wake("job")
            await _until(lambda: job.runs == 2, timeout=0.2)

    async def test_wakes_during_a_run_add_one_run_after_it(self):
        job = Recorder(duration=0.1)
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(job, id="job", seconds=3600)
            await _until(lambda: job.active == 1)
            for _ in range(3):
                scheduler.wake("job")
            await _until(lambda: job.finished == 2)
            await asyncio.sleep(0.15)
        assert job.runs == 2
        assert job.max_active == 1


class TestAsyncSchedulerRemoveAndStop:
    async def test_remove_lets_the_running_job_finish_and_stops_future_runs(self):
        job = Recorder(duration=0.1)
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(job, id="job", seconds=0.02)
            await _until(lambda: job.active == 1)
            await scheduler.remove_schedule("job")
            assert await scheduler.get_schedule("job") is None
            await _until(lambda: not _schedule_tasks())
            await asyncio.sleep(0.05)
        assert job.runs == 1
        assert job.finished == 1
        assert job.cancelled is False

    async def test_remove_of_an_idle_schedule_ends_its_task(self):
        async with create_scheduler() as scheduler:
            job = Recorder()
            await scheduler.add_schedule(job, id="job", seconds=3600)
            await _until(lambda: job.finished == 1)
            await scheduler.remove_schedule("job")
            await _until(lambda: not _schedule_tasks())

    async def test_readding_waits_for_the_run_still_in_flight(self):
        job = Recorder(duration=0.1)
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(job, id="job", seconds=3600)
            await _until(lambda: job.active == 1)
            await scheduler.remove_schedule("job")
            await scheduler.add_schedule(job, id="job", seconds=3600)
            await _until(lambda: job.finished == 2)
        assert job.max_active == 1

    async def test_stop_cancels_running_jobs_and_leaves_no_task(self):
        job = Recorder(duration=10)
        idle = Recorder()
        scheduler = create_scheduler()
        await scheduler.start()
        await scheduler.add_schedule(job, id="slow", seconds=60)
        await scheduler.add_schedule(idle, id="idle", seconds=60)
        await _until(lambda: job.active == 1 and idle.finished == 1)

        async with asyncio.timeout(1):
            await scheduler.stop()

        assert job.cancelled is True
        assert _schedule_tasks() == []
        assert await scheduler.get_schedule("slow") is None


def _wake_tasks() -> list[asyncio.Task]:
    return [t for t in asyncio.all_tasks() if t.get_name().startswith("wake:") and not t.done()]


class Needed:
    """``still_needed`` for wake_later: counts its calls, answers ``answer``."""

    def __init__(self, answer: bool = True):
        self.answer = answer
        self.calls = 0

    async def __call__(self) -> bool:
        self.calls += 1
        return self.answer


class TestWakeLater:
    async def test_a_burst_wakes_the_job_once_per_delay(self):
        job, needed = Recorder(), Needed()
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(job, id="job", seconds=3600)
            await _until(lambda: job.runs == 1)
            for _ in range(4):
                scheduler.wake_later("job", 0.03, needed)
                scheduler.wake_later("job", 0.1, needed)
            await _until(lambda: job.runs == 3)
            await asyncio.sleep(0.15)
        assert job.runs == 3
        assert needed.calls == 2

    async def test_a_wake_whose_delay_passed_is_set_again(self):
        job, needed = Recorder(), Needed()
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(job, id="job", seconds=3600)
            await _until(lambda: job.runs == 1)
            scheduler.wake_later("job", 0.02, needed)
            await _until(lambda: job.runs == 2)
            scheduler.wake_later("job", 0.02, needed)
            await _until(lambda: job.runs == 3)

    async def test_a_wake_no_longer_needed_leaves_the_job_to_its_schedule(self):
        job, needed = Recorder(), Needed(answer=False)
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(job, id="job", seconds=3600)
            await _until(lambda: job.runs == 1)
            scheduler.wake_later("job", 0.02, needed)
            await _until(lambda: needed.calls == 1)
            await asyncio.sleep(0.05)
        assert job.runs == 1

    async def test_a_wake_of_a_removed_schedule_asks_and_runs_nothing(self):
        job, needed = Recorder(), Needed()
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(job, id="job", seconds=3600)
            await _until(lambda: job.runs == 1)
            scheduler.wake_later("job", 0.02, needed)
            await scheduler.remove_schedule("job")
            await _until(lambda: not _wake_tasks())
        assert (job.runs, needed.calls) == (1, 0)

    async def test_stop_cancels_pending_wakes_and_leaves_no_task(self):
        needed = Needed()
        scheduler = create_scheduler()
        await scheduler.start()
        await scheduler.add_schedule(Recorder(), id="job", seconds=3600)
        scheduler.wake_later("job", 30, needed)
        scheduler.wake_later("job", 120, needed)
        assert len(_wake_tasks()) == 2

        async with asyncio.timeout(1):
            await scheduler.stop()

        assert _wake_tasks() == []
        assert needed.calls == 0

    async def test_a_wake_stopped_before_it_started_can_be_set_again_after_a_restart(self):
        job, needed = Recorder(), Needed()
        scheduler = create_scheduler()
        await scheduler.start()
        await scheduler.add_schedule(Recorder(), id="job", seconds=3600)
        scheduler.wake_later("job", 0.02, needed)
        await scheduler.stop()

        async with scheduler:
            await scheduler.add_schedule(job, id="job", seconds=3600)
            await _until(lambda: job.runs == 1)
            scheduler.wake_later("job", 0.02, needed)
            await _until(lambda: job.runs == 2)
        assert needed.calls == 1

    async def test_a_wake_set_before_a_removal_never_wakes_the_schedule_added_again(self):
        job, needed = Recorder(), Needed()
        async with create_scheduler() as scheduler:
            await scheduler.add_schedule(Recorder(), id="job", seconds=3600)
            scheduler.wake_later("job", 0.05, needed)
            await asyncio.sleep(0)
            await scheduler.remove_schedule("job")
            await scheduler.add_schedule(job, id="job", seconds=3600)
            await _until(lambda: job.runs == 1)
            await asyncio.sleep(0.15)
            assert (job.runs, needed.calls) == (1, 0)

            scheduler.wake_later("job", 0.02, needed)
            await _until(lambda: job.runs == 2)
        assert needed.calls == 1

    async def test_a_stopped_scheduler_sets_no_wake(self):
        scheduler = create_scheduler()
        scheduler.wake_later("job", 0.01, Needed())
        assert _wake_tasks() == []
