"""Atomic bangumi merge transaction (spec §11.2)."""
import json

import pytest

from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.repositories.merge_history import BangumiMergeHistoryRepository
from module.services.bangumi_merge import BangumiMergeService

_grp_counter = 0


def _grp() -> str:
    global _grp_counter
    _grp_counter += 1
    return f"G{_grp_counter}"


async def _seed(db_session) -> tuple[Series, Bangumi, Bangumi]:
    s = Series(
        canonical_title="X", normalized_title="x", season=1,
        root_path="/p/X", pending_review=False, mikan_bangumi_id=42,
    )
    db_session.add(s)
    await db_session.flush()

    winner = Bangumi(
        group_name=_grp(),
        rss_link="", series_id=s.id, mikan_subgroup_id=370, active=True,
        observed_groups=json.dumps(["LoliHouse"]),
    )
    loser = Bangumi(
        group_name=_grp(),
        rss_link="", series_id=s.id, mikan_subgroup_id=371, active=True,
        observed_groups=json.dumps(["A&LoliHouse"]),
    )
    db_session.add_all([winner, loser])
    await db_session.flush()
    return s, winner, loser


@pytest.mark.integration
async def test_merge_moves_unique_torrents_to_winner(db_session):
    _, winner, loser = await _seed(db_session)
    t = Torrent(name="t1", url="u", hash="h-unique", bangumi_id=loser.id)
    db_session.add(t)
    await db_session.flush()

    svc = BangumiMergeService(db_session)
    history = await svc.merge(
        winner_id=winner.id, loser_id=loser.id,
        merge_reason="auto_migration", merged_by="auto_migration",
    )

    await db_session.refresh(t)
    assert t.bangumi_id == winner.id
    moved = json.loads(history.moved_torrent_ids)
    assert moved == [t.id]
    assert json.loads(history.dropped_torrents) == []


@pytest.mark.integration
async def test_merge_drops_torrents_that_would_violate_winner_unique(db_session):
    _, winner, loser = await _seed(db_session)
    db_session.add_all([
        Torrent(name="w", url="u", hash="h-conflict", bangumi_id=winner.id),
        Torrent(name="l", url="u", hash="h-conflict", bangumi_id=loser.id),
    ])
    await db_session.flush()

    svc = BangumiMergeService(db_session)
    history = await svc.merge(
        winner_id=winner.id, loser_id=loser.id,
        merge_reason="auto_migration", merged_by="auto_migration",
    )

    dropped = json.loads(history.dropped_torrents)
    assert len(dropped) == 1
    assert dropped[0]["hash"] == "h-conflict"
    assert dropped[0]["bangumi_id"] == loser.id


@pytest.mark.integration
async def test_merge_soft_deletes_loser_and_unions_observed_groups(db_session):
    _, winner, loser = await _seed(db_session)
    svc = BangumiMergeService(db_session)
    await svc.merge(
        winner_id=winner.id, loser_id=loser.id,
        merge_reason="auto_migration", merged_by="auto_migration",
    )
    await db_session.refresh(winner)
    await db_session.refresh(loser)
    assert loser.deleted is True
    assert loser.active is False
    assert set(json.loads(winner.observed_groups)) == {"LoliHouse", "A&LoliHouse"}


@pytest.mark.integration
async def test_merge_writes_full_history_row(db_session):
    _, winner, loser = await _seed(db_session)
    svc = BangumiMergeService(db_session)
    history = await svc.merge(
        winner_id=winner.id, loser_id=loser.id,
        merge_reason="mikan_id_match", merged_by="user:alice",
    )
    snap = json.loads(history.loser_snapshot)
    assert snap["id"] == loser.id
    assert snap["official_title"] == "X"
    assert history.merge_reason == "mikan_id_match"
    assert history.merged_by == "user:alice"
    assert history.winner_bangumi_id == winner.id


@pytest.mark.integration
async def test_merge_refuses_blacklisted_pair(db_session):
    _, winner, loser = await _seed(db_session)
    repo = BangumiMergeHistoryRepository(db_session)
    await repo.create(
        winner_id=winner.id, loser_id=loser.id,
        loser_snapshot={}, moved_torrent_ids=[], dropped_torrents=[],
        merge_reason="prior_merge", merged_by="auto_migration",
    )

    svc = BangumiMergeService(db_session)
    with pytest.raises(ValueError, match="blacklisted"):
        await svc.merge(
            winner_id=winner.id, loser_id=loser.id,
            merge_reason="auto_migration", merged_by="auto_migration",
        )


@pytest.mark.integration
async def test_merge_refuses_winner_equal_loser(db_session):
    _, winner, _ = await _seed(db_session)
    svc = BangumiMergeService(db_session)
    with pytest.raises(ValueError, match="must differ"):
        await svc.merge(
            winner_id=winner.id, loser_id=winner.id,
            merge_reason="auto_migration", merged_by="auto_migration",
        )


@pytest.mark.integration
async def test_undo_refuses_when_later_history_references_merge(db_session):
    """Spec §11.5 cascade guard (review H-4): if a later un-undone merge
    references either participant, undo must be refused with guidance to
    undo the newer merge first."""
    s, winner, loser = await _seed(db_session)
    # Seed a third bangumi so the second merge has somewhere to land.
    third = Bangumi(
        group_name=_grp(),
        rss_link="", series_id=s.id, mikan_subgroup_id=372, active=True,
        observed_groups=json.dumps([]),
    )
    db_session.add(third)
    await db_session.flush()

    svc = BangumiMergeService(db_session)
    h1 = await svc.merge(
        winner_id=winner.id, loser_id=loser.id,
        merge_reason="first", merged_by="test",
    )
    # Later merge: the first history's winner gets merged into `third`.
    h2 = await svc.merge(
        winner_id=third.id, loser_id=winner.id,
        merge_reason="second", merged_by="test",
    )

    with pytest.raises(ValueError, match="cascade|newer"):
        await svc.undo(history_id=h1.id, undone_by="test")

    # After h2 is undone, h1 should be undoable.
    await svc.undo(history_id=h2.id, undone_by="test")
    await svc.undo(history_id=h1.id, undone_by="test")


@pytest.mark.integration
async def test_undo_waits_for_a_refresh_submit_of_a_moved_row(db_session):
    """A refresh submits a moved row for the winner while it holds the
    change queue. The undo waits for that submit to be recorded, then moves
    the recorded row back, so a later delete with files sees its task."""
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession

    from module.api.v1.merge import undo_merge
    from module.concurrency.mutation import mutation
    from module.repositories.torrent import TorrentRepository

    _, winner, loser = await _seed(db_session)
    torrent = Torrent(bangumi_id=loser.id, name="ep1", url="u1", hash="h1")
    db_session.add(torrent)
    await db_session.flush()
    history = await BangumiMergeService(db_session).merge(
        winner_id=winner.id, loser_id=loser.id, merge_reason="t", merged_by="t",
    )
    await db_session.commit()
    torrent_id, winner_id, loser_id = torrent.id, winner.id, loser.id

    holding = asyncio.Event()

    async def refresh_submit() -> bool:
        async with mutation():
            holding.set()
            await asyncio.sleep(0.2)
            async with AsyncSession(db_session.bind) as refresh:
                recorded = await TorrentRepository(refresh).mark_downloaded_if_downloadable(
                    torrent_id, "h1", winner_id, "/p/X/Season 1"
                )
                await refresh.commit()
                return recorded

    submit = asyncio.create_task(refresh_submit())
    await holding.wait()
    async with AsyncSession(db_session.bind) as request:
        await undo_merge(history.id, session=request)

    async with AsyncSession(db_session.bind) as check:
        row = await check.get(Torrent, torrent_id)
        state = (row.bangumi_id, row.downloaded, row.pikpak_cloud_path)
    assert (await submit, state) == (True, (loser_id, True, "/p/X/Season 1"))


@pytest.mark.integration
@pytest.mark.parametrize("was_disabled", [False, True])
async def test_undo_restores_the_loser_as_it_was_before_the_merge(db_session, was_disabled):
    """An enabled loser comes back enabled and downloads; a disabled one
    comes back disabled. No undo leaves a card that looks enabled but never
    downloads (deleted=False, active=False)."""
    from module.repositories.bangumi import BangumiRepository
    from module.repositories.torrent import TorrentRepository

    _, winner, loser = await _seed(db_session)
    loser.deleted = was_disabled
    db_session.add(Torrent(bangumi_id=loser.id, name="ep1", url="u1", hash="h1"))
    await db_session.flush()
    before = (loser.deleted, loser.active)
    svc = BangumiMergeService(db_session)
    history = await svc.merge(
        winner_id=winner.id, loser_id=loser.id, merge_reason="t", merged_by="t",
    )
    await svc.undo(history_id=history.id, undone_by="test")
    await db_session.commit()

    listed = {b.id: b.deleted for b in await BangumiRepository(db_session).get_listed()}
    downloads = {t.bangumi_id for t in await TorrentRepository(db_session).get_downloadable()}
    assert ((loser.deleted, loser.active), listed[loser.id], loser.id in downloads) == (
        before, was_disabled, not was_disabled,
    )


async def _undo_then_refresh(db_session, *, held: bool | None):
    """A row the winner sent with no answer: the downloader got it (``held``)
    or did not. Undo, then let the loser's refresh run. Winner and loser save
    into different folders."""
    from unittest.mock import AsyncMock

    from module.repositories.torrent import TorrentRepository
    from module.scheduler.jobs.rss_refresh import _trigger_downloads

    _, winner, loser = await _seed(db_session)
    winner.path_override = "/p/Winner"
    torrent = Torrent(bangumi_id=loser.id, name="ep1", url="magnet:?xt=urn:btih:h1", hash="h1")
    db_session.add(torrent)
    await db_session.flush()
    svc = BangumiMergeService(db_session)
    history = await svc.merge(
        winner_id=winner.id, loser_id=loser.id, merge_reason="t", merged_by="t",
    )
    if held is not False:
        await TorrentRepository(db_session).mark_sending([torrent.id], "/p/Winner")
    await svc.undo(history_id=history.id, undone_by="test")
    await db_session.commit()

    downloader = AsyncMock()
    if held is None:
        downloader.held_hashes.side_effect = RuntimeError("qBittorrent is off")
    else:
        downloader.held_hashes.side_effect = (
            lambda _hashes: {"h1"} if held or downloader.add_torrents.await_count else set()
        )
    downloader.add_torrents.return_value = True
    await _trigger_downloads(db_session, downloader)

    await db_session.refresh(torrent)
    added_to = [c.kwargs["save_path"] for c in downloader.add_torrents.await_args_list]
    return (torrent.downloaded, torrent.pikpak_cloud_path), added_to


@pytest.mark.integration
async def test_refresh_after_undo_records_the_folder_a_held_task_is_in(db_session):
    """The winner's send got no answer; the task is in the winner's folder.
    After the undo, the refresh records that folder and sends nothing."""
    assert await _undo_then_refresh(db_session, held=True) == ((True, "/p/Winner"), [])


@pytest.mark.integration
async def test_refresh_after_undo_submits_a_row_nobody_submitted_to_the_loser(db_session):
    assert await _undo_then_refresh(db_session, held=False) == (
        (True, "/p/X/Season 1"), ["/p/X/Season 1"],
    )


@pytest.mark.integration
async def test_refresh_after_undo_waits_when_the_downloader_cannot_tell(db_session):
    assert await _undo_then_refresh(db_session, held=None) == ((False, "/p/Winner"), [])
