"""The torrent lists the user sees, of a bangumi and of a feed, leave out the
EXCLUDED rows a deselect saves (repositories/torrent.py get_visible_by_*);
the card's count takes an episode whose official video is a file the owner
kept (no torrent) as downloaded, once and only while it is official and
live (Item 31). Both lists give a torrent the same status."""

from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from module.conf import settings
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
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.repositories.torrent import TorrentRepository
from module.services import card_status, torrent_status
from module.services.attempt_note import NOT_SENT, InventoryNote


async def _seed(session) -> None:
    session.add(RSSItem(id=1, name="feed", url="https://example.com/rss", aggregate=False))
    session.add(Series(
        id=1, canonical_title="Show", normalized_title="show", season=1, root_path="/dl/Show",
    ))
    await session.flush()
    session.add(Bangumi(id=1, series_id=1, rss_id=1, filter=""))
    await session.flush()
    session.add_all([
        Torrent(id=1, bangumi_id=1, rss_id=1, hash="a" * 40, name="[G] Show - 01.mkv", url="u1"),
        Torrent(
            id=2, bangumi_id=1, rss_id=1, hash="b" * 40, name="", url="",
            downloaded=True, state=TorrentState.EXCLUDED,
        ),
    ])
    await session.commit()


async def test_the_bangumi_and_feed_torrent_lists_leave_out_excluded_rows(db_session):
    await _seed(db_session)
    downloader = AsyncMock()
    downloader.torrents_info.return_value = []

    with patch.object(torrent_status, "create_downloader", return_value=downloader):
        of_bangumi = await torrent_status.bangumi_torrent_status(db_session, 1)
        of_feed = await torrent_status.rss_torrent_status(db_session, 1)

    assert [row["id"] for row in of_bangumi] == [1]
    assert [row["id"] for row in of_feed] == [1]


REFUSAL = "submit refused (rejected): no"
OFFLINE = ConnectionError("downloader offline")


@pytest.mark.parametrize("listed", [torrent_status.bangumi_torrent_status, torrent_status.rss_torrent_status],
                         ids=["bangumi", "feed"])
@pytest.mark.parametrize("downloaded, card_active, attempt, tasks, expected", [
    pytest.param(False, True, None, [],
                 {"status": "queued", "progress": 0}, id="queued"),
    pytest.param(False, True, (AttemptState.FAILED, InventoryNote(submit=NOT_SENT, message=REFUSAL)), [],
                 {"status": "refused", "progress": 0, "refusal": REFUSAL}, id="refused"),
    pytest.param(True, True, (AttemptState.SUBMITTING, InventoryNote()), [],
                 {"status": "queued", "progress": 0}, id="submitting"),
    pytest.param(True, True, (AttemptState.DOWNLOADING, InventoryNote()), [],
                 {"status": "downloading", "progress": 0}, id="downloading"),
    pytest.param(True, True, (AttemptState.COMPLETE, InventoryNote()), [],
                 {"status": "archived", "progress": 1.0}, id="done"),
    pytest.param(False, False, None, [],
                 {"status": "missing", "progress": 0}, id="never-queued"),
    pytest.param(True, True, None, OFFLINE,
                 {"status": "downloader_unreachable", "progress": 0,
                  "downloader_error": "ConnectionError: downloader offline"}, id="unreachable"),
])
async def test_a_pikpak_torrent_its_task_list_does_not_show(
    db_session, monkeypatch, listed, downloaded, card_active, attempt, tasks, expected
):
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    db_session.add(RSSItem(id=1, name="feed", url="https://example.com/rss", aggregate=False))
    db_session.add(Series(id=1, canonical_title="Show", normalized_title="show", season=1, root_path="/dl/Show"))
    await db_session.flush()
    db_session.add(Bangumi(id=1, series_id=1, rss_id=1, filter="", active=card_active))
    await db_session.flush()
    db_session.add(Torrent(id=1, bangumi_id=1, rss_id=1, hash="a" * 40, name="[G] Show - 01.mkv", url="u1",
                           downloaded=downloaded))
    await db_session.flush()
    if attempt is not None:
        state, note = attempt
        db_session.add(DownloadAttempt(torrent_id=1, info_hash="a" * 40, account_key="pikpak:a", state=state,
                                       problem_detail=note.text()))
    await db_session.commit()
    downloader = AsyncMock()
    downloader.torrents_info.side_effect = [tasks]

    with patch.object(torrent_status, "create_downloader", return_value=downloader):
        rows = await listed(db_session, 1)

    assert rows == [{"id": 1, "name": "[G] Show - 01.mkv", "url": "u1", "downloaded": downloaded,
                     "hash": "a" * 40} | expected]


async def _kept(session, slot_id: int, file_id: str, seen: Seen = Seen.LIVE) -> None:
    """The slot's official video is a kept file: a member of no torrent."""
    row = CloudFile(account_key="pikpak:a", file_id=file_id, origin=CloudOrigin.LEGACY_KNOWN, kind=FileKind.VIDEO,
                    placement=Placement.OFFICIAL, slot_id=slot_id, seen=seen)
    session.add(row)
    await session.flush()
    member = SlotMember(slot_id=slot_id, torrent_id=None, title_key="show", group_key="", shape="single",
                        first_seen_at=datetime(2026, 12, 9), file_ref=row.id, binding=MemberBinding.VERIFIED,
                        file_state=MemberFileState.READY, cloud_file_id=file_id)
    session.add(member)
    await session.flush()
    (await session.get(EpisodeSlot, slot_id)).active_member_id = member.id


async def test_an_episode_whose_official_video_is_a_kept_file_counts_once(db_session):
    """Series 105: E01 downloaded; E02 and E03 each a rejected duplicate
    beside the kept file that plays; E03's kept file read gone since; E04 a
    torrent with no download yet."""
    db_session.add(Series(id=1, canonical_title="Show", normalized_title="show", season=1, root_path="/dl/Show"))
    db_session.add(Bangumi(id=1, series_id=1, filter=""))
    await db_session.flush()
    now = datetime(2026, 12, 6)
    db_session.add_all([
        Torrent(id=n, bangumi_id=1, hash=f"{n:040x}", name=f"[G] Show - {n:02d}.mkv", url=f"u{n}",
                downloaded=True, renamed_at=now) for n in (1, 2, 3)])
    db_session.add(Torrent(id=4, bangumi_id=1, hash=f"{4:040x}", name="[G] Show - 04.mkv", url="u4"))
    db_session.add_all([EpisodeSlot(id=n, series_id=1, season=1, episode_key=f"E{n:02d}",
                                    official_name=f"Show S01E{n:02d}") for n in (1, 2, 3)])
    await db_session.flush()
    for n in (1, 2, 3):
        db_session.add(SlotMember(id=10 + n, slot_id=n, torrent_id=n, title_key="show", group_key="g",
                                  shape="single", first_seen_at=now))
    await db_session.flush()
    (await db_session.get(EpisodeSlot, 1)).active_member_id = 11
    await _kept(db_session, 2, "F-kept-2")
    await _kept(db_session, 3, "F-kept-3", Seen.CONFIRMED_GONE)
    await db_session.commit()
    card = (await TorrentRepository(db_session).card_episodes([1]))[1]
    counts = {b.id: b.completed_count for b in await card_status.list_cards(db_session)}

    assert (card.torrents, len(card.episodes)) == (4, 4)
    assert EpisodeFacts(None, KNOWN_LONG_AGO) in card.episodes and EpisodeFacts(None, None) in card.episodes
    assert [e.key for e in card.episodes if e.key] == [f"{1:040x}", f"{4:040x}"]
    assert counts == {1: 2}
