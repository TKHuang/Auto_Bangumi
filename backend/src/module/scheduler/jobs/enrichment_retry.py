"""Scheduled job: drain pending_torrent_enrichment via MikanResolver.

Each queued row goes through ``services/pending_resolve.py``, which decides
what an answer, no answer or an error does to it.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from module.services.pending_enrichment import PendingEnrichmentService
from module.services.pending_resolve import (
    Gone,
    QueuedRow,
    Resolved,
    resolve_pending_row,
)
from module.services.pipeline.rss_pipeline import StoreOutcome

logger = logging.getLogger(__name__)


async def drain_pending(
    session: AsyncSession,
    *,
    mikan_resolver: Any,
) -> dict[str, int]:
    """Drain the pending_torrent_enrichment queue.

    Args:
        session: Async SQLAlchemy session.
        mikan_resolver: Any object with ``resolve(info_hash: str)`` coroutine.

    Returns:
        Summary dict with keys: attempted, still_pending, and what became of
        the resolved torrents, one per ``StoreOutcome``. A row whose feed is
        busy is still pending and waits for the next tick; one that went
        meanwhile counts as attempted only.
    """
    pending = [QueuedRow.of(row) for row in await PendingEnrichmentService(session).list_pending()]
    summary = {"attempted": 0, "still_pending": 0, **{outcome.value: 0 for outcome in StoreOutcome}}

    for queued in pending:
        summary["attempted"] += 1
        result = await resolve_pending_row(session, queued, mikan_resolver=mikan_resolver)
        if isinstance(result, Resolved):
            summary[result.outcome] += 1
        elif not isinstance(result, Gone):
            summary["still_pending"] += 1

    logger.info("[enrichment_retry] %s", summary)
    return summary


_enrichment_retry_lock = asyncio.Lock()


async def enrichment_retry_job() -> None:
    """Scheduled job wrapper for drain_pending.

    Registered with scheduler at settings.program.enrichment_retry_time interval (default 300s).
    Errors are logged but don't crash the scheduler.

    A process-wide lock prevents two runs from racing on the same pending
    rows (the scheduler never overlaps its own runs; the lock also covers a
    direct call).
    """
    if _enrichment_retry_lock.locked():
        logger.info("[enrichment_retry] previous tick still running — skipping")
        return

    async with _enrichment_retry_lock:
        await _run_enrichment_retry_once()


async def _run_enrichment_retry_once() -> None:
    try:
        from module.database.engine import AsyncSessionLocal
        from module.services.mikan_resolver import open_mikan_resolver

        async with AsyncSessionLocal() as session:
            async with open_mikan_resolver(session) as resolver:
                summary = await drain_pending(session, mikan_resolver=resolver)
            logger.info("[enrichment_retry] job completed: %s", summary)

    except Exception as exc:
        logger.exception("[enrichment_retry] job error: %s", exc)
