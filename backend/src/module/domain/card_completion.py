"""When the homepage card counts an episode done.

The database decides done; the last downloader scan may only take a done
episode away, and only for a break it saw after the database learned the
episode was there. Pure data: no session, no network.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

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

    hash: str | None
    """Lowercase hash of the torrent that stands for it; None for a kept file
    or a slot with no active release."""
    done_since: datetime | None
    """Naive UTC time the database learned the episode is there; None when
    it is not."""


@dataclass(frozen=True)
class CloudSnapshot:
    """One finished scan of the downloader."""

    started_at: datetime
    """Naive UTC, taken before the scan read anything."""
    states: Mapping[str, str]
    """Lowercase hash -> downloader state."""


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


def shows_done(episode: EpisodeFacts, snapshot: CloudSnapshot | None) -> bool:
    """The database decides done; a scan newer than that fact may only take
    it away, when it saw the episode's hash broken."""
    if episode.done_since is None:
        return False
    if snapshot is None or episode.hash is None or snapshot.started_at <= episode.done_since:
        return True
    return snapshot.states.get(episode.hash) not in CLOUD_BROKEN_STATES
