"""Tests for the single downloader submit path."""

from unittest.mock import AsyncMock

import pytest

from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series
from module.repositories import BangumiRepository, TorrentRepository
from module.services.download_submit import mark_submitted, submit


async def _bangumi_with_rows(session, root_path: str = "/mnt/Show") -> Bangumi:
    series = Series(
        canonical_title="Show",
        normalized_title="show",
        season=2,
        root_path=root_path,
        pending_review=False,
    )
    session.add(series)
    await session.flush()
    bangumi = await BangumiRepository(session).create({
        "group_name": "Group",
        "series_id": series.id,
        "rss_link": "https://example.com/rss",
        "filter": "",
    })
    torrent_repo = TorrentRepository(session)
    for torrent_hash in ("hash1", "hash2"):
        await torrent_repo.create({
            "bangumi_id": bangumi.id,
            "name": f"Show - {torrent_hash}",
            "url": f"https://example.com/{torrent_hash}.torrent",
            "hash": torrent_hash,
            "downloaded": False,
        })
    await session.commit()
    return await BangumiRepository(session).get_by_id(bangumi.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "rejected"])
async def test_submit_records_nothing_and_mark_records_accepted(async_session, accepted):
    bangumi = await _bangumi_with_rows(async_session)
    torrents = await TorrentRepository(async_session).get_by_bangumi(bangumi.id)
    downloader = AsyncMock()
    downloader.add_torrents = AsyncMock(return_value=accepted)

    result = await submit(async_session, downloader, bangumi.save_path, torrents)

    downloader.add_torrents.assert_awaited_once_with(
        urls=["https://example.com/hash1.torrent", "https://example.com/hash2.torrent"],
        save_path="/mnt/Show/Season 2",
        torrent_files=None,
        tracked=[],
    )
    assert result.ok is accepted
    assert result.save_path == "/mnt/Show/Season 2"
    assert result.submitted == (["hash1", "hash2"] if accepted else [])
    assert not async_session.dirty and not async_session.new

    await mark_submitted(async_session, bangumi.id, result)
    await async_session.commit()
    rows = await TorrentRepository(async_session).get_by_bangumi(bangumi.id)
    assert {row.hash: row.downloaded for row in rows} == {
        "hash1": accepted,
        "hash2": accepted,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "added"),
    [({"hash1"}, ["hash2"]), (RuntimeError("down"), [])],
    ids=["one-already-held", "cannot-tell"],
)
async def test_added_leaves_out_what_the_downloader_already_held(
    async_session, held, added
):
    bangumi = await _bangumi_with_rows(async_session)
    torrents = await TorrentRepository(async_session).get_by_bangumi(bangumi.id)
    downloader = AsyncMock()
    downloader.add_torrents = AsyncMock(return_value=True)
    if isinstance(held, Exception):
        downloader.held_hashes = AsyncMock(side_effect=held)
    else:
        downloader.held_hashes = AsyncMock(return_value=held)

    result = await submit(
        async_session, downloader, bangumi.save_path, torrents, rollback=True
    )

    downloader.held_hashes.assert_awaited_once_with(["hash1", "hash2"])
    assert result.submitted == ["hash1", "hash2"]
    assert result.added == added


@pytest.mark.asyncio
async def test_submit_without_rollback_does_not_ask_the_downloader(async_session):
    bangumi = await _bangumi_with_rows(async_session)
    torrents = await TorrentRepository(async_session).get_by_bangumi(bangumi.id)
    downloader = AsyncMock()
    downloader.add_torrents = AsyncMock(return_value=True)

    result = await submit(async_session, downloader, bangumi.save_path, torrents)

    downloader.held_hashes.assert_not_awaited()
    assert (result.submitted, result.added) == (["hash1", "hash2"], [])
