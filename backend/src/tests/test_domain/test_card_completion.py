"""The card exists to show PikPak errors at a glance, the moment the page
opens: the database decides an episode done, and the last downloader scan
may only take a done episode away. Every combination of the database's
facts, the scan's age and the downloader's state, against the rules of
``.claude/skills/card-status`` (one test per model rule)."""

import itertools
from datetime import datetime, timedelta, timezone
from types import MappingProxyType

from module.domain.card_completion import (
    CLOUD_BROKEN_STATES,
    KNOWN_LONG_AGO,
    CloudSnapshot,
    EpisodeFacts,
    done_since,
    shows_done,
)
from module.domain.ledger_states import AttemptState

T0 = datetime(2026, 12, 1, 12, 0, 0)
HASH = "abc123"
STATES = (None, "completed", "downloading", "stalledDL", "stalledUP", "error", "missing", "missingFiles")
SNAPSHOT_AGES = {
    "none": None,
    "older": T0 - timedelta(minutes=5),
    "same": T0,
    "newer": T0 + timedelta(minutes=5),
}


def _cases():
    for downloaded, renamed, newest, finished, age, state in itertools.product(
        (False, True),
        (False, True),
        (None, *AttemptState),
        (False, True),
        SNAPSHOT_AGES,
        STATES,
    ):
        since = done_since(
            downloaded=downloaded,
            renamed_at=T0 if renamed else None,
            newest_state=newest,
            newest_finished_at=T0 if finished else None,
        )
        started_at = SNAPSHOT_AGES[age]
        snapshot = None if started_at is None else CloudSnapshot(
            started_at, MappingProxyType({} if state is None else {HASH: state})
        )
        yield since, snapshot, state, shows_done(EpisodeFacts(HASH, since), snapshot)


CASES = list(_cases())


def test_the_database_decides_done():
    """Done is renamed, else the newest attempt complete, and never while the
    torrent is not downloaded (a re-download)."""
    for downloaded, renamed, newest in itertools.product((False, True), (False, True), (None, *AttemptState)):
        since = done_since(downloaded=downloaded, renamed_at=T0 if renamed else None,
                           newest_state=newest, newest_finished_at=T0)
        want = downloaded and (renamed or newest is AttemptState.COMPLETE)
        assert (since is not None) == want, (downloaded, renamed, newest)


def test_done_since_is_naive_utc():
    aware = datetime(2026, 12, 1, 20, 0, tzinfo=timezone(timedelta(hours=8)))
    assert done_since(downloaded=True, renamed_at=aware, newest_state=None,
                      newest_finished_at=None) == T0
    assert done_since(downloaded=True, renamed_at=None, newest_state=AttemptState.COMPLETE,
                      newest_finished_at=None) == KNOWN_LONG_AGO


def test_never_upgrades():
    """NeverUpgrades: the cloud never counts an episode the database says is
    not there, whatever its old task says (PikPak keeps the completed task of
    a re-downloaded hash)."""
    assert CASES
    assert all(not shown for since, _, _, shown in CASES if since is None)


def test_no_stale_takeaway():
    """NoStaleTakeaway: a scan that started before the database learned the
    episode was done never hides it."""
    stale = [shown for since, snap, _, shown in CASES
             if since is not None and snap is not None and snap.started_at <= since]
    assert stale and all(stale)


def test_only_a_broken_state_takes_a_done_episode_away():
    """BreakStaysShown, and the witness NeverHidden failing: a newer scan
    that saw the hash broken hides it; an in-progress or finished state never
    does, because PikPak's task list lags the database."""
    newer = [(state, shown) for since, snap, state, shown in CASES
             if since is not None and snap is not None and snap.started_at > since]
    assert {state for state, _ in newer} == set(STATES)
    for state, shown in newer:
        assert shown == (state not in CLOUD_BROKEN_STATES), state


def test_without_a_snapshot_the_database_decides():
    assert all(shown == (since is not None) for since, snap, _, shown in CASES if snap is None)


def test_a_kept_file_is_never_taken_away():
    """A file the owner kept has no hash: no scan reaches it."""
    broken = CloudSnapshot(T0 + timedelta(days=1), MappingProxyType({HASH: "error"}))
    assert shows_done(EpisodeFacts(None, KNOWN_LONG_AGO), broken)
    assert not shows_done(EpisodeFacts(None, None), broken)
