"""The card exists to show PikPak errors at a glance and to show the owner's
re-download at once: the moment POST /bangumi/torrent/download commits, the
card counts one episode less, with no scan in between, until the new
download completes, unless the library still has the episode's official video
(``tests/test_ledger/test_download_identity.py``); an old task the downloader
still holds never keeps the episode counted (``.claude/skills/card-status``:
``RedownloadShowsAtOnce``, ``NeverUpgrades``, ``NoStaleTakeaway``)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from module.domain.card_completion import after_scan
from module.domain.ledger_states import (
    AttemptState,
    CloudOrigin,
    FileKind,
    MemberBinding,
    Placement,
    Seen,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.ledger import CloudFile
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.services import card_status
from tests.fake_qbittorrent import holds_what_it_takes
from tests.test_e2e.conftest import add_non_aggregate_rss, get_all_bangumi
from tests.test_e2e.test_bangumi_crud import _sql
from tests.test_ledger.test_manual_redownload_wake import (  # noqa: F401
    EP,
    VIDEO,
    redownload,
    settled,
    world,
)


async def _answer(states: dict[str, str]):
    async def scan():
        return states
    assert await card_status.CLOUD_STATUS.refresh(states, scan)


async def _completed(client, bangumi_id: int) -> int | None:
    cards = (await client.get("/api/v1/bangumi/get/all")).json()
    return next(c["completed_count"] for c in cards if c["id"] == bangumi_id)


class TestPikPak:
    async def test_the_card_drops_the_episode_at_once_and_an_old_task_never_keeps_it(self, world):  # noqa: F811
        td, client = world
        torrent = await td.torrent(EP, length=700)
        old = await td.attempt(await td.complete(torrent, {EP: VIDEO}))
        await _answer({old.pikpak_task_id: "completed"})
        assert await _completed(client, torrent.bangumi_id) == 1

        assert (await redownload(client, torrent.id)).status_code == 200
        assert await _completed(client, torrent.bangumi_id) == 0

        await settled()
        assert (await td.torrent_row(torrent.id)).downloaded
        assert [a.state for a in await td.attempts()][-1] is AttemptState.DOWNLOADING
        await _answer({old.pikpak_task_id: "completed"})
        assert await _completed(client, torrent.bangumi_id) == 0

    async def test_the_new_download_completing_counts_again_over_a_stale_error(self, world):  # noqa: F811
        """The scan saw the old task broken and hid the episode; the owner
        re-downloaded it. The new attempt completes after that scan started,
        so the card counts it again before any new scan."""
        td, client = world
        torrent = await td.torrent(EP, length=700)
        old = await td.attempt(await td.complete(torrent, {EP: VIDEO}))
        await td.tidy_attempt(old.id)
        await _answer({old.pikpak_task_id: "error"})
        assert await _completed(client, torrent.bangumi_id) == 0

        assert (await redownload(client, torrent.id)).status_code == 200
        await settled()
        assert await _completed(client, torrent.bangumi_id) == 0

        live = (await td.attempts())[-1]
        td.drive.finish_task(live.pikpak_task_id, {EP: VIDEO})
        assert await td.call("advance", live.id) is AttemptState.COMPLETE

        assert {k: seen.state for k, seen in card_status.CLOUD_STATUS.snapshot.items()} == {
            old.pikpak_task_id: "error"}
        assert await _completed(client, torrent.bangumi_id) == 1


@pytest.mark.e2e
class TestQBittorrent:
    def test_the_card_drops_the_episode_at_once_however_the_old_torrent_seeds(self, authed_client):
        client, mock_dl, _ = authed_client
        holds_what_it_takes(mock_dl)
        add_non_aggregate_rss(client)
        bangumi_id = get_all_bangumi(client).json()[0]["id"]
        _sql("update torrent set downloaded = 1, renamed_at = '2026-01-01 00:00:00' where bangumi_id = ?",
             (bangumi_id,))
        torrent_id, torrent_hash = _sql(
            "select id, hash from torrent where bangumi_id = ? and state != 'excluded' order by id", (bangumi_id,)
        )[0]
        hashes = [h for (h,) in _sql("select hash from torrent where bangumi_id = ?", (bangumi_id,))]
        card_status.CLOUD_STATUS.snapshot = after_scan(
            {}, hashes, {h: "stalledUP" for h in hashes}, card_status.utc_naive_now()
        )

        def completed() -> int:
            cards = client.get("/api/v1/bangumi/get/all").json()
            return next(c["completed_count"] for c in cards if c["id"] == bangumi_id)

        before = completed()
        assert before >= 1

        assert client.post(f"/api/v1/bangumi/torrent/download?torrent_id={torrent_id}").status_code == 200
        assert _sql("select downloaded, renamed_at from torrent where id = ?", (torrent_id,)) == [(1, None)]
        assert completed() == before - 1

        _sql("update torrent set renamed_at = ? where id = ?",
             (str(card_status.utc_naive_now()), torrent_id))
        assert completed() == before
        assert torrent_hash


T0 = datetime(2026, 12, 1)


async def _show(session) -> Bangumi:
    session.add(Series(id=1, canonical_title="Show", normalized_title="show", season=1, root_path="/dl/Show"))
    session.add(Bangumi(id=1, series_id=1, filter=""))
    await session.flush()
    return await session.get(Bangumi, 1)


async def _slot(session, members: list[SlotMember], active: SlotMember) -> None:
    if await session.get(EpisodeSlot, 1) is None:
        session.add(EpisodeSlot(id=1, series_id=1, season=1, episode_key="E01", official_name="Show S01E01"))
        await session.flush()
    for member in members:
        member.slot_id = 1
    session.add_all(members)
    await session.flush()
    (await session.get(EpisodeSlot, 1)).active_member_id = active.id


def _member(torrent_id: int | None, state=MemberFileState.READY, **fields) -> SlotMember:
    return SlotMember(torrent_id=torrent_id, title_key="show", group_key=f"g{torrent_id}", shape="single",
                      first_seen_at=T0, file_state=state, **fields)


async def _redownload_writes(session, torrent_id: int) -> None:
    """What a PikPak re-download commits (``bangumi_download._queue_for_inbox``)."""
    torrent = await session.get(Torrent, torrent_id)
    torrent.downloaded, torrent.renamed_at = False, None
    await session.commit()


async def _count(session) -> int:
    [card] = await card_status.list_cards(session)
    return card.completed_count


class TestTheCardKeepsItsCount:
    async def test_when_the_release_re_downloaded_is_not_the_one_that_stands_for_the_episode(self, db_session):
        await _show(db_session)
        db_session.add_all([
            Torrent(id=1, bangumi_id=1, hash="a" * 40, name="v1", url="u1", downloaded=True, renamed_at=T0),
            Torrent(id=2, bangumi_id=1, hash="b" * 40, name="v2", url="u2", downloaded=True, renamed_at=T0),
        ])
        await db_session.flush()
        v1, v2 = _member(1, MemberFileState.TRASHED), _member(2)
        await _slot(db_session, [v1, v2], active=v2)
        await db_session.commit()
        assert await _count(db_session) == 1

        await _redownload_writes(db_session, 1)

        assert await _count(db_session) == 1

    async def test_when_the_episode_is_a_file_the_owner_kept(self, db_session):
        await _show(db_session)
        db_session.add(Torrent(id=1, bangumi_id=1, hash="a" * 40, name="dup", url="u1",
                               downloaded=True, renamed_at=T0))
        db_session.add(EpisodeSlot(id=1, series_id=1, season=1, episode_key="E01", official_name="Show S01E01"))
        await db_session.flush()
        kept = CloudFile(account_key="pikpak:a", file_id="F-kept", origin=CloudOrigin.LEGACY_KNOWN,
                         kind=FileKind.VIDEO, placement=Placement.OFFICIAL, slot_id=1, seen=Seen.LIVE)
        db_session.add(kept)
        await db_session.flush()
        holder = _member(None, file_ref=kept.id, binding=MemberBinding.VERIFIED, cloud_file_id="F-kept")
        await _slot(db_session, [_member(1, MemberFileState.TRASHED), holder], active=holder)
        await db_session.commit()
        assert await _count(db_session) == 1

        await _redownload_writes(db_session, 1)

        assert await _count(db_session) == 1

    async def test_when_a_scan_already_took_the_episode_away(self, db_session):
        await _show(db_session)
        db_session.add(Torrent(id=1, bangumi_id=1, hash="a" * 40, name="e1", url="u1",
                               downloaded=True, renamed_at=T0))
        await db_session.commit()
        card_status.CLOUD_STATUS.snapshot = after_scan({}, ["a" * 40], {"a" * 40: "missing"}, T0 + timedelta(hours=1))
        assert await _count(db_session) == 0

        await _redownload_writes(db_session, 1)

        assert await _count(db_session) == 0
