"""Combine saved torrent rows with the downloader's live state for the UI."""

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from module.conf import settings
from module.domain.ledger_states import AttemptState
from module.repositories.ledger import LedgerRepository
from module.repositories.torrent import TorrentRepository
from module.services.downloader.factory import create_downloader
from module.services.inbox import NOT_SENT, InventoryNote
from module.services.ledger_runtime import ledger_enabled

logger = logging.getLogger(__name__)


async def _online_torrents(
    downloader, db_torrents: list, owner: str
) -> tuple[list, str | None]:
    """The downloader's state of ``db_torrents``, or the error it raised.

    Downloader queries can fail (auth issues, rate-limit cooldown, network).
    Callers then show DB-only state with a "downloader_unreachable" marker
    instead of a 500: the user still wants to see what was collected, and
    the error message can guide them to fix their downloader config.
    """
    try:
        online = await downloader.torrents_info(
            TorrentRepository.tracked(db_torrents), status_filter="all"
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        logger.warning("[bangumi] torrent status fetch failed for %s: %s", owner, error)
        return [], error
    return online, None


def _by_hash(online_torrents: list) -> dict:
    """{lowercase hash: the first online torrent with it}."""
    by_hash: dict = {}
    for online in online_torrents:
        by_hash.setdefault(online.hash.lower(), online)
    return by_hash


def _unreachable(db_t, downloader_error: str) -> dict[str, Any]:
    return {
        "id": db_t.id, "name": db_t.name, "url": db_t.url,
        "downloaded": db_t.downloaded,
        "status": "downloader_unreachable",
        "progress": 0,
        "hash": db_t.hash,
        "downloader_error": downloader_error,
    }


async def bangumi_torrent_status(
    session: AsyncSession, bangumi_id: int
) -> list[dict[str, Any]]:
    torrent_repo = TorrentRepository(session)
    downloader = create_downloader(settings)

    db_torrents = await torrent_repo.get_visible_by_bangumi(bangumi_id)
    if not db_torrents:
        return []

    online_torrents, downloader_error = await _online_torrents(
        downloader, db_torrents, f"bangumi={bangumi_id}"
    )

    online_by_hash = _by_hash(online_torrents)
    waiting = await _waiting(session, {t.id for t in db_torrents})
    status_list = []
    for db_t in db_torrents:
        matched_online = online_by_hash.get(db_t.hash.lower()) if db_t.hash else None
        if db_t.id in waiting:
            status_list.append({
                "id": db_t.id, "name": db_t.name, "url": db_t.url,
                "downloaded": db_t.downloaded, "progress": 0, "hash": db_t.hash,
                **waiting[db_t.id],
            })
        elif matched_online:
            status_list.append({
                "id": db_t.id, "name": db_t.name, "url": db_t.url,
                "downloaded": db_t.downloaded, "status": matched_online.state,
                "progress": matched_online.progress, "hash": matched_online.hash,
            })
        elif downloader_error is not None:
            status_list.append(_unreachable(db_t, downloader_error))
        else:
            status = "archived" if db_t.renamed_at else "missing"
            status_list.append({
                "id": db_t.id, "name": db_t.name, "url": db_t.url,
                "downloaded": db_t.downloaded, "status": status,
                "progress": 1.0 if status == "archived" else 0,
                "hash": db_t.hash,
            })
    return status_list


async def _waiting(session: AsyncSession, torrent_ids: set[int]) -> dict[int, dict[str, Any]]:
    """With PikPak, of ``torrent_ids`` the rows the next dispatch sends
    (``get_sendable``): they read ``queued``, whatever an older task of their
    hash says; or ``refused``, with the cloud's words, once the cloud refused
    the send of their newest attempt (no task was made; the next refresh,
    or Download, sends it again)."""
    if not ledger_enabled(settings):
        return {}
    sendable = [t.id for t in await TorrentRepository(session).get_sendable() if t.id in torrent_ids]
    newest = await LedgerRepository(session).newest_attempts(sendable)
    waiting: dict[int, dict[str, Any]] = {}
    for torrent_id in sendable:
        attempt = newest.get(torrent_id)
        note = InventoryNote.read(attempt.problem_detail) if attempt is not None else None
        if attempt is not None and AttemptState(attempt.state) is AttemptState.FAILED and note.submit == NOT_SENT:
            waiting[torrent_id] = {"status": "refused", "refusal": note.message}
        else:
            waiting[torrent_id] = {"status": "queued"}
    return waiting


async def rss_torrent_status(session: AsyncSession, rss_id: int) -> list[dict]:
    torrent_repo = TorrentRepository(session)
    downloader = create_downloader(settings)

    db_torrents = await torrent_repo.get_visible_by_rss(rss_id)
    if not db_torrents:
        return []

    online_torrents, downloader_error = await _online_torrents(
        downloader, db_torrents, f"rss={rss_id}"
    )

    online_by_hash = _by_hash(online_torrents)
    status_list = []
    for db_t in db_torrents:
        matched_online = online_by_hash.get(db_t.hash.lower()) if db_t.hash else None
        if matched_online:
            status_list.append({
                "id": db_t.id, "name": db_t.name, "url": db_t.url,
                "downloaded": db_t.downloaded, "status": matched_online.state,
                "progress": matched_online.progress, "hash": matched_online.hash,
            })
        elif downloader_error is not None:
            status_list.append(_unreachable(db_t, downloader_error))
        else:
            status_list.append({
                "id": db_t.id, "name": db_t.name, "url": db_t.url,
                "downloaded": db_t.downloaded, "status": "missing",
                "progress": 0, "hash": db_t.hash,
            })
    return status_list
