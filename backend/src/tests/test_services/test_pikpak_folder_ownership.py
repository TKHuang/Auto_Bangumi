"""PikPak decides whether a Season folder is only ours when it acts on it.

Subtitle groups of one series share one Season folder. While PikPak works on
group A's delete or move, group B's torrent can be committed into the same
folder. The whole folder must not be trashed or moved with A's.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from module.api.v1 import bangumi as bangumi_api
from module.api.v1 import series as series_api
from module.conf import settings
from module.domain.models.bangumi import Bangumi
from module.domain.models.base import Base
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.services import bangumi_rules
from module.services.downloader.interface import TorrentInfo
from module.services.downloader.pikpak import PikPakDownloader
from tests.shown_helpers import shown_of

HASH_A = "a" * 40
HASH_B = "b" * 40
FOLDER = "/Old/Season 1"
NAME_A = "[A] Old - 01.mkv"


@pytest.fixture
async def sessions(tmp_path):
    """The route's session, and a maker for another subscription's writer."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    async with maker() as session:
        session.add_all([RSSItem(id=i, url=f"https://example.org/{i}") for i in (1, 2)])
        session.add(Series(id=1, canonical_title="Old", normalized_title="old", root_path="/Old"))
        session.add_all([
            Bangumi(
                id=i, series_id=1, rss_id=i, mikan_subgroup_id=i,
                path_override=FOLDER if i == 2 else None,
            )
            for i in (1, 2)
        ])
        session.add(Torrent(
            id=1, bangumi_id=1, rss_id=1, hash=HASH_A, name=NAME_A,
            downloaded=True, pikpak_cloud_path=FOLDER,
        ))
        await session.commit()
        yield session, maker
    await engine.dispose()


def pikpak_where_b_lands_during(maker, step: str | None) -> PikPakDownloader:
    """A PikPak adapter whose cloud calls are mocks.

    Group B's row is committed into FOLDER from another session while the
    adapter runs ``step``, after the caller has handed over the torrents. With
    no ``step``, B never lands and the folder is A's alone.
    """
    downloader = object.__new__(PikPakDownloader)

    async def commit_group_b(*_args):
        async with maker() as writer:
            writer.add(Torrent(
                id=2, bangumi_id=2, rss_id=2, hash=HASH_B, name="[B] Old - 01.mkv",
                downloaded=True, pikpak_cloud_path=FOLDER,
            ))
            await writer.commit()
        return "new_season_folder"

    downloader._session = MagicMock(ensure_valid_token=AsyncMock())
    downloader._client = MagicMock(delete_to_trash=AsyncMock(), file_batch_move=AsyncMock())
    downloader._fs = MagicMock(
        folder_id=AsyncMock(return_value="season_folder"),
        find_file_or_folder_id_by_name=AsyncMock(return_value=(None, None)),
        list_all_file_ids_in_folder=AsyncMock(return_value=["file_a", "file_b"]),
        get_or_create_folder=AsyncMock(return_value="new_season_folder"),
        remove_empty_folders=AsyncMock(),
    )
    downloader._tasks = MagicMock(
        get_all=AsyncMock(return_value=[{
            "id": "task_a", "name": NAME_A, "phase": "PHASE_TYPE_COMPLETE",
            "file_url": f"magnet:?xt=urn:btih:{HASH_A}",
        }]),
        delete=AsyncMock(),
    )
    downloader.torrents_info = AsyncMock(return_value=[TorrentInfo(
        hash=HASH_A, name=NAME_A, state="completed", progress=1.0,
        save_path=FOLDER, size=1, files=[],
    )])
    downloader.torrents_rename_file = AsyncMock()
    if step == "ensure_valid_token":
        downloader._session.ensure_valid_token.side_effect = commit_group_b
    elif step == "get_or_create_folder":
        downloader._fs.get_or_create_folder.side_effect = commit_group_b
    return downloader


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["delete_rule", "disable_rule"])
async def test_delete_keeps_folder_another_group_saved_into_meanwhile(sessions, route):
    session, maker = sessions
    downloader = pikpak_where_b_lands_during(maker, "ensure_valid_token")

    with patch.object(bangumi_rules, "create_downloader", return_value=downloader):
        response = await getattr(bangumi_api, route)(1, True, await shown_of(session, cards=[1]), session)

    assert response.status_code == 200
    downloader._tasks.delete.assert_awaited_once()
    downloader._client.delete_to_trash.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["delete_rule", "disable_rule"])
async def test_delete_trashes_folder_no_other_group_uses(sessions, route, monkeypatch):
    session, maker = sessions
    monkeypatch.setattr(settings.downloader, "path", "/Old")
    downloader = pikpak_where_b_lands_during(maker, None)

    with patch.object(bangumi_rules, "create_downloader", return_value=downloader):
        await getattr(bangumi_api, route)(1, True, await shown_of(session, cards=[1]), session)

    downloader._client.delete_to_trash.assert_awaited_with(ids=["season_folder"])


@pytest.mark.asyncio
async def test_series_rename_does_not_move_files_another_group_saved_meanwhile(sessions):
    session, maker = sessions
    downloader = pikpak_where_b_lands_during(maker, "get_or_create_folder")

    with patch.object(series_api, "create_downloader", return_value=downloader):
        await series_api.patch_series(1, series_api.SeriesPatch(canonical_title="New"), session)

    downloader._client.file_batch_move.assert_not_awaited()
    group_b = await session.get(Torrent, 2)
    assert group_b.pikpak_cloud_path == FOLDER


@pytest.mark.asyncio
async def test_series_rename_moves_folder_no_other_group_uses(sessions):
    session, maker = sessions
    downloader = pikpak_where_b_lands_during(maker, None)

    with patch.object(series_api, "create_downloader", return_value=downloader):
        await series_api.patch_series(1, series_api.SeriesPatch(canonical_title="New"), session)

    downloader._client.file_batch_move.assert_awaited_once()
    assert sorted(downloader._client.file_batch_move.await_args.kwargs["ids"]) == ["file_a", "file_b"]
