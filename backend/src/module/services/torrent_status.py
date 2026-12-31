"""Combine saved torrent rows with the downloader's live state for the UI.

With PikPak a row is what its newest download attempt is: the attempt's
state, refined only by the attempt's own task. The hash names a task only for
a row from before the ledger, and for qBittorrent."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from module.conf import settings
from module.domain.card_completion import CLOUD_BROKEN_STATES, done_since
from module.domain.ledger_states import AttemptProblem, AttemptState, speaks_for_row
from module.domain.models.ledger import DownloadAttempt
from module.domain.models.torrent import Torrent, TorrentState
from module.domain.value_objects import TrackedTorrent
from module.repositories.ledger import LedgerRepository
from module.repositories.torrent import TorrentRepository
from module.services.attempt_note import refusal
from module.services.downloader.factory import create_downloader
from module.services.downloader.interface import TorrentInfo
from module.services.ledger_runtime import ledger_enabled

logger = logging.getLogger(__name__)


async def _online_torrents(
    downloader, tracked: Sequence[TrackedTorrent], owner: str
) -> tuple[list, str | None]:
    """The downloader's state of ``tracked``, or the error it raised.

    Downloader queries can fail (auth issues, rate-limit cooldown, network).
    Callers then show DB-only state with a "downloader_unreachable" marker
    instead of a 500: the user still wants to see what was collected, and
    the error message can guide them to fix their downloader config.
    """
    try:
        online = await downloader.torrents_info(tracked, status_filter="all")
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        logger.warning("[bangumi] torrent status fetch failed for %s: %s", owner, error)
        return [], error
    return online, None


def _by_key(online_torrents: list) -> dict[str, TorrentInfo]:
    """{``TorrentInfo.key``: the first online torrent with it}."""
    by_key: dict[str, TorrentInfo] = {}
    for online in online_torrents:
        by_key.setdefault(online.key, online)
    return by_key


@dataclass(frozen=True)
class _Ledger:
    """What the file ledger says of the rows; empty with qBittorrent."""

    newest: dict[int, DownloadAttempt]
    waiting: dict[int, dict[str, Any]]
    tracked: dict[int, TrackedTorrent]
    library: dict[int, set[int | None]]
    """By torrent, the attempts its official videos came from."""
    single_file: set[int]
    """Attempts whose task's root is the downloaded file itself."""

    def attempt(self, torrent: Torrent) -> DownloadAttempt | None:
        """The torrent's newest attempt; None for one from before the ledger."""
        found = self.newest.get(torrent.id)
        return None if found is None or AttemptState(found.state) is AttemptState.LEGACY else found

    def own_task(self, torrent: Torrent, by_key: dict[str, TorrentInfo]) -> TorrentInfo | None:
        """The downloader's answer that speaks for the torrent. A complete
        download whose root PikPak no longer has says nothing when that root
        was only the folder it arrived in, or when the library has the video
        of another download of the torrent. For a torrent from before the
        ledger PikPak's files are matched by name, which a new season or
        offset changes: one not found says nothing when the library has its
        video, known by its file ID."""
        attempt = self.attempt(torrent)
        if attempt is None:
            online = by_key.get(torrent.hash.lower()) if torrent.hash else None
            lost = online is not None and online.state in CLOUD_BROKEN_STATES
            return None if lost and torrent.id in self.library else online
        if torrent.id not in self.tracked:
            return None
        online = by_key.get(self.tracked[torrent.id].key)
        if online is None or online.state not in CLOUD_BROKEN_STATES or (
                AttemptState(attempt.state) is not AttemptState.COMPLETE):
            return online
        others = self.library.get(torrent.id, set()) - {attempt.id}
        return None if others or attempt.id not in self.single_file else online


async def _read_ledger(session: AsyncSession, torrents: list[Torrent]) -> _Ledger:
    ids = [t.id for t in torrents]
    rows = TorrentRepository(session)
    newest = await LedgerRepository(session).newest_attempts(ids)
    return _Ledger(newest, await _waiting(session, torrents, newest), await rows.tracked_downloads(torrents, newest),
                   await rows.official_sources(ids), await rows.single_file_attempts([a.id for a in newest.values()]))


async def bangumi_torrent_status(
    session: AsyncSession, bangumi_id: int
) -> list[dict[str, Any]]:
    """Each visible row of the bangumi with its status (``_with_status``)."""
    db_torrents = await TorrentRepository(session).get_visible_by_bangumi(bangumi_id)
    return await _with_status(session, db_torrents, f"bangumi={bangumi_id}")


async def rss_torrent_status(session: AsyncSession, rss_id: int) -> list[dict[str, Any]]:
    """Each visible row of the feed with its status (``_with_status``)."""
    db_torrents = await TorrentRepository(session).get_visible_by_rss(rss_id)
    return await _with_status(session, db_torrents, f"rss={rss_id}")


async def _with_status(
    session: AsyncSession, db_torrents: list[Torrent], owner: str
) -> list[dict[str, Any]]:
    """Each of ``db_torrents``, just read, with its status; ``owner`` names
    them in the log. The database is read first, back to back, and the task
    list after it: from the owner's Download until the episode is done the
    database alone places the row (queued, its live attempt, done), so a
    task list that does not show the new task yet, or still shows an older
    one, never makes a re-download read ``missing`` or ``completed``."""
    if not db_torrents:
        return []
    if ledger_enabled(settings):
        ledger = await _read_ledger(session, db_torrents)
        tracked = list(ledger.tracked.values())
    else:
        ledger = _Ledger({}, {}, {}, {}, set())
        tracked = TorrentRepository.tracked(db_torrents)
    online_torrents, downloader_error = await _online_torrents(create_downloader(settings), tracked, owner)
    by_key = _by_key(online_torrents)
    return [_row_status(db_t, ledger, ledger.own_task(db_t, by_key), downloader_error) for db_t in db_torrents]


def _row_status(
    db_t: Torrent, ledger: _Ledger, online: TorrentInfo | None, downloader_error: str | None
) -> dict[str, Any]:
    """One row of the Torrents list, by the first that applies: the next
    dispatch sends it (``waiting``); its newest attempt is being sent
    (``queued``), runs (its task's state, ``downloading`` while the list does
    not show the task) or failed after it was sent (``error``); ``online``
    (``_Ledger.own_task``); the downloader unreachable; sent and not held yet
    (``queued``); done as the homepage card counts it (``done_since``, or the
    library has a video of it), else ``missing``. An attempt that is over says
    nothing of a row queued again since. A download whose task the owner
    removed (``task_gone``) did not fail: it is just not there."""
    row = {"id": db_t.id, "name": db_t.name, "url": db_t.url, "downloaded": db_t.downloaded, "hash": db_t.hash}
    attempt = ledger.attempt(db_t)
    state = AttemptState(attempt.state) if attempt is not None else None
    if db_t.id in ledger.waiting:
        return row | {"progress": 0} | ledger.waiting[db_t.id]
    if state is AttemptState.SUBMITTING:
        return row | {"status": "queued", "progress": 0}
    if state in (AttemptState.DOWNLOADING, AttemptState.INVENTORYING) and online is None:
        return row | {"status": "downloading", "progress": 0}
    if state is AttemptState.FAILED and attempt.problem != AttemptProblem.TASK_GONE and (
            speaks_for_row(state, newest=True, downloaded=db_t.downloaded)):
        return row | {"status": "error", "progress": 0}
    if online is not None and state not in (AttemptState.FAILED, AttemptState.ABANDONED):
        return row | {"status": online.state, "progress": online.progress, "hash": online.hash}
    if downloader_error is not None:
        return row | {"status": "downloader_unreachable", "progress": 0, "downloader_error": downloader_error}
    if db_t.state == TorrentState.DOWNLOADING and not db_t.downloaded:
        # Sent to qBittorrent, which has not the torrent yet.
        return row | {"status": "queued", "progress": 0}
    done = db_t.id in ledger.library or done_since(
        downloaded=db_t.downloaded, renamed_at=db_t.renamed_at, newest_state=state,
        newest_finished_at=attempt.finished_at if attempt is not None else None,
    ) is not None
    return row | ({"status": "archived", "progress": 1.0} if done else {"status": "missing", "progress": 0})


async def _waiting(
    session: AsyncSession, torrents: list[Torrent], newest: dict[int, DownloadAttempt]
) -> dict[int, dict[str, Any]]:
    """Of ``torrents`` the rows the next dispatch sends
    (``get_sendable``): they read ``queued``, whatever an older download of
    them did; or ``refused``, with the cloud's words, once the cloud refused
    the send of their newest attempt (no task was made; the next refresh,
    or Download, sends it again). A collection the owner asked for whose send
    was refused is not sent again by itself and reads ``refused`` too.
    ``newest``: each row's newest attempt."""
    sendable = {t.id for t in await TorrentRepository(session).get_sendable()}
    waiting: dict[int, dict[str, Any]] = {}
    for torrent in torrents:
        attempt = newest.get(torrent.id)
        refused = None if attempt is None else refusal(attempt)
        held = torrent.state == TorrentState.QUEUED and torrent.downloaded
        if refused is not None and (held or torrent.id in sendable):
            waiting[torrent.id] = {"status": "refused", "refusal": refused}
        elif torrent.id in sendable:
            waiting[torrent.id] = {"status": "queued"}
    return waiting
