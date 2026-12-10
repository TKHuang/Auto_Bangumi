"""The card exists to show PikPak errors at a glance, the moment the page
opens: the database decides an episode done, and the last downloader scan
may only take a done episode away. Every combination of the database's
facts, the scan's age and the downloader's state, against the rules of
``.claude/skills/card-status`` (one test per model rule)."""

import itertools
from datetime import datetime, timedelta, timezone

from module.domain.card_completion import (
    CLOUD_BROKEN_STATES,
    KNOWN_LONG_AGO,
    CloudObservation,
    EpisodeFacts,
    after_scan,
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
        snapshot = {} if started_at is None else after_scan(
            {}, [HASH], {} if state is None else {HASH: state}, started_at
        )
        yield since, started_at, state, shows_done(EpisodeFacts(HASH, since), snapshot)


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
    stale = [shown for since, started_at, _, shown in CASES
             if since is not None and started_at is not None and started_at <= since]
    assert stale and all(stale)


def test_only_a_broken_state_takes_a_done_episode_away():
    """BreakStaysShown, and the witness NeverHidden failing: a newer scan
    that saw the hash broken hides it; an in-progress or finished state never
    does, because PikPak's task list lags the database."""
    newer = [(state, shown) for since, started_at, state, shown in CASES
             if since is not None and started_at is not None and started_at > since]
    assert {state for state, _ in newer} == set(STATES)
    for state, shown in newer:
        assert shown == (state not in CLOUD_BROKEN_STATES), state


def test_without_a_snapshot_the_database_decides():
    assert all(shown == (since is not None) for since, started_at, _, shown in CASES if started_at is None)


def test_a_kept_file_is_never_taken_away():
    """A file the owner kept has no hash: no scan reaches it."""
    broken = after_scan({}, [HASH], {HASH: "error"}, T0 + timedelta(days=1))
    assert shows_done(EpisodeFacts(None, KNOWN_LONG_AGO), broken)
    assert not shows_done(EpisodeFacts(None, None), broken)


OTHER = "def456"
SEEN = T0 + timedelta(minutes=10)
LATER = T0 + timedelta(minutes=20)


def test_a_hash_left_out_of_a_scan_keeps_what_an_earlier_scan_saw():
    """BreakStaysShown through a scan that does not read the hash (its card
    disabled for a while): the error and the time of the scan that saw it
    stay, so the card shows it again the moment it comes back."""
    broken = after_scan({}, [HASH, OTHER], {HASH: "error", OTHER: "completed"}, SEEN)

    for scanned in ([OTHER], []):
        kept = after_scan(broken, scanned, {OTHER: "completed", HASH: "completed"}, LATER)

        assert kept[HASH] == CloudObservation("error", SEEN)
        assert not shows_done(EpisodeFacts(HASH, T0), kept)


def test_a_hash_read_again_is_what_that_scan_saw():
    broken = after_scan({}, [HASH], {HASH: "missing"}, SEEN)

    healthy = after_scan(broken, [HASH.upper()], {HASH.upper(): "completed"}, LATER)
    gone = after_scan(broken, [HASH], {}, LATER)

    assert healthy == {HASH: CloudObservation("completed", LATER)}
    assert shows_done(EpisodeFacts(HASH, T0), healthy)
    assert gone == {} and shows_done(EpisodeFacts(HASH, T0), gone)


def test_a_kept_error_older_than_the_database_never_hides():
    """NoStaleTakeaway with a kept observation: an episode re-downloaded and
    done after the scan that saw its old task broken counts, however many
    scans left the hash out since."""
    kept = after_scan(after_scan({}, [HASH], {HASH: "error"}, SEEN), [], {}, LATER)

    assert shows_done(EpisodeFacts(HASH, LATER), kept)
    assert shows_done(EpisodeFacts(HASH, SEEN), kept)
    assert not shows_done(EpisodeFacts(HASH, T0), kept)


def test_a_state_of_a_hash_not_asked_is_ignored():
    """PikPak reports every task but resolves files only for the hashes
    asked: its unresolved completed of a disabled card's hash never clears
    that hash's known missing."""
    broken = after_scan({}, [HASH], {HASH: "missing"}, SEEN)

    after = after_scan(broken, [OTHER], {OTHER: "completed", HASH: "completed"}, LATER)

    assert after == {HASH: CloudObservation("missing", SEEN), OTHER: CloudObservation("completed", LATER)}
