"""Rename scheduled job.

Periodically renames completed torrents at configured interval, and in the
same tick advances version swaps: the unfinished ones first, then the
renamer (which starts automatic upgrades), then ``reconcile_slots`` and the
swaps it started. Uses the shared rename lock to prevent concurrent runs.

``wake_version_swaps`` lets an API call that started a swap (manual switch,
follow latest, retry) run it right away instead of at the next tick.

With PikPak the tick is the file ledger's instead (``ledger_tick``): the
inbox, the ops a crash left, then the first tidy of complete downloads. The
renamer and version swaps never touch PikPak files (U5 brings replace,
switch and restore to the ledger).
"""

from __future__ import annotations

import asyncio
import logging

from module.concurrency.rename_lock import try_acquire_rename_lock
from module.conf import settings
from module.database.engine import AsyncSessionLocal
from module.services.downloader import create_downloader
from module.services.ledger_runtime import ledger_enabled, ledger_tick
from module.services.renamer import RenamerService
from module.services.version_swap import VersionSwapService, version_policy

logger = logging.getLogger(__name__)

_legacy_names_converged = False
_wake_pending = False
_wake_tasks: set[asyncio.Task] = set()


async def _swaps(session, downloader, *, reconcile: bool) -> None:
    try:
        swaps = VersionSwapService(session, downloader, version_policy(settings.bangumi_manage))
        if reconcile:
            await swaps.reconcile_slots()
        await swaps.run_pending_swaps()
    except Exception as e:
        await session.rollback()
        logger.exception(f"Error advancing version swaps: {e}")


async def _converge_legacy_names(session, downloader) -> None:
    global _legacy_names_converged
    if _legacy_names_converged:
        return
    try:
        swaps = VersionSwapService(session, downloader, version_policy(settings.bangumi_manage))
        await swaps.converge_legacy_names()
        _legacy_names_converged = True
    except Exception as e:
        await session.rollback()
        logger.exception(f"Error converging legacy version names: {e}")


async def _drain_wakes(session, downloader) -> None:
    global _wake_pending
    while _wake_pending:
        _wake_pending = False
        await _swaps(session, downloader, reconcile=True)


async def rename_job() -> None:
    """Rename all completed torrents and advance version swaps.

    Registered with scheduler at settings.program.rename_time interval (default 60s).
    Errors are logged but don't crash the scheduler.
    """
    lock = await try_acquire_rename_lock()
    if lock is None:
        logger.debug("Rename job already running, skipping this cycle")
        return

    try:
        # Use proper async context manager for session lifecycle.
        async with AsyncSessionLocal() as session:
            if ledger_enabled(settings):
                await ledger_tick(session, settings)
                logger.info("Ledger tick completed")
                return
            rename_method = settings.bangumi_manage.rename_method
            downloader = create_downloader(settings)
            policy = version_policy(settings.bangumi_manage)

            await _swaps(session, downloader, reconcile=False)
            renamer = RenamerService(session, rename_method=rename_method, policy=policy)
            await renamer.rename_all(downloader)
            await _swaps(session, downloader, reconcile=True)
            await _converge_legacy_names(session, downloader)
            await _drain_wakes(session, downloader)

            logger.info("Rename job completed successfully")

    except Exception as e:
        logger.exception(f"Error in rename job: {e}")
        # Don't re-raise - let scheduler continue
    finally:
        lock.release()


def wake_version_swaps() -> None:
    """Run reconcile and the pending swaps now, in the background.

    When a rename tick holds the lock, it drains the wake before it lets go;
    otherwise a background task takes the lock and runs them.
    """
    global _wake_pending
    if ledger_enabled(settings):
        return
    _wake_pending = True
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_run_woken_swaps())
    _wake_tasks.add(task)
    task.add_done_callback(_wake_tasks.discard)


async def _run_woken_swaps() -> None:
    lock = await try_acquire_rename_lock()
    if lock is None:
        return
    try:
        async with AsyncSessionLocal() as session:
            await _drain_wakes(session, create_downloader(settings))
    except Exception as e:
        logger.exception(f"Error running woken version swaps: {e}")
    finally:
        lock.release()
