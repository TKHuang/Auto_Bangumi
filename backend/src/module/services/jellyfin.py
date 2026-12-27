"""A download, a timer and a manual scan share one writer and one journal."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from time import time

import httpx
from sqlalchemy import select

from module.conf.jellyfin import Settings, load
from module.database.engine import AsyncSessionLocal
from module.domain.ledger_states import OpKind, OpState
from module.domain.models.jellyfin import TitleChange
from module.domain.models.ledger import LedgerOp
from module.domain.models.torrent import Torrent
from module.services.jellyfin_client import JellyfinClient, needs_title

logger = logging.getLogger(__name__)
writer = asyncio.Lock()
REMOTE_ERRORS = (httpx.HTTPError, ValueError)


@dataclass
class Result:
    scanned: int = 0
    repaired: int = 0
    pending: int = 0
    failed: int = 0


def _changes(cfg: Settings):
    return (
        select(TitleChange)
        .where(TitleChange.url == cfg.url, TitleChange.library_id == cfg.library_id)
        .order_by(TitleChange.id.desc())
    )


async def history(cfg: Settings) -> list[dict]:
    async with AsyncSessionLocal() as session:
        rows = await session.scalars(
            _changes(cfg).where(TitleChange.state.in_(["done", "undone"]))
        )
        return [
            dict(
                id=r.id,
                series=r.series,
                episode=r.episode,
                before=r.before,
                after=r.after,
                created_at=r.created_at.replace(tzinfo=UTC).isoformat(),
                undone=r.state == "undone",
            )
            for r in rows
        ]


async def _record(change: TitleChange, state: str) -> None:
    async with AsyncSessionLocal() as session:
        change.state = state
        session.add(change)
        await session.commit()


async def undo(cfg: Settings, change_id: int) -> bool:
    async with AsyncSessionLocal() as session:
        change = await session.scalar(_changes(cfg).where(TitleChange.id == change_id))
        if not change or change.state != "done":
            return False
        latest = await session.scalar(
            _changes(cfg).where(TitleChange.item_id == change.item_id)
        )
        if latest.id != change_id:
            return False
    async with JellyfinClient(cfg.url, cfg.api_key) as client:
        await _record(change, "undoing")
        restored = await client.rename(change.item_id, change.after, change.before)
        await _record(change, "undone" if restored else "done")
        return restored


async def _reconcile(cfg: Settings, client: JellyfinClient) -> set[str]:
    # A timeout or process exit can fall between the POST and its read-back.
    async with AsyncSessionLocal() as session:
        rows = (
            await session.scalars(_changes(cfg).where(TitleChange.state != "done"))
        ).all()
    protected = set()
    for row in rows:
        if row.state in ("writing", "undoing"):
            try:
                current = (await client.item(row.item_id)).get("Name") or ""
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                current = None
            if row.state == "undoing":
                await _record(row, "undone" if current == row.before else "done")
            elif current == row.after:
                await _record(row, "done")
            else:
                async with AsyncSessionLocal() as session:
                    await session.delete(row)
                    await session.commit()
        if row.state == "undone":
            protected.add(row.item_id)
    return protected


async def _repair(
    client: JellyfinClient, cfg: Settings, item: dict, result: Result
) -> None:
    title = await client.resolve(item, cfg.traditional)
    before = item.get("Name") or ""
    if not title or title == before or needs_title({**item, "Name": title}):
        result.pending += 1
        return
    change = TitleChange(
        url=cfg.url,
        library_id=cfg.library_id,
        item_id=item["Id"],
        series=item.get("SeriesName") or "",
        episode=f"S{item['ParentIndexNumber']:02}E{item['IndexNumber']:02}",
        before=before,
        after=title,
        created_at=datetime.now(UTC),
    )
    await _record(change, "writing")
    if await client.rename(item["Id"], before, title):
        await _record(change, "done")
        result.repaired += 1
    else:
        result.failed += 1


async def scan(cfg: Settings) -> Result:
    result = Result()
    async with JellyfinClient(cfg.url, cfg.api_key) as client:
        protected = await _reconcile(cfg, client)
        # Updating Name can reorder items sharing a creation timestamp.
        candidates = []
        async for item in client.episodes(cfg.library_id):
            result.scanned += 1
            if (
                item["Id"] not in protected
                and item.get("ParentIndexNumber")
                and item.get("IndexNumber")
                and needs_title(item)
            ):
                candidates.append(item)
        for item in candidates:
            try:
                await _repair(client, cfg, item, result)
            except REMOTE_ERRORS as exc:
                logger.warning(
                    "Jellyfin episode %s: %s", item["Id"], type(exc).__name__
                )
                result.failed += 1
    return result


async def _downloaded(since: float, until: float) -> bool:
    if until <= since:
        return False
    start, end = (
        datetime.fromtimestamp(t, UTC).replace(tzinfo=None) for t in (since, until)
    )
    # PikPak records a committed placement. Other downloaders mark a successful rename.
    placed = select(LedgerOp.id).where(
        LedgerOp.state == OpState.COMMITTED,
        LedgerOp.kind.in_([OpKind.PLACE, OpKind.REPLACE]),
        LedgerOp.finished_at > start,
        LedgerOp.finished_at <= end,
    )
    renamed = select(Torrent.id).where(
        Torrent.renamed_at > start, Torrent.renamed_at <= end
    )
    async with AsyncSessionLocal() as session:
        return bool(await session.scalar(select(placed.exists() | renamed.exists())))


async def jellyfin_job() -> None:
    if writer.locked():
        return
    async with writer:
        cfg = load()
        if not cfg.enabled or not (cfg.periodic or cfg.after_download):
            return
        now = time()
        # Let Jellyfin discover the new files and finish its own metadata fetch first.
        cutoff = now - 600
        downloaded = cfg.after_download and await _downloaded(
            cfg.downloads_since, cutoff
        )
        periodic = cfg.periodic and now >= cfg.next_scan
        if not (downloaded or periodic or 0 < cfg.retry_at <= now):
            return
        try:
            result = await scan(cfg)
        except REMOTE_ERRORS as exc:
            logger.warning("Jellyfin scan failed: %s", type(exc).__name__)
            result = Result(failed=1)
        else:
            logger.info("Jellyfin scan: %s", result)
        if periodic:
            cfg.next_scan = now + cfg.interval_hours * 3600
        if downloaded:
            cfg.downloads_since = cutoff
            cfg.attempts = 0
        # A new file may not yet have appeared even when the library scan succeeded.
        if downloaded or result.pending or result.failed:
            cfg.retry_at = now + (3600, 21600, 86400)[min(cfg.attempts, 2)]
            cfg.attempts += 1
        else:
            cfg.attempts = 0
            cfg.retry_at = 0
        cfg.save()
