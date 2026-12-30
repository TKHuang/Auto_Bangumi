"""Rename scheduled job.

With qBittorrent a tick first deletes what a deleted or disabled card still
owes the downloader (``finish_downloader_removals``), reads back which of the
torrents sent are held (``confirm_sent``) and advances the version swaps.
The first tick after a start hands the settle the names an older program gave.
Then it settles every show with files that are not where its rule says or not
named by it (``services/renamer.py``, which also starts automatic upgrades),
runs ``reconcile_slots`` and the swaps it started, and settles what those left.
Uses the shared rename lock to prevent concurrent runs.

``wake_settle`` lets an API call that changed what is wanted (a card edit, a
merge, a manual switch, a retry) run that right away instead of at the next
tick.

With PikPak the tick is the file ledger's instead (``ledger_tick``): the
inbox, the ops a crash left, then the first tidy of complete downloads. The
settle and version swaps never touch PikPak files (U5 brings replace,
switch and restore to the ledger).

``wake_ledger_soon`` runs that tick early, ``LEDGER_WAKE_DELAYS`` after the
owner's re-download is sent, so a download PikPak finishes at once reaches
the homepage card in about a minute instead of at the next tick.
"""

from __future__ import annotations

import asyncio
import logging

from module.concurrency.rename_lock import try_acquire_rename_lock
from module.conf import settings
from module.database.engine import AsyncSessionLocal
from module.domain.ledger_states import LIVE_ATTEMPT_STATES
from module.repositories.ledger import LedgerRepository
from module.services.download_removal import finish_downloader_removals
from module.services.download_submit import confirm_sent
from module.services.downloader import create_downloader
from module.services.downloader.factory import path_downloader
from module.services.ledger_runtime import ledger_enabled, ledger_tick
from module.services.renamer import RenamerService
from module.services.version_swap import (
    VersionSwapService,
    switch_rules,
    version_policy,
)

logger = logging.getLogger(__name__)

_legacy_names_converged = False
_wake_pending = False
_wake_tasks: set[asyncio.Task] = set()

LEDGER_WAKE_DELAYS: tuple[float, ...] = (30.0, 120.0)
"""Seconds after the owner's re-download is sent when the ledger tick runs
early: PikPak finishes an instant transfer within seconds, and its task list
lags 1-2 minutes. The scheduled tick (``rename_time``) is left as it is."""


async def _swaps(session, downloader, *, reconcile: bool) -> bool:
    """Whether a swap got on, so that files may be left to settle."""
    try:
        swaps = VersionSwapService(session, downloader, version_policy(settings.bangumi_manage))
        if reconcile:
            await swaps.reconcile_slots()
        return bool(await swaps.run_pending_swaps())
    except Exception as e:
        await session.rollback()
        logger.exception(f"Error advancing version swaps: {e}")
        return False


async def _converge_legacy_names(session, downloader) -> None:
    """Once after each start: names from before official names dropped vN are
    the settle's to put right, which runs next."""
    global _legacy_names_converged
    if _legacy_names_converged:
        return
    try:
        swaps = VersionSwapService(session, downloader, version_policy(settings.bangumi_manage))
        _legacy_names_converged = await swaps.hand_over_legacy_names()
    except Exception as e:
        await session.rollback()
        logger.exception(f"Error converging legacy version names: {e}")


async def _settle_shows(session, downloader) -> None:
    try:
        await RenamerService(session, switch_rules(settings, downloader)).settle_due(downloader)
    except Exception as e:
        await session.rollback()
        logger.exception(f"Error settling the shows' files: {e}")


async def _settle(session, downloader) -> None:
    """Every show, then the swaps: a swap waits for the files of its episode
    to be in place. One that is done leaves the settle the other files of its
    torrent."""
    await _settle_shows(session, downloader)
    if await _swaps(session, downloader, reconcile=True):
        await _settle_shows(session, downloader)


async def _drain_wakes(session, downloader) -> None:
    global _wake_pending
    while _wake_pending:
        _wake_pending = False
        await _settle(session, downloader)


async def rename_job() -> None:
    """Settle every show's files and advance version swaps.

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
            downloader = path_downloader(create_downloader(settings))
            await finish_downloader_removals(session, downloader)
            await confirm_sent(session, downloader)
            await _swaps(session, downloader, reconcile=False)
            await _converge_legacy_names(session, downloader)
            await _settle(session, downloader)
            await _drain_wakes(session, downloader)

            logger.info("Rename job completed successfully")

    except Exception as e:
        logger.exception(f"Error in rename job: {e}")
        # Don't re-raise - let scheduler continue
    finally:
        lock.release()


def wake_settle() -> None:
    """Settle every show and run the pending swaps now, in the background.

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
    task = loop.create_task(_run_woken_settle())
    _wake_tasks.add(task)
    task.add_done_callback(_wake_tasks.discard)


async def _run_woken_settle() -> None:
    lock = await try_acquire_rename_lock()
    if lock is None:
        return
    try:
        async with AsyncSessionLocal() as session:
            await _drain_wakes(session, path_downloader(create_downloader(settings)))
    except Exception as e:
        logger.exception(f"Error running a woken settle: {e}")
    finally:
        lock.release()


def wake_ledger_soon() -> None:
    """Run the ``rename`` schedule (the ledger tick) at each of
    ``LEDGER_WAKE_DELAYS``: one wake per delay for a burst of re-downloads,
    none once no attempt is live (an earlier tick finished them), none after
    ``/program/stop``, and none left behind when the scheduler stops."""
    from module.api.v1.program import get_scheduler

    try:
        scheduler = get_scheduler()
    except RuntimeError:
        return
    for delay in LEDGER_WAKE_DELAYS:
        scheduler.wake_later("rename", delay, _attempts_live)


RELOCATE_WAKE_DELAYS: tuple[float, ...] = (1.0, 30.0)
"""Seconds after a card edit opened a RELOCATE op when the ledger tick runs
it, instead of waiting for the next scheduled tick."""


def wake_ledger_for_relocate() -> None:
    """Run the ledger tick soon after a card edit opened a RELOCATE op; a
    wake finds nothing to do once no RELOCATE op is unfinished."""
    from module.api.v1.program import get_scheduler

    try:
        scheduler = get_scheduler()
    except RuntimeError:
        return
    for delay in RELOCATE_WAKE_DELAYS:
        scheduler.wake_later("rename", delay, _relocating)


def wake_after_edit() -> None:
    """Move and name the files of a card just edited, instead of at the next
    tick."""
    if ledger_enabled(settings):
        wake_ledger_for_relocate()
    else:
        wake_settle()


async def _relocating() -> bool:
    from module.services.relocate import relocating_series

    async with AsyncSessionLocal() as session:
        return bool(await relocating_series(session))


async def _attempts_live() -> bool:
    async with AsyncSessionLocal() as session:
        return bool(await LedgerRepository(session).attempts_in(LIVE_ATTEMPT_STATES))
