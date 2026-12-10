"""A small asyncio scheduler for the app's recurring jobs.

Each schedule is one task on the app's event loop: it runs the job as soon
as the schedule is added, then on a fixed grid every ``seconds``. One
schedule never runs its job twice at once; grid points that pass while the
job runs are skipped, not queued. ``wake`` runs the job now (or once more
right after a run in progress); ``wake_later`` does so after a delay, once
for a burst of calls, unless it is no longer needed then. A job's exception
is logged and the schedule carries on.

Removing a schedule stops its future runs and lets a run in progress
finish, so saving the config never cuts a refresh in half; a schedule
added again under the same id waits for that run instead of overlapping
it. Removing it also drops its pending ``wake_later`` wakes, so one set
before the removal never wakes a schedule added again under that id.
``stop`` cancels every schedule, running jobs included, and returns once
all of their tasks have ended, pending ``wake_later`` wakes included.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from module.concurrency.mutation import checked_entry

logger = logging.getLogger(__name__)

Job = Callable[[], Awaitable[None]]
StillNeeded = Callable[[], Awaitable[bool]]


class ScheduleLookupError(LookupError):
    """No schedule has this id."""


@dataclass
class Schedule:
    id: str
    func: Job
    seconds: float
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    removed: bool = False
    running: bool = False
    task: asyncio.Task | None = None


class AsyncScheduler:
    def __init__(self) -> None:
        self._schedules: dict[str, Schedule] = {}
        self._run_locks: dict[str, asyncio.Lock] = {}
        self._pending_wakes: dict[tuple[str, float], asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()
        self._started = False

    async def __aenter__(self) -> AsyncScheduler:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    @property
    def is_running(self) -> bool:
        return self._started

    async def start(self) -> None:
        if self._started:
            logger.warning("Scheduler already started")
            return
        self._started = True
        logger.info("Scheduler started")

    async def stop(self) -> None:
        if not self._started:
            logger.warning("Scheduler not started")
            return
        self._started = False
        self._schedules.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pending_wakes.clear()
        logger.info("Scheduler stopped")

    async def add_schedule(self, func: Job, *, id: str, seconds: float) -> Schedule:
        """Run ``func`` now and every ``seconds`` after. An id already
        scheduled keeps its schedule, and that one is returned."""
        if not self._started:
            raise RuntimeError("Scheduler not started")
        if seconds <= 0:
            raise ValueError("Interval must be positive")
        if id in self._schedules:
            return self._schedules[id]
        schedule = Schedule(id=id, func=func, seconds=seconds)
        schedule.task = asyncio.get_running_loop().create_task(
            self._loop(schedule), name=f"schedule:{id}"
        )
        self._tasks.add(schedule.task)
        schedule.task.add_done_callback(self._tasks.discard)
        self._schedules[id] = schedule
        return schedule

    async def remove_schedule(self, job_id: str) -> None:
        schedule = self._schedules.pop(job_id, None)
        if schedule is None:
            raise ScheduleLookupError(job_id)
        schedule.removed = True
        if not schedule.running:
            schedule.task.cancel()
        for key in [key for key in self._pending_wakes if key[0] == job_id]:
            self._pending_wakes.pop(key).cancel()

    async def get_schedule(self, job_id: str) -> Schedule | None:
        return self._schedules.get(job_id)

    def wake(self, job_id: str) -> None:
        """Run the job now, or once more as soon as its current run ends."""
        schedule = self._schedules.get(job_id)
        if schedule is None:
            raise ScheduleLookupError(job_id)
        schedule.wake.set()

    def wake_later(self, job_id: str, delay: float, still_needed: StillNeeded) -> None:
        """Wake the job ``delay`` seconds from now if it is still scheduled
        then and ``still_needed()`` says so. A wake of the same job and delay
        still pending stands for this one, so a burst of calls wakes the job
        once per delay. A stopped scheduler sets none."""
        key = (job_id, delay)
        if not self._started or key in self._pending_wakes:
            return
        task = asyncio.get_running_loop().create_task(
            self._wake_after(key, still_needed), name=f"wake:{job_id}:{delay:g}s"
        )
        self._pending_wakes[key] = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _wake_after(self, key: tuple[str, float], still_needed: StillNeeded) -> None:
        job_id, delay = key
        try:
            await asyncio.sleep(delay)
        finally:
            if self._pending_wakes.get(key) is asyncio.current_task():
                del self._pending_wakes[key]
        if job_id not in self._schedules:
            return
        try:
            needed = await still_needed()
        except Exception:
            logger.exception(f"Deciding the delayed wake of {job_id} failed; its schedule runs it")
            return
        schedule = self._schedules.get(job_id)
        if needed and schedule is not None:
            schedule.wake.set()

    async def _loop(self, schedule: Schedule) -> None:
        loop = asyncio.get_running_loop()
        lock = self._run_locks.setdefault(schedule.id, asyncio.Lock())
        due = loop.time()
        while True:
            delay = due - loop.time()
            if delay > 0:
                try:
                    async with asyncio.timeout(delay):
                        await schedule.wake.wait()
                except TimeoutError:
                    pass
            schedule.wake.clear()
            async with lock:
                schedule.running = True
                try:
                    with checked_entry(f"job {schedule.id}"):
                        await schedule.func()
                except Exception:
                    logger.exception(f"Scheduled job {schedule.id} failed")
                finally:
                    schedule.running = False
            if schedule.removed:
                return
            now = loop.time()
            while due <= now:
                due += schedule.seconds


def create_scheduler() -> AsyncScheduler:
    return AsyncScheduler()
