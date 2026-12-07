"""The torrent lists the user sees, of a bangumi and of a feed, leave out the
EXCLUDED rows a deselect saves (repositories/torrent.py get_visible_by_*)."""

from unittest.mock import AsyncMock, patch

from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.services import torrent_status


async def _seed(session) -> None:
    session.add(RSSItem(id=1, name="feed", url="https://example.com/rss", aggregate=False))
    session.add(Series(
        id=1, canonical_title="Show", normalized_title="show", season=1, root_path="/dl/Show",
    ))
    session.add(Bangumi(id=1, series_id=1, rss_id=1, filter=""))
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
