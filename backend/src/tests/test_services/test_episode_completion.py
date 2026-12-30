"""The bangumi card counts episodes, not torrents: releases of one episode
(a retired v1, a held duplicate, a standby) count once, and the episode is
downloaded when its active release is. A torrent in no slot counts on its own.
The card exists to show PikPak errors at a glance: a scan newer than the
database's fact takes a done episode away when it saw it broken."""

from datetime import datetime, timedelta

import pytest

from module.domain.card_completion import after_scan
from module.domain.episode_versions import HoldReason
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapStep,
    SwapTrigger,
)
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.repositories.torrent import TorrentRepository
from module.services import card_status
from tests.test_services.test_version_swap import (  # noqa: F401
    V1_HASH,
    V2_HASH,
    base_path,
    world,
)

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 12, 1)


class Library:
    def __init__(self, session):
        self.session = session
        self.torrents: dict[str, Torrent] = {}

    async def bangumi(self, title: str, **fields) -> Bangumi:
        series = Series(canonical_title=title, normalized_title=title, season=1, root_path=f"B/{title}")
        self.session.add(series)
        await self.session.flush()
        bangumi = Bangumi(series_id=series.id, group_name="g", **fields)
        self.session.add(bangumi)
        await self.session.flush()
        return bangumi

    async def torrent(self, bangumi: Bangumi, hash_: str, **fields) -> Torrent:
        values = dict(
            name=hash_, url=hash_, downloaded=True, renamed_at=T0,
            pikpak_cloud_path=f"B/{bangumi.id}/Season 1",
        )
        values.update(fields)
        torrent = Torrent(bangumi_id=bangumi.id, hash=hash_, **values)
        self.session.add(torrent)
        await self.session.flush()
        self.torrents[hash_] = torrent
        return torrent

    async def slot(
        self, bangumi: Bangumi, key: str, members: list[tuple[Torrent, MemberFileState, HoldReason | None]],
        active: int | None = 0,
    ) -> EpisodeSlot:
        slot = EpisodeSlot(series_id=bangumi.series_id, season=1, episode_key=key, official_name=key)
        self.session.add(slot)
        await self.session.flush()
        rows = [
            SlotMember(
                slot_id=slot.id, torrent_id=torrent.id, title_key="t", group_key="g",
                shape="single", file_state=state, hold_reason=hold, first_seen_at=T0,
            )
            for torrent, state, hold in members
        ]
        self.session.add_all(rows)
        await self.session.flush()
        slot.active_member_id = rows[active].id if active is not None else None
        await self.session.commit()
        return slot


READY, TRASHED = MemberFileState.READY, MemberFileState.TRASHED


async def _cards(session, status: dict[str, str]):
    """What the cards read after a scan that saw ``status``: {id: (torrent_count,
    episode_count)} and {id: completed} from /get/all, and the hashes the
    scan resolves files for."""
    from module.api.v1 import bangumi as bangumi_api

    async def scan():
        return status

    assert await card_status.CLOUD_STATUS.refresh(status, scan)
    cards = await bangumi_api.get_all_data(session=session)
    counts = {b.id: (b.torrent_count, b.episode_count) for b in cards}
    completed = {b.id: b.completed_count for b in cards if b.completed_count is not None}
    return counts, completed, set(await card_status.done_downloads(session))


async def test_switched_movie_shows_one_of_one(db_session):
    """Prod #23: a conflict_resolve swap put v2 under the name and trashed
    v1, whose task the downloader now reports missing."""
    lib = Library(db_session)
    movie = await lib.bangumi("纯洁庞克 发条少女")
    v1 = await lib.torrent(movie, "aaa1")
    v2 = await lib.torrent(movie, "aaa2")
    await lib.slot(movie, "MOVIE", [(v1, TRASHED, None), (v2, READY, None)], active=1)

    counts, completed, asked = await _cards(db_session, {"aaa1": "missing", "aaa2": "completed"})

    assert counts[movie.id] == (2, 1)
    assert completed[movie.id] == 1
    assert asked == {"aaa2"}


async def test_held_or_standby_duplicate_counts_once(db_session):
    """Prod #43 and #89: a second release of an episode is held
    (parse_disagree) or stands by beside the active one, its file still there."""
    lib = Library(db_session)
    show = await lib.bangumi("Show")
    e1 = await lib.torrent(show, "b01")
    e1v2 = await lib.torrent(show, "b01v2")
    e5 = await lib.torrent(show, "b05")
    dup = await lib.torrent(show, "b04dup", rename_status="conflict")
    await lib.slot(show, "E01", [(e1v2, READY, None), (e1, READY, None)])
    await lib.slot(show, "E05", [(e5, READY, None), (dup, READY, HoldReason.PARSE_DISAGREE)])

    status = {h: "completed" for h in ("b01", "b01v2", "b05", "b04dup")}
    counts, completed, asked = await _cards(db_session, status)

    assert counts[show.id] == (4, 2)
    assert completed[show.id] == 2
    assert asked == {"b01v2", "b05"}


@pytest.mark.parametrize("state", [
    "downloading", "stalledDL", "queuedDL", "metaDL", "forcedDL", "checkingDL",
    "allocating", "pausedDL", "stoppedDL", "missingFiles",
])
async def test_new_episode_still_downloading_is_not_done(db_session, state):
    """E02 was just accepted by the downloader: the submit marks it
    downloaded, and the downloader says it is not finished."""
    lib = Library(db_session)
    show = await lib.bangumi("Show")
    e1 = await lib.torrent(show, "c01")
    e2 = await lib.torrent(show, "c02", downloaded=False, renamed_at=None)
    await lib.slot(show, "E01", [(e1, READY, None)])
    await TorrentRepository(db_session).mark_downloaded_by_hash("c02", show.id)
    await db_session.commit()
    assert e2.downloaded

    counts, completed, asked = await _cards(db_session, {"c01": "completed", "c02": state})

    assert counts[show.id] == (2, 2)
    assert completed[show.id] == 1
    assert asked == {"c01"}


@pytest.mark.parametrize(
    "state", ["completed", "uploading", "stalledUP", "queuedUP", "stoppedUP", "pausedUP"]
)
async def test_a_seeding_download_counts_once_renamed(db_session, state):
    """The database decides done: a torrent the downloader seeds counts once
    the renamer renamed it, never on the downloader's word (an old task of a
    re-downloaded hash says completed too)."""
    lib = Library(db_session)
    show = await lib.bangumi("Show")
    torrent = await lib.torrent(show, "j01", renamed_at=None)
    await db_session.commit()

    _, completed, _ = await _cards(db_session, {"j01": state})
    assert completed[show.id] == 0

    torrent.renamed_at = card_status.utc_naive_now()
    await db_session.commit()
    _, completed, _ = await _cards(db_session, {"j01": state})
    assert completed[show.id] == 1


async def test_a_renamed_torrent_the_downloader_no_longer_holds_counts(db_session):
    lib = Library(db_session)
    show = await lib.bangumi("Show")
    await lib.torrent(show, "k01")
    await lib.torrent(show, "k02", renamed_at=None)
    await db_session.commit()

    _, completed, asked = await _cards(db_session, {})

    assert asked == {"k01"}
    assert completed[show.id] == 1


async def test_upgrade_in_flight_keeps_the_episode_done(db_session):
    """v1 holds the name while v2 downloads into the same slot."""
    lib = Library(db_session)
    show = await lib.bangumi("Show")
    v1 = await lib.torrent(show, "d01")
    v2 = await lib.torrent(show, "d01v2", renamed_at=None)
    await lib.slot(show, "E01", [(v1, READY, None), (v2, MemberFileState.PENDING, None)])

    counts, completed, _ = await _cards(db_session, {"d01": "completed", "d01v2": "downloading"})

    assert counts[show.id] == (2, 1)
    assert completed[show.id] == 1


async def test_slot_with_no_active_release_is_not_done(db_session):
    lib = Library(db_session)
    show = await lib.bangumi("Show")
    held = await lib.torrent(show, "e01")
    await lib.slot(show, "E01", [(held, READY, HoldReason.MULTI_CANDIDATES)], active=None)

    counts, completed, asked = await _cards(db_session, {"e01": "completed"})

    assert counts[show.id] == (1, 1)
    assert completed[show.id] == 0
    assert asked == set()


@pytest.mark.parametrize("state", ["missing", "error"])
async def test_active_release_gone_from_downloader_is_not_done(db_session, state):
    lib = Library(db_session)
    show = await lib.bangumi("Show")
    e1 = await lib.torrent(show, "f01")
    await lib.slot(show, "E01", [(e1, READY, None)])

    _, completed, _ = await _cards(db_session, {"f01": state})

    assert completed[show.id] == 0


async def test_excluded_active_release_does_not_stand_for_the_episode(db_session):
    """Activating a pending rule excluded the active release A and kept its
    slot membership; B, retired, is the episode's only visible release."""
    lib = Library(db_session)
    show = await lib.bangumi("Show")
    a = await lib.torrent(show, "l-a", state=TorrentState.EXCLUDED)
    b = await lib.torrent(show, "l-b")
    await lib.slot(show, "E01", [(a, READY, None), (b, TRASHED, None)])

    counts, completed, asked = await _cards(db_session, {"l-a": "completed", "l-b": "missing"})

    assert counts[show.id] == (1, 1)
    assert completed[show.id] == 0
    assert asked == set()


async def test_torrents_in_no_slot_count_one_each(db_session):
    """A batch and the torrents of a path_override rule are not managed."""
    lib = Library(db_session)
    batch = await lib.bangumi("Batch")
    await lib.torrent(batch, "g-batch")
    custom = await lib.bangumi("Custom", path_override="/custom")
    for n in range(3):
        await lib.torrent(custom, f"g{n}", downloaded=n != 2)
    await db_session.commit()

    counts, completed, _ = await _cards(db_session, {})

    assert counts[batch.id] == (1, 1) and completed[batch.id] == 1
    assert counts[custom.id] == (3, 3) and completed[custom.id] == 2


async def test_excluded_torrents_count_nowhere(db_session):
    lib = Library(db_session)
    show = await lib.bangumi("Show")
    e1 = await lib.torrent(show, "h01")
    await lib.torrent(show, "h-excluded", state=TorrentState.EXCLUDED, name="", url="")
    await lib.slot(show, "E01", [(e1, READY, None)])

    counts, completed, asked = await _cards(db_session, {"h01": "completed"})

    assert counts[show.id] == (1, 1)
    assert completed[show.id] == 1
    assert asked == {"h01"}


async def test_slot_shared_by_two_bangumi_counts_for_each(db_session):
    """Two rules of one series both have a release of E01; the other rule's
    release holds the name, so the episode is there for both cards."""
    lib = Library(db_session)
    a = await lib.bangumi("Shared")
    b = Bangumi(series_id=a.series_id, group_name="other")
    db_session.add(b)
    await db_session.flush()
    mine = await lib.torrent(a, "i-a")
    theirs = await lib.torrent(b, "i-b")
    await lib.slot(a, "E01", [(mine, READY, None), (theirs, READY, None)])

    counts, completed, asked = await _cards(db_session, {"i-a": "completed", "i-b": "completed"})

    assert counts[a.id] == (1, 1) and counts[b.id] == (1, 1)
    assert completed[a.id] == 1 and completed[b.id] == 1
    assert asked == {"i-a"}


async def test_after_a_conflict_resolve_swap_runs_through(world):  # noqa: F811
    """The swap the owner started with "use this one" ends done: v2 holds
    the name, v1's file is in the recycle bin and its task reads missing."""
    swap_id = await world.start("v2", SwapTrigger.CONFLICT_RESOLVE)
    await world.service().drive(swap_id)
    assert (await world.swap(swap_id)).step == SwapStep.DONE

    bangumi_id = world.torrents["v1"].bangumi_id
    counts, completed, asked = await _cards(
        world.session, {V1_HASH: "missing", V2_HASH: "completed"}
    )

    assert counts[bangumi_id] == (2, 1)
    assert completed[bangumi_id] == 1
    assert asked == {V2_HASH}


async def test_a_scan_older_than_the_rename_never_hides_the_episode(db_session):
    """The scan saw the old task broken; the episode was downloaded again and
    renamed after the scan started: the card counts it until a newer scan."""
    lib = Library(db_session)
    show = await lib.bangumi("Show")
    await lib.torrent(show, "m01", renamed_at=T0)
    await db_session.commit()
    card_status.CLOUD_STATUS.snapshot = after_scan({}, ["m01"], {"m01": "error"}, T0 - timedelta(minutes=5))
    from module.api.v1 import bangumi as bangumi_api

    [card] = await bangumi_api.get_all_data(session=db_session)

    assert card.completed_count == 1


@pytest.mark.parametrize("state", ["downloading", "stalledDL", "unknown"])
async def test_a_newer_scan_that_sees_it_in_progress_never_hides_it(db_session, state):
    """PikPak's task list lags the database by 1-2 minutes: only a broken
    state takes a done episode away."""
    lib = Library(db_session)
    show = await lib.bangumi("Show")
    await lib.torrent(show, "n01")
    await db_session.commit()

    _, completed, _ = await _cards(db_session, {"n01": state})

    assert completed[show.id] == 1
