"""Combine saved torrent rows with the downloader's live state for the UI."""

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from module.conf import settings
from module.domain.card_completion import CLOUD_BROKEN_STATES, done_since
from module.domain.ledger_states import AttemptState
from module.domain.models.ledger import DownloadAttempt
from module.domain.models.torrent import Torrent, TorrentState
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
    """Each visible row of the bangumi with its status. The database is read
    first, back to back, and PikPak's task list after it: from the owner's
    Download until the episode is done the database alone places the row
    (queued, its live attempt, done as the homepage card counts it), so a
    task list that does not show the new task yet, or still shows an old
    broken one, never makes a re-download read ``missing``."""
    db_torrents = await TorrentRepository(session).get_visible_by_bangumi(bangumi_id)
    if not db_torrents:
        return []
    ids = [t.id for t in db_torrents]
    newest = await LedgerRepository(session).newest_attempts(ids) if ledger_enabled(settings) else {}
    waiting = await _waiting(session, db_torrents, newest)
    online_torrents, downloader_error = await _online_torrents(
        create_downloader(settings), db_torrents, f"bangumi={bangumi_id}"
    )
    online_by_hash = _by_hash(online_torrents)
    return [
        _row_status(
            db_t, waiting.get(db_t.id), newest.get(db_t.id),
            online_by_hash.get(db_t.hash.lower()) if db_t.hash else None, downloader_error,
        )
        for db_t in db_torrents
    ]


def _row_status(
    db_t, waiting: dict[str, Any] | None, attempt: DownloadAttempt | None, online, downloader_error: str | None
) -> dict[str, Any]:
    """One row of the Torrents list, by the first that applies: the next
    dispatch sends it (``waiting``); its newest attempt is live (``submitting``
    reads ``queued``, a running one what the task list says unless that is
    missing or broken, else ``downloading``); the task list; the downloader
    unreachable; done as the homepage card counts it (``done_since``), else
    ``missing``."""
    row = {"id": db_t.id, "name": db_t.name, "url": db_t.url, "downloaded": db_t.downloaded, "hash": db_t.hash}
    state = AttemptState(attempt.state) if attempt is not None else None
    if waiting is not None:
        return row | {"progress": 0} | waiting
    if state is AttemptState.SUBMITTING:
        return row | {"status": "queued", "progress": 0}
    if state in (AttemptState.DOWNLOADING, AttemptState.INVENTORYING) and (
        online is None or online.state in CLOUD_BROKEN_STATES
    ):
        return row | {"status": "downloading", "progress": 0}
    if online is not None:
        return row | {"status": online.state, "progress": online.progress, "hash": online.hash}
    if downloader_error is not None:
        return _unreachable(db_t, downloader_error)
    done = done_since(
        downloaded=db_t.downloaded, renamed_at=db_t.renamed_at, newest_state=state,
        newest_finished_at=attempt.finished_at if attempt is not None else None,
    )
    return row | ({"status": "archived", "progress": 1.0} if done is not None else {"status": "missing", "progress": 0})


async def _waiting(
    session: AsyncSession, torrents: list[Torrent], newest: dict[int, DownloadAttempt]
) -> dict[int, dict[str, Any]]:
    """With PikPak, of ``torrents`` the rows the next dispatch sends
    (``get_sendable``): they read ``queued``, whatever an older task of their
    hash says; or ``refused``, with the cloud's words, once the cloud refused
    the send of their newest attempt (no task was made; the next refresh,
    or Download, sends it again). A collection the owner asked for whose send
    was refused is not sent again by itself and reads ``refused`` too.
    ``newest``: each row's newest attempt."""
    if not ledger_enabled(settings):
        return {}
    sendable = {t.id for t in await TorrentRepository(session).get_sendable()}
    waiting: dict[int, dict[str, Any]] = {}
    for torrent in torrents:
        attempt = newest.get(torrent.id)
        note = InventoryNote.read(attempt.problem_detail) if attempt is not None else None
        refused = (attempt is not None and AttemptState(attempt.state) is AttemptState.FAILED
                   and note.submit == NOT_SENT)
        held = refused and torrent.state == TorrentState.QUEUED and torrent.downloaded
        if refused and (held or torrent.id in sendable):
            waiting[torrent.id] = {"status": "refused", "refusal": note.message}
        elif torrent.id in sendable:
            waiting[torrent.id] = {"status": "queued"}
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
