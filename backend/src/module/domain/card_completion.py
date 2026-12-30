"""When the homepage card counts an episode done.

The database decides done; the last downloader scan may only take a done
episode away, and only for a break it saw after the database learned the
episode was there. With PikPak the episode is there while the official video
the ledger holds is: a download of it that runs or failed takes nothing
away. Pure data: no session, no network.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType

from module.domain.ledger_states import AttemptState

# A downloader state that says the files of a done episode are gone or its
# task failed: PikPak's error and missing (pikpak/tasks.py normalize_task_state),
# qBittorrent's error and missingFiles. In-progress states are never here:
# the database already says whether a download finished, and PikPak's task
# list lags it by 1-2 minutes.
CLOUD_BROKEN_STATES = frozenset({"error", "missing", "missingFiles"})

# The done_since of an episode no scan may take away (a file the owner kept),
# or of a complete attempt that recorded no finish time.
KNOWN_LONG_AGO = datetime.min


@dataclass(frozen=True)
class EpisodeFacts:
    """What the database says of one episode of a card."""

    key: str | None
    """What the downloader answers it by (``TrackedTorrent.key``); None when
    no scan may take it away: a kept file, a slot with no active release, a
    video none of the downloader's tasks is known to be of."""
    done_since: datetime | None
    """Naive UTC time the database learned the episode is there; None when
    it is not."""
    newer: EpisodeFacts | None = None
    """A later download of the same torrent that is complete and not placed
    yet: the episode is there while either is."""


@dataclass(frozen=True)
class CloudObservation:
    """What the last scan that read one key saw of it."""

    state: str
    """The downloader's state of it."""
    started_at: datetime
    """Naive UTC, when that scan started, before it read anything."""


CloudSnapshot = Mapping[str, CloudObservation]
"""``EpisodeFacts.key`` -> what the last scan that read it saw. The keys are
exact: PikPak's IDs differ by case."""


def after_scan(
    snapshot: CloudSnapshot,
    scanned: Iterable[str],
    states: Mapping[str, str],
    started_at: datetime,
) -> CloudSnapshot:
    """The snapshot once a scan of the keys ``scanned``, started at
    ``started_at``, read ``states``. A scanned key becomes what this scan saw,
    or nothing when the downloader holds no task of it. Every other key
    keeps what an earlier scan saw, with that scan's time: a card disabled
    for a while is not scanned, and its known error must still be on it
    when it comes back. A state of a key outside ``scanned`` is ignored:
    PikPak reports the hash of every task, but resolves files only for the
    torrents asked."""
    asked = set(scanned)
    kept = {key: seen for key, seen in snapshot.items() if key not in asked}
    fresh = {key: CloudObservation(states[key], started_at) for key in asked if key in states}
    return MappingProxyType(kept | fresh)


def naive_utc(moment: datetime) -> datetime:
    """``moment`` as the naive UTC value SQLite stores."""
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def done_since(
    *,
    downloaded: bool,
    renamed_at: datetime | None,
    newest_state: AttemptState | None,
    newest_finished_at: datetime | None,
) -> datetime | None:
    """When the database learned the episode is there: renamed, else the newest
    attempt complete. Not downloaded (a re-download, a send that never went
    out) is never done."""
    if not downloaded:
        return None
    if renamed_at is not None:
        return naive_utc(renamed_at)
    if newest_state is AttemptState.COMPLETE:
        return naive_utc(newest_finished_at) if newest_finished_at else KNOWN_LONG_AGO
    return None


def shows_done(episode: EpisodeFacts, snapshot: CloudSnapshot) -> bool:
    """The database decides done; a scan newer than that fact may only take
    it away, when it saw the episode's key broken."""
    if episode.newer is not None and shows_done(episode.newer, snapshot):
        return True
    if episode.done_since is None:
        return False
    seen = snapshot.get(episode.key) if episode.key is not None else None
    if seen is None or seen.started_at <= episode.done_since:
        return True
    return seen.state not in CLOUD_BROKEN_STATES
