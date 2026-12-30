"""The card exists to show PikPak errors at a glance, the moment the page
opens, so its database half must say exactly which episodes are there and
since when (``TorrentRepository.card_episodes``): renamed, else the newest
download attempt complete; a re-download, on PikPak or qBittorrent, is not
done the moment it commits."""

from datetime import datetime, timedelta

from module.domain.card_completion import KNOWN_LONG_AGO, EpisodeFacts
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
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.repositories.torrent import TorrentRepository

T0 = datetime(2026, 12, 1, 12, 0)


def _hash(n: int) -> str:
    return f"{n:040x}"


async def _cards(session, *bangumi_ids: int) -> None:
    session.add(Series(id=1, canonical_title="Show", normalized_title="show", season=1, root_path="/dl/Show"))
    session.add_all([Bangumi(id=b, series_id=1, filter="") for b in bangumi_ids])
    await session.flush()


def _torrent(n: int, bangumi_id: int = 1, **fields) -> Torrent:
    return Torrent(id=n, bangumi_id=bangumi_id, hash=_hash(n).upper(), name=f"[G] Show - {n:02d}.mkv",
                   url=f"u{n}", **fields)


def _attempt(torrent_id: int, state: AttemptState, finished_at: datetime | None = None, **fields) -> DownloadAttempt:
    return DownloadAttempt(torrent_id=torrent_id, info_hash=_hash(torrent_id), account_key="pikpak:a",
                           state=state, finished_at=finished_at, **fields)


async def _episodes(session, bangumi_id: int = 1) -> list[EpisodeFacts]:
    return (await TorrentRepository(session).card_episodes([bangumi_id]))[bangumi_id].episodes


async def test_done_since_is_the_rename_else_the_newest_complete_attempt(db_session):
    await _cards(db_session, 1)
    db_session.add_all([
        _torrent(1, downloaded=True, renamed_at=T0),
        _torrent(2, downloaded=True),
        _torrent(3, downloaded=True),
    ])
    await db_session.flush()
    db_session.add_all([
        _attempt(1, AttemptState.COMPLETE, T0 + timedelta(hours=1), pikpak_task_id="VO1"),
        _attempt(2, AttemptState.COMPLETE, T0 + timedelta(hours=2), pikpak_task_id="VO2"),
        _attempt(3, AttemptState.COMPLETE, pikpak_task_id="VO3"),
    ])
    await db_session.commit()

    assert await _episodes(db_session) == [
        EpisodeFacts("VO1", T0),
        EpisodeFacts("VO2", T0 + timedelta(hours=2)),
        EpisodeFacts("VO3", KNOWN_LONG_AGO),
    ]


async def test_an_unfinished_newest_attempt_is_not_done(db_session):
    """Legacy, live, failed and abandoned newest attempts: the newest
    download did not succeed, whatever an older attempt did."""
    await _cards(db_session, 1)
    states = [AttemptState.LEGACY, AttemptState.DOWNLOADING, AttemptState.FAILED, AttemptState.ABANDONED]
    db_session.add_all([_torrent(n, downloaded=True) for n in range(1, len(states) + 1)])
    await db_session.flush()
    for n, state in enumerate(states, start=1):
        db_session.add(_attempt(n, AttemptState.COMPLETE, T0, inbox_folder_id=f"old-{n}"))
        await db_session.flush()
        db_session.add(_attempt(n, state))
    await db_session.commit()

    assert [e.done_since for e in await _episodes(db_session)] == [None] * len(states)


async def test_a_redownload_is_not_done_the_moment_it_commits(db_session):
    """PikPak's re-download writes downloaded=False, then its dispatch marks
    the row downloaded again with a new live attempt; qBittorrent's writes
    renamed_at=None and has no attempt."""
    await _cards(db_session, 1)
    db_session.add_all([
        _torrent(1, downloaded=False),
        _torrent(2, downloaded=True),
        _torrent(3, downloaded=True, renamed_at=None),
    ])
    await db_session.flush()
    db_session.add_all([
        _attempt(1, AttemptState.COMPLETE, T0, inbox_folder_id="old-1"),
        _attempt(2, AttemptState.COMPLETE, T0, inbox_folder_id="old-2"),
    ])
    await db_session.flush()
    db_session.add(_attempt(2, AttemptState.SUBMITTING))
    await db_session.commit()

    assert [e.done_since for e in await _episodes(db_session)] == [None, None, None]


async def _slot(session, slot_id: int, member_torrents: list[int], active: int | None) -> None:
    session.add(EpisodeSlot(id=slot_id, series_id=1, season=1, episode_key=f"E{slot_id:02d}",
                            official_name=f"Show S01E{slot_id:02d}"))
    await session.flush()
    for torrent_id in member_torrents:
        session.add(SlotMember(id=100 * slot_id + torrent_id, slot_id=slot_id, torrent_id=torrent_id,
                               title_key="show", group_key=f"g{torrent_id}", shape="single", first_seen_at=T0))
    await session.flush()
    if active is not None:
        (await session.get(EpisodeSlot, slot_id)).active_member_id = 100 * slot_id + active


async def test_a_slot_stands_for_its_active_release_on_every_card_it_shares(db_session):
    """E01's v1 on card 1 is retired; the active v2 belongs to card 2. Both
    cards count E01 once, by the v2's facts; E02 has no active release."""
    await _cards(db_session, 1, 2)
    db_session.add_all([
        _torrent(1, 1, downloaded=True, renamed_at=T0),
        _torrent(2, 2, downloaded=True, renamed_at=T0 + timedelta(hours=1)),
        _torrent(3, 1, downloaded=True, renamed_at=T0),
        _torrent(4, 1, downloaded=True, state=TorrentState.EXCLUDED),
    ])
    await db_session.flush()
    await _slot(db_session, 1, [1, 2], active=2)
    await _slot(db_session, 2, [3], active=None)
    await db_session.commit()

    cards = await TorrentRepository(db_session).card_episodes([1, 2, 99])

    v2 = EpisodeFacts(_hash(2), T0 + timedelta(hours=1))
    assert cards[1].torrents == 2
    assert cards[1].episodes == [v2, EpisodeFacts(None, None)]
    assert (cards[2].torrents, cards[2].episodes) == (1, [v2])
    assert (cards[99].torrents, cards[99].episodes) == (0, [])


async def test_a_kept_file_is_done_only_while_official_and_live(db_session):
    await _cards(db_session, 1)
    db_session.add_all([_torrent(n, downloaded=True, renamed_at=T0) for n in (1, 2)])
    await db_session.flush()
    await _slot(db_session, 1, [1], active=None)
    await _slot(db_session, 2, [2], active=None)
    for slot_id, seen in ((1, Seen.LIVE), (2, Seen.CONFIRMED_GONE)):
        row = CloudFile(account_key="pikpak:a", file_id=f"F{slot_id}", origin=CloudOrigin.LEGACY_KNOWN,
                        kind=FileKind.VIDEO, placement=Placement.OFFICIAL, slot_id=slot_id, seen=seen)
        db_session.add(row)
        await db_session.flush()
        member = SlotMember(slot_id=slot_id, torrent_id=None, title_key="show", group_key="", shape="single",
                            first_seen_at=T0, file_ref=row.id, binding=MemberBinding.VERIFIED,
                            file_state=MemberFileState.READY, cloud_file_id=row.file_id)
        db_session.add(member)
        await db_session.flush()
        (await db_session.get(EpisodeSlot, slot_id)).active_member_id = member.id
    await db_session.commit()

    assert await _episodes(db_session) == [EpisodeFacts(None, KNOWN_LONG_AGO), EpisodeFacts(None, None)]
