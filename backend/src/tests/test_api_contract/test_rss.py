"""API contract tests for RSS endpoints."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from module.api.v1.rss import router as rss_router
from module.domain.value_objects import ResponseModel
from tests.shown_helpers import shown_of


@pytest.fixture
def app():
    """Create FastAPI app with rss router, auth bypass, and db session override."""
    from module.api.middleware.auth import get_current_user
    from module.database.engine import get_db_session

    app = FastAPI()
    app.include_router(rss_router, prefix="/api/v1")

    # Override auth dependency to bypass authentication
    async def mock_get_current_user():
        return "testuser"

    app.dependency_overrides[get_current_user] = mock_get_current_user

    # Override db session dependency
    async def mock_get_session():
        yield AsyncMock()

    app.dependency_overrides[get_db_session] = mock_get_session
    return app


@pytest.fixture
def client(app):
    """Create test client."""
    return TestClient(app)


def _mock_rss_obj(**overrides):
    """Create a mock RSSItem-like object with sensible defaults."""
    defaults = dict(
        id=1, name="Test RSS", url="https://example.com/rss.xml",
        aggregate=False, parser="mikan", enabled=True,
        last_update=None, last_status=None, last_error=None,
    )
    defaults.update(overrides)
    m = MagicMock()
    for k, v in defaults.items():
        setattr(m, k, v)
    return m


class TestGetRSS:
    """Test GET /rss endpoint."""

    @pytest.mark.asyncio
    async def test_get_rss_success(self, client):
        """Test successful retrieval of all RSS feeds."""
        mock_list = [
            _mock_rss_obj(id=1, name="RSS Feed 1"),
            _mock_rss_obj(id=2, name="RSS Feed 2", aggregate=True, parser="bangumi", enabled=False),
        ]
        with patch("module.api.v1.rss.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.get_all.return_value = mock_list

            response = client.get("/api/v1/rss")

            assert response.status_code == 200
            data = response.json()
            assert isinstance(data, list)
            assert len(data) == 2

    @pytest.mark.asyncio
    async def test_get_rss_empty(self, client):
        """Test retrieval when no RSS feeds exist."""
        with patch("module.api.v1.rss.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.get_all.return_value = []

            response = client.get("/api/v1/rss")

            assert response.status_code == 200
            data = response.json()
            assert data == []


class TestAddRSS:
    """Test POST /rss/add endpoint."""

    @pytest.mark.asyncio
    async def test_add_rss_skip_bangumi(self, client):
        """Test adding RSS with skip_bangumi flag."""
        from module.services.shown import Shown

        new_rss = _mock_rss_obj(id=10)
        with patch("module.services.rss_feeds.RSSRepository") as mock_rss_cls, \
                patch("module.api.v1.rss.shown_now", AsyncMock(return_value=Shown(feeds={10: 1}))):
            with patch("module.services.rss_feeds.BangumiRepository"):
                mock_rss_repo = AsyncMock()
                mock_rss_cls.return_value = mock_rss_repo
                mock_rss_repo.create.return_value = new_rss

                response = client.post(
                    "/api/v1/rss/add",
                    json={
                        "name": "Test RSS",
                        "url": "https://example.com/rss.xml",
                        "aggregate": False,
                        "parser": "mikan",
                    },
                    params={"skip_bangumi": True},
                )

                assert response.status_code == 200
                data = response.json()
                assert data["msg_en"] == "RSS added successfully."
                assert data["rss_id"] == 10
                # The add dialog sends this back with its subscribe.
                assert data["shown"] == {"feeds": {"10": 1}, "cards": {}}

    @pytest.mark.asyncio
    async def test_add_rss_with_manual_input(self, client):
        """Test adding RSS with manual override."""
        new_rss = _mock_rss_obj(id=10)
        with patch("module.services.rss_feeds.RSSRepository") as mock_rss_cls:
            with patch("module.services.rss_feeds.BangumiRepository") as mock_b_cls:
                with patch("module.api.v1.rss.analyser") as mock_analyser:
                    mock_rss_repo = AsyncMock()
                    mock_rss_cls.return_value = mock_rss_repo
                    mock_rss_repo.create.return_value = new_rss
                    mock_b_repo = AsyncMock()
                    mock_b_cls.return_value = mock_b_repo
                    mock_b_repo.find_by_official_title.return_value = None
                    mock_b_repo.find_by_any_rss_link.return_value = None
                    # analyser returns a ResponseModel (non-aggregate path)
                    mock_analyser.link_to_data = AsyncMock(return_value=ResponseModel(
                        status=True, status_code=200,
                        msg_en="OK", msg_zh="OK",
                    ))

                    response = client.post(
                        "/api/v1/rss/add",
                        json={
                            "name": "Test RSS",
                            "url": "https://example.com/rss.xml",
                            "aggregate": False,
                            "parser": "mikan",
                        },
                        params={
                            "official_title": "Custom Title",
                            "season": 2,
                            "group_name": "CustomGroup",
                        },
                    )

                    assert response.status_code == 200
                    assert response.json()["msg_en"] == "RSS added successfully."

    @pytest.mark.asyncio
    async def test_add_rss_rejects_duplicate_series_title(self, client):
        """When a Series with the same canonical_title already exists,
        add_rss returns 409 (re-enabled in Plan 05 Task 10)."""
        from module.models import BangumiCandidate as BangumiModel

        mock_series = MagicMock()
        mock_series.id = 42

        # spec=BangumiModel so isinstance(mock_data, Bangumi) passes in rss.py
        mock_data = MagicMock(spec=BangumiModel)
        mock_data.official_title = "My Show"
        mock_data.rss_link = None

        with patch("module.services.rss_feeds.RSSRepository"):
            with patch("module.services.rss_feeds.BangumiRepository"):
                with patch("module.services.rss_feeds.SeriesRepository") as mock_series_cls:
                    with patch("module.api.v1.rss.analyser") as mock_analyser:
                        mock_series_repo = AsyncMock()
                        mock_series_cls.return_value = mock_series_repo
                        mock_series_repo.find_by_canonical_title.return_value = mock_series
                        mock_analyser.link_to_data = AsyncMock(return_value=mock_data)

                        response = client.post(
                            "/api/v1/rss/add",
                            json={
                                "name": "My Show RSS",
                                "url": "https://example.com/rss.xml",
                                "aggregate": False,
                                "parser": "mikan",
                            },
                        )

                        assert response.status_code == 409
                        data = response.json()
                        assert "My Show" in data["msg_en"]
                        assert "42" in data["msg_en"]


@pytest.fixture
def page_shown():
    """The page showed what the mocked repositories hold: the check of
    ``services/shown.py`` (its own tests cover it) lets the delete through."""
    from module.services.shown import Shown

    with patch("module.services.rss_feeds.shown_check.require", AsyncMock(return_value=Shown())):
        yield


@pytest.mark.usefixtures("page_shown")
class TestDeleteRSS:
    """Test DELETE /rss/delete/{rss_id} endpoint."""

    @pytest.mark.asyncio
    async def test_delete_rss_success(self, client):
        """Test successful RSS deletion."""
        with patch("module.services.rss_feeds.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.cascade_delete.return_value = True

            response = client.request("DELETE", "/api/v1/rss/delete/1", json={"shown": {}})

            assert response.status_code == 200
            data = response.json()
            assert data["msg_en"] == "Delete RSS successfully."
            assert data["msg_zh"] == "删除 RSS 成功。"

    @pytest.mark.asyncio
    async def test_delete_rss_failed(self, client):
        """Test failed RSS deletion."""
        with patch("module.services.rss_feeds.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.cascade_delete.return_value = False

            response = client.request("DELETE", "/api/v1/rss/delete/999", json={"shown": {}})

            assert response.status_code == 404
            data = response.json()
            assert data["msg_en"] == "Delete RSS failed."

    @pytest.mark.asyncio
    async def test_delete_rss_with_files_calls_torrents_delete(self, client):
        """When file=true, cascade deletion also trashes downloader files."""
        hashes = ["aaaa1111", "bbbb2222", "cccc3333"]
        with patch("module.services.rss_feeds.RSSRepository") as mock_repo_cls, \
             patch("module.services.rss_feeds.TorrentRepository") as mock_t_cls, \
             patch("module.services.rss_feeds.create_downloader") as mock_create_dl:
            mock_t = AsyncMock()
            mock_t_cls.return_value = mock_t
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.collect_cascade_hashes.return_value = hashes
            mock_repo.cascade_delete.return_value = True

            dl = AsyncMock()
            dl.torrents_delete = AsyncMock(return_value=True)
            mock_create_dl.return_value = dl

            response = client.request("DELETE", "/api/v1/rss/delete/1", params={"file": True}, json={"shown": {}})

            assert response.status_code == 200
            assert [c.args for c in mock_repo.collect_cascade_hashes.await_args_list] == [(1,)]
            dl.torrents_delete.assert_awaited_once()
            args, kwargs = dl.torrents_delete.call_args
            assert list(args[0]) == hashes
            assert args[1] is mock_t.tracked_with_ownership.return_value
            mock_t.tracked_with_ownership.assert_awaited_once_with(hashes)
            assert kwargs.get("delete_files") is True
            mock_repo.cascade_delete.assert_awaited_once_with(1, only=set())

    @pytest.mark.asyncio
    async def test_delete_rss_without_files_skips_downloader(self, client):
        """When file is omitted/false, the downloader must not be touched."""
        with patch("module.services.rss_feeds.RSSRepository") as mock_repo_cls, \
             patch("module.services.rss_feeds.TorrentRepository") as mock_t_cls, \
             patch("module.services.rss_feeds.create_downloader") as mock_create_dl:
            mock_t = AsyncMock()
            mock_t_cls.return_value = mock_t
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.cascade_delete.return_value = True

            response = client.request("DELETE", "/api/v1/rss/delete/1", json={"shown": {}})

            assert response.status_code == 200
            mock_repo.collect_cascade_hashes.assert_not_called()
            mock_create_dl.assert_not_called()


@pytest.mark.usefixtures("page_shown")
class TestDeleteManyRSS:
    """Test POST /rss/delete/many endpoint."""

    @pytest.mark.asyncio
    async def test_delete_many_rss_success(self, client):
        """Test successful batch RSS deletion."""
        with patch("module.services.rss_feeds.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.cascade_delete.return_value = True

            response = client.post("/api/v1/rss/delete/many", json={"rss_ids": [1, 2, 3], "shown": {}})

            assert response.status_code == 200
            data = response.json()
            assert "msg_en" in data

    @pytest.mark.asyncio
    async def test_delete_many_rss_with_files_calls_torrents_delete_per_id(self, client):
        """Batch delete with file=true must delete files for every RSS id."""
        with patch("module.services.rss_feeds.RSSRepository") as mock_repo_cls, \
             patch("module.services.rss_feeds.TorrentRepository") as mock_t_cls, \
             patch("module.services.rss_feeds.create_downloader") as mock_create_dl:
            mock_t = AsyncMock()
            mock_t_cls.return_value = mock_t
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            # Each feed's hashes are read once, inside the change queue.
            mock_repo.collect_cascade_hashes.side_effect = [["h1"], ["h2", "h3"], []]
            mock_repo.cascade_delete.return_value = True

            dl = AsyncMock()
            dl.torrents_delete = AsyncMock(return_value=True)
            mock_create_dl.return_value = dl

            response = client.post(
                "/api/v1/rss/delete/many",
                json={"rss_ids": [1, 2, 3], "shown": {}},
                params={"file": True},
            )

            assert response.status_code == 200
            assert mock_repo.collect_cascade_hashes.await_count == 3
            assert dl.torrents_delete.await_count == 2
            called_hashes = [list(c.args[0]) for c in dl.torrents_delete.await_args_list]
            assert called_hashes == [["h1"], ["h2", "h3"]]


class TestDisableRSS:
    """Test PATCH /rss/disable/{rss_id} endpoint."""

    @pytest.mark.parametrize(
        "disable_result,rss_id,expected_status,expected_msg",
        [
            (True, 1, 200, "Disable RSS successfully."),
            (False, 999, 404, "Disable RSS failed."),
        ],
        ids=["success", "failed"],
    )
    @pytest.mark.asyncio
    async def test_disable_rss(self, client, disable_result, rss_id, expected_status, expected_msg):
        with patch("module.api.v1.rss.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.disable.return_value = disable_result

            response = client.patch(f"/api/v1/rss/disable/{rss_id}")

            assert response.status_code == expected_status
            assert response.json()["msg_en"] == expected_msg


class TestDisableManyRSS:
    """Test POST /rss/disable/many endpoint."""

    @pytest.mark.asyncio
    async def test_disable_many_rss_success(self, client):
        """Test successful batch RSS disable."""
        with patch("module.api.v1.rss.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo

            response = client.post("/api/v1/rss/disable/many", json=[1, 2, 3])

            assert response.status_code == 200
            data = response.json()
            assert "msg_en" in data


class TestUpdateRSS:
    """Test PATCH /rss/update/{rss_id} endpoint."""

    @pytest.mark.asyncio
    async def test_update_rss_success(self, client):
        """Test successful RSS update."""
        with patch("module.services.rss_feeds.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo

            response = client.patch(
                "/api/v1/rss/update/1",
                json={"name": "Updated RSS", "url": "https://new.example.com/rss.xml"},
            )

            assert response.status_code == 200
            data = response.json()
            assert data["msg_en"] == "Update RSS successfully."
            assert data["msg_zh"] == "更新 RSS 成功。"
            mock_repo.update.assert_awaited_once_with(
                1,
                {"name": "Updated RSS", "url": "https://new.example.com/rss.xml"},
            )

    @pytest.mark.asyncio
    async def test_update_rss_name_only_does_not_apply_schema_defaults(self, client):
        """PATCH should only update fields the client explicitly sent."""
        with patch("module.services.rss_feeds.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo

            response = client.patch(
                "/api/v1/rss/update/1",
                json={"name": "Renamed RSS"},
            )

            assert response.status_code == 200
            mock_repo.update.assert_awaited_once_with(1, {"name": "Renamed RSS"})

    @pytest.mark.asyncio
    async def test_update_rss_failed(self, client):
        """Test failed RSS update."""
        with patch("module.services.rss_feeds.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.update.side_effect = ValueError("Not found")

            response = client.patch(
                "/api/v1/rss/update/999",
                json={"name": "Updated RSS"},
            )

            assert response.status_code == 404
            data = response.json()
            assert data["msg_en"] == "Update RSS failed."


class TestEnableManyRSS:
    """Test POST /rss/enable/many endpoint."""

    @pytest.mark.asyncio
    async def test_enable_many_rss_success(self, client):
        """Test successful batch RSS enable."""
        with patch("module.api.v1.rss.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo

            response = client.post("/api/v1/rss/enable/many", json=[1, 2, 3])

            assert response.status_code == 200
            data = response.json()
            assert "msg_en" in data


class TestRefreshRSS:
    """Test GET /rss/refresh/all and /rss/refresh/{rss_id} endpoints."""

    @pytest.mark.asyncio
    async def test_refresh_all_rss_success(self, client):
        """Test successful refresh of all RSS feeds."""
        with (
            patch(
                "module.scheduler.jobs.rss_refresh.try_acquire_refresh_lock",
                new_callable=AsyncMock,
            ) as mock_acquire,
            patch(
                "module.scheduler.jobs.rss_refresh.run_refresh_once",
                new_callable=AsyncMock,
            ) as mock_refresh,
        ):
            mock_lock = MagicMock()
            mock_acquire.return_value = mock_lock
            mock_refresh.return_value = MagicMock(ok=True, error=None)

            response = client.post("/api/v1/rss/refresh/all")

            assert response.status_code == 200
            data = response.json()
            assert data["msg_en"] == "Refresh all RSS successfully."
            assert data["msg_zh"] == "刷新 RSS 成功。"
            mock_refresh.assert_awaited_once_with(rss_id=None)
            mock_lock.release.assert_called_once()

    @pytest.mark.asyncio
    async def test_refresh_single_rss_success(self, client):
        """Test successful refresh of a single RSS feed."""
        with (
            patch(
                "module.scheduler.jobs.rss_refresh.try_acquire_refresh_lock",
                new_callable=AsyncMock,
            ) as mock_acquire,
            patch(
                "module.scheduler.jobs.rss_refresh.run_refresh_once",
                new_callable=AsyncMock,
            ) as mock_refresh,
        ):
            mock_lock = MagicMock()
            mock_acquire.return_value = mock_lock
            mock_refresh.return_value = MagicMock(ok=True, error=None)

            response = client.post("/api/v1/rss/refresh/1")

            assert response.status_code == 200
            data = response.json()
            assert data["msg_en"] == "Refresh RSS successfully."
            assert data["msg_zh"] == "刷新 RSS 成功。"
            mock_refresh.assert_awaited_once_with(rss_id=1)
            mock_lock.release.assert_called_once()

    @pytest.mark.asyncio
    async def test_refresh_returns_409_when_locked(self, client):
        with patch(
            "module.scheduler.jobs.rss_refresh.try_acquire_refresh_lock",
            new_callable=AsyncMock,
        ) as mock_acquire:
            mock_acquire.return_value = None

            response = client.post("/api/v1/rss/refresh/1")

        assert response.status_code == 409

    @pytest.mark.asyncio
    async def test_refresh_returns_500_when_pipeline_fails(self, client):
        with (
            patch(
                "module.scheduler.jobs.rss_refresh.try_acquire_refresh_lock",
                new_callable=AsyncMock,
            ) as mock_acquire,
            patch(
                "module.scheduler.jobs.rss_refresh.run_refresh_once",
                new_callable=AsyncMock,
            ) as mock_refresh,
        ):
            mock_lock = MagicMock()
            mock_acquire.return_value = mock_lock
            mock_refresh.return_value = MagicMock(ok=False, error="Config error")

            response = client.post("/api/v1/rss/refresh/1")

        assert response.status_code == 500
        assert response.json()["error"] == "Config error"
        mock_lock.release.assert_called_once()


class TestGetRSSTorrent:
    """Test GET /rss/torrent endpoint."""

    @pytest.mark.asyncio
    async def test_get_rss_torrent_success(self, client):
        """Test successful retrieval of RSS torrent status."""
        db_torrent1 = MagicMock()
        db_torrent1.id = 1
        db_torrent1.name = "Torrent 1"
        db_torrent1.url = "https://example.com/t1"
        db_torrent1.downloaded = True
        db_torrent1.hash = "abc123"

        db_torrent2 = MagicMock()
        db_torrent2.id = 2
        db_torrent2.name = "Torrent 2"
        db_torrent2.url = "https://example.com/t2"
        db_torrent2.downloaded = False
        db_torrent2.hash = "def456"

        online_torrent = MagicMock()
        online_torrent.hash = "abc123"
        online_torrent.state = "completed"
        online_torrent.progress = 1.0

        with patch("module.services.torrent_status.TorrentRepository") as mock_t_cls:
            with patch("module.services.torrent_status.create_downloader") as mock_dl:
                mock_t = AsyncMock()
                mock_t_cls.return_value = mock_t
                # endpoint uses get_visible_by_rss (not get_by_rss)
                db_torrent1.pikpak_cloud_path = None
                db_torrent2.pikpak_cloud_path = None
                mock_t.get_visible_by_rss.return_value = [db_torrent1, db_torrent2]

                mock_downloader = AsyncMock()
                mock_dl.return_value = mock_downloader
                mock_downloader.torrents_info.return_value = [online_torrent]

                response = client.get("/api/v1/rss/torrent", params={"rss_id": 1})

                assert response.status_code == 200
                data = response.json()
                assert isinstance(data, list)
                assert len(data) == 2

    @pytest.mark.asyncio
    async def test_get_rss_torrent_empty(self, client):
        """Test retrieval when no torrents exist for RSS."""
        with patch("module.services.torrent_status.TorrentRepository") as mock_t_cls:
            with patch("module.services.torrent_status.create_downloader") as mock_dl:
                mock_t = AsyncMock()
                mock_t_cls.return_value = mock_t
                # endpoint uses get_visible_by_rss (not get_by_rss)
                mock_t.get_visible_by_rss.return_value = []
                mock_dl.return_value = AsyncMock()

                response = client.get("/api/v1/rss/torrent", params={"rss_id": 1})

                assert response.status_code == 200
                data = response.json()
                assert data == []


class TestRecreateRSS:
    """Test POST /rss/recreate/{rss_id} endpoint."""

    @pytest.mark.asyncio
    async def test_recreate_rss_success(self, client):
        """Test successful RSS rule recreation (non-aggregate)."""
        mock_rss = _mock_rss_obj(aggregate=False)

        with patch("module.api.v1.rss.RSSRepository") as mock_repo_cls:
            with patch("module.api.v1.rss.AsyncRSSAnalyserAdapter") as mock_adapter_cls:
                mock_repo = AsyncMock()
                mock_repo_cls.return_value = mock_repo
                mock_repo.get_by_id.return_value = mock_rss

                mock_local = AsyncMock()
                mock_adapter_cls.return_value = mock_local
                # Return a ResponseModel to trigger the non-Bangumi branch
                mock_local.link_to_data.return_value = ResponseModel(
                    status=False, status_code=404,
                    msg_en="Cannot parse", msg_zh="无法解析",
                )

                response = client.post("/api/v1/rss/recreate/1")

                assert response.status_code == 404
                assert response.json()["msg_en"] == "Cannot parse"

    @pytest.mark.asyncio
    async def test_recreate_rss_not_found(self, client):
        """Test recreate when RSS not found."""
        with patch("module.api.v1.rss.RSSRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.get_by_id.return_value = None

            response = client.post("/api/v1/rss/recreate/999")

            assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_recreate_rss_with_manual_override(self, client):
        """Test RSS recreation with manual parameters."""
        mock_rss = _mock_rss_obj(aggregate=False)

        with patch("module.api.v1.rss.RSSRepository") as mock_repo_cls:
            with patch("module.api.v1.rss.AsyncRSSAnalyserAdapter") as mock_adapter_cls:
                mock_repo = AsyncMock()
                mock_repo_cls.return_value = mock_repo
                mock_repo.get_by_id.return_value = mock_rss

                mock_local = AsyncMock()
                mock_adapter_cls.return_value = mock_local
                mock_local.link_to_data.return_value = ResponseModel(
                    status=False, status_code=404,
                    msg_en="Cannot parse", msg_zh="无法解析",
                )

                response = client.post(
                    "/api/v1/rss/recreate/1",
                    params={
                        "official_title": "Custom Title",
                        "season": 2,
                        "group_name": "CustomGroup",
                    },
                )

                assert response.status_code == 404
                assert response.json()["msg_en"] == "Cannot parse"


class TestGetPendingCount:
    """Test GET /rss/{rss_id}/pending-count endpoint."""

    @pytest.mark.asyncio
    async def test_get_pending_count_success(self, client):
        """Test successful retrieval of pending bangumi count."""
        with patch("module.api.v1.rss.RSSRepository") as mock_rss_cls:
            with patch("module.api.v1.rss.BangumiRepository") as mock_b_cls:
                mock_rss = AsyncMock()
                mock_rss_cls.return_value = mock_rss
                mock_rss.get_by_id.return_value = _mock_rss_obj(aggregate=False)

                mock_b = AsyncMock()
                mock_b_cls.return_value = mock_b
                mock_b.count_pending_by_rss_id.return_value = 5
                mock_b.get_by_rss.return_value = [MagicMock()]

                response = client.get("/api/v1/rss/1/pending-count")

                assert response.status_code == 200
                data = response.json()
                assert "pending_count" in data
                assert data["pending_count"] == 5

    @pytest.mark.asyncio
    async def test_get_pending_count_marks_normal_rss_without_rule_for_review(self, client):
        """A copied normal RSS row without bangumi should surface in RSS page."""
        with patch("module.api.v1.rss.RSSRepository") as mock_rss_cls:
            with patch("module.api.v1.rss.BangumiRepository") as mock_b_cls:
                mock_rss = AsyncMock()
                mock_rss_cls.return_value = mock_rss
                mock_rss.get_by_id.return_value = _mock_rss_obj(aggregate=False)

                mock_b = AsyncMock()
                mock_b_cls.return_value = mock_b
                mock_b.count_pending_by_rss_id.return_value = 0
                mock_b.get_by_rss.return_value = []

                response = client.get("/api/v1/rss/5/pending-count")

                assert response.status_code == 200
                data = response.json()
                assert data["pending_count"] == 1

    @pytest.mark.asyncio
    async def test_get_pending_count_does_not_mark_aggregate_without_rules(self, client):
        with patch("module.api.v1.rss.RSSRepository") as mock_rss_cls:
            with patch("module.api.v1.rss.BangumiRepository") as mock_b_cls:
                mock_rss = AsyncMock()
                mock_rss_cls.return_value = mock_rss
                mock_rss.get_by_id.return_value = _mock_rss_obj(aggregate=True)

                mock_b = AsyncMock()
                mock_b_cls.return_value = mock_b
                mock_b.count_pending_by_rss_id.return_value = 0
                mock_b.get_by_rss.return_value = []

                response = client.get("/api/v1/rss/1/pending-count")

                assert response.status_code == 200
                assert response.json()["pending_count"] == 0

    @pytest.mark.asyncio
    async def test_get_pending_count_missing_rss(self, client):
        with patch("module.api.v1.rss.RSSRepository") as mock_rss_cls:
            mock_b = AsyncMock()
            mock_rss_cls.return_value = mock_b
            mock_b.get_by_id.return_value = None

            response = client.get("/api/v1/rss/1/pending-count")

            assert response.status_code == 404


class TestGetPendingBangumi:
    """Test GET /rss/{rss_id}/pending endpoint."""

    @pytest.mark.asyncio
    async def test_get_pending_bangumi_success(self, client):
        """Test successful retrieval of pending bangumi list."""
        from module.domain.models.bangumi import Bangumi as OrmBangumi
        from module.domain.models.series import Series

        def _pending(id, title):
            return OrmBangumi(
                id=id, pending_review=True, rss_id=1, group_name="G", dpi="1080p",
                source="WEB", subtitle="CHT", filter="1080p",
                rss_link="https://example.com/rss", added=False, deleted=False,
                eps_collect=False, offset=0, rule_name="R",
                path_override="/tmp/test", global_filter_matches=None,
                version=1,
                series=Series(
                    canonical_title=title, season=1, year=2024, root_path="/tmp",
                    version=1,
                    poster_url="https://example.com/poster.jpg",
                ),
            )

        mock_bangumi1 = _pending(1, "Pending Bangumi 1")
        mock_bangumi2 = _pending(2, "Pending Bangumi 2")

        with patch("module.api.v1.rss.BangumiRepository") as mock_b_cls:
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_pending_review.return_value = [mock_bangumi1, mock_bangumi2]

            response = client.get("/api/v1/rss/1/pending")

            assert response.status_code == 200
            data = response.json()
            assert isinstance(data, list)
            assert len(data) == 2


class TestGetAggregatePending:
    """Test GET /rss/aggregate/pending/{rss_id} endpoint."""

    @pytest.mark.asyncio
    async def test_get_aggregate_pending_success(self, client):
        """Test successful retrieval of aggregate RSS pending bangumi."""
        mock_rss = _mock_rss_obj(id=1, aggregate=True)

        mock_pending_bangumi = MagicMock()
        for k, v in dict(
            id=1, rss_id=1, official_title="Pending 1", pending_review=True,
            global_filter_matches="1080p,WEB", year="2024", title_raw="Test",
            season=1, season_raw="S01", group_name="Group", dpi="1080p",
            source="WEB", subtitle="CHT", filter="1080p",
            rss_link="https://example.com/rss",
            poster_link="https://example.com/poster.jpg",
        ).items():
            setattr(mock_pending_bangumi, k, v)

        with patch("module.api.v1.rss.RSSRepository") as mock_r_cls:
            with patch("module.api.v1.rss.BangumiRepository") as mock_b_cls:
                mock_r = AsyncMock()
                mock_r_cls.return_value = mock_r
                mock_r.get_by_id.return_value = mock_rss

                mock_b = AsyncMock()
                mock_b_cls.return_value = mock_b
                mock_b.get_pending_review.return_value = [mock_pending_bangumi]
                mock_b.count_active_by_rss_id.return_value = 3

                response = client.get("/api/v1/rss/aggregate/pending/1")

                assert response.status_code == 200
                data = response.json()
                assert "pending_count" in data
                assert "active_count" in data
                assert "bangumi" in data

    @pytest.mark.asyncio
    async def test_get_aggregate_pending_fields_use_series(self, client):
        """Display fields come from the series."""
        from module.domain.models.bangumi import Bangumi as OrmBangumi
        from module.domain.models.series import Series

        mock_rss = _mock_rss_obj(id=1, aggregate=True)
        with_series = OrmBangumi(
            id=1, rss_id=1, pending_review=True, global_filter_matches="1080p, WEB",
            group_name="Group", dpi="1080p", source="WEB", subtitle="CHT",
            filter="", rss_link="https://example.com/rss",
            series=Series(
                canonical_title="Frieren", year=2023, season=2,
                poster_url="posters/f.jpg",
            ),
        )

        with patch("module.api.v1.rss.RSSRepository") as mock_r_cls, \
             patch("module.api.v1.rss.BangumiRepository") as mock_b_cls:
            mock_r = AsyncMock()
            mock_r_cls.return_value = mock_r
            mock_r.get_by_id.return_value = mock_rss
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_pending_review.return_value = [with_series]
            mock_b.count_active_by_rss_id.return_value = 0

            response = client.get("/api/v1/rss/aggregate/pending/1")

        assert response.status_code == 200
        [first] = response.json()["bangumi"]
        assert (first["official_title"], first["year"], first["season"], first["poster_link"]) == (
            "Frieren", 2023, 2, "posters/f.jpg"
        )
        assert first["global_filter_matches"] == ["1080p", "WEB"]

    @pytest.mark.asyncio
    async def test_get_aggregate_pending_not_aggregate(self, client):
        """Test error when RSS is not aggregate type."""
        mock_rss = _mock_rss_obj(id=1, aggregate=False)

        with patch("module.api.v1.rss.RSSRepository") as mock_r_cls:
            with patch("module.api.v1.rss.BangumiRepository"):
                mock_r = AsyncMock()
                mock_r_cls.return_value = mock_r
                mock_r.get_by_id.return_value = mock_rss

                response = client.get("/api/v1/rss/aggregate/pending/1")

                assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_get_pending_torrent_preview_uses_bangumi_torrents_only(self, client):
        """Pending preview returns torrents already bound to that bangumi."""
        mock_rss = _mock_rss_obj(id=1, aggregate=True)

        mock_bangumi = MagicMock()
        mock_bangumi.id = 21
        mock_bangumi.rss_id = 1
        mock_bangumi.pending_review = True
        mock_bangumi.filter = "720,合集"

        keep_torrent = MagicMock()
        keep_torrent.name = "[LoliHouse] Target Show - 03 [1080p]"
        keep_torrent.url = "magnet:?xt=urn:btih:keep"
        keep_torrent.homepage = "https://mikanani.me/Home/Episode/keep"
        keep_torrent.hash = "keep"

        filtered_torrent = MagicMock()
        filtered_torrent.name = "[LoliHouse] Target Show - 04 [720p]"
        filtered_torrent.url = "magnet:?xt=urn:btih:filtered"
        filtered_torrent.homepage = "https://mikanani.me/Home/Episode/filtered"
        filtered_torrent.hash = "filtered"

        with patch(
            "module.services.rss_feeds.RSSEngine.collect_pending_candidates_from_source",
            new_callable=AsyncMock,
        ) as mock_collect, patch("module.services.rss_feeds.RSSRepository") as mock_r_cls:
            with patch("module.services.rss_feeds.BangumiRepository") as mock_b_cls:
                with patch("module.services.rss_feeds.TorrentRepository") as mock_t_cls:
                    mock_collect.return_value = 0
                    mock_r = AsyncMock()
                    mock_r_cls.return_value = mock_r
                    mock_r.get_by_id.return_value = mock_rss

                    mock_b = AsyncMock()
                    mock_b_cls.return_value = mock_b
                    mock_b.get_by_id.return_value = mock_bangumi

                    mock_t = AsyncMock()
                    mock_t_cls.return_value = mock_t
                    mock_t.get_visible_by_bangumi.return_value = [
                        keep_torrent,
                        filtered_torrent,
                    ]

                    response = client.get(
                        "/api/v1/rss/aggregate/pending/1/21/torrents",
                        params={"_filter": "720"},
                    )

        assert response.status_code == 200
        data = response.json()
        assert [t["name"] for t in data] == [
            "[LoliHouse] Target Show - 03 [1080p]",
            "[LoliHouse] Target Show - 04 [720p]",
        ]
        assert data[0]["filter"] is False
        assert data[1]["filter"] is True
        mock_t.get_visible_by_bangumi.assert_awaited_once_with(21)

    async def test_get_pending_torrent_preview_syncs_source_candidates(self, client):
        """Pending preview follows eps_complete_from_source before returning."""
        from module.conf import settings

        mock_rss = _mock_rss_obj(id=1, aggregate=True)

        mock_bangumi = MagicMock()
        mock_bangumi.id = 21
        mock_bangumi.rss_id = 1
        mock_bangumi.pending_review = True
        mock_bangumi.filter = "简"

        source_torrent = MagicMock()
        source_torrent.name = "[LoliHouse] Target Show - 01 [简繁]"
        source_torrent.url = "magnet:?xt=urn:btih:source"
        source_torrent.homepage = "https://mikanani.me/Home/Episode/source"
        source_torrent.hash = "source"

        with patch.object(settings.bangumi_manage, "eps_complete", True), \
             patch.object(settings.bangumi_manage, "eps_complete_from_source", True), \
             patch(
                 "module.services.rss_feeds.RSSEngine.collect_pending_candidates_from_source",
                 new_callable=AsyncMock,
             ) as mock_collect, \
             patch("module.services.rss_feeds.RSSRepository") as mock_r_cls, \
             patch("module.services.rss_feeds.BangumiRepository") as mock_b_cls, \
             patch("module.services.rss_feeds.TorrentRepository") as mock_t_cls:
            mock_collect.return_value = 1

            mock_r = AsyncMock()
            mock_r_cls.return_value = mock_r
            mock_r.get_by_id.return_value = mock_rss

            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_by_id.return_value = mock_bangumi

            mock_t = AsyncMock()
            mock_t_cls.return_value = mock_t
            mock_t.get_visible_by_bangumi.return_value = [source_torrent]

            response = client.get(
                "/api/v1/rss/aggregate/pending/1/21/torrents",
            )

        assert response.status_code == 200
        assert response.json() == [
            {
                "name": "[LoliHouse] Target Show - 01 [简繁]",
                "url": "magnet:?xt=urn:btih:source",
                "homepage": "https://mikanani.me/Home/Episode/source",
                "filter": True,
                "hash": "source",
            }
        ]
        mock_collect.assert_awaited_once()


@pytest.mark.asyncio
class TestDeleteRSSFilesOwnership:
    """Deleting an RSS with files keeps files another subscription still uses."""

    HASH_SHARED = "a" * 40
    HASH_OWN = "b" * 40
    FOLDER = "/Old/Season 1"

    async def _seed(self, session, other_row_state):
        from module.domain.models.bangumi import Bangumi
        from module.domain.models.rss import RSSItem
        from module.domain.models.series import Series
        from module.domain.models.torrent import Torrent

        session.add_all([RSSItem(id=i, url=f"https://example.org/{i}") for i in (1, 2)])
        session.add(Series(id=1, canonical_title="Old", normalized_title="old", root_path="/Old"))
        session.add_all([
            Bangumi(id=i, series_id=1, rss_id=i, mikan_subgroup_id=i) for i in (1, 2)
        ])
        session.add(Torrent(
            id=1, bangumi_id=1, rss_id=1, hash=self.HASH_SHARED,
            name="[A] Old - 01.mkv", downloaded=True, pikpak_cloud_path=self.FOLDER,
        ))
        session.add(Torrent(
            id=2, bangumi_id=2, rss_id=2, hash=self.HASH_SHARED, name="", url="",
            downloaded=True, state=other_row_state,
        ))
        await session.commit()

    async def _delete_rss_2(self, session):
        from module.api.v1 import rss as rss_api
        from module.services import rss_feeds

        downloader = AsyncMock()
        with patch.object(rss_feeds, "create_downloader", return_value=downloader):
            response = await rss_api.delete_rss(2, True, await shown_of(session, feeds=[2]), session)
        assert response.status_code == 200
        return downloader

    async def test_a_failed_file_delete_keeps_the_feed_to_retry(self, db_session):
        from module.api.v1 import rss as rss_api
        from module.domain.models.rss import RSSItem
        from module.domain.models.torrent import TorrentState
        from module.services import rss_feeds

        await self._seed(db_session, TorrentState.EXCLUDED)
        downloader = AsyncMock()
        downloader.torrents_delete.side_effect = RuntimeError("too frequent")

        with patch.object(rss_feeds, "create_downloader", return_value=downloader), \
                pytest.raises(RuntimeError):
            await rss_api.delete_rss(1, True, await shown_of(db_session, feeds=[1]), db_session)

        await db_session.rollback()
        assert await db_session.get(RSSItem, 1) is not None
        downloader.torrents_delete.assert_awaited_once()

    async def test_excluded_sentinel_does_not_trash_other_rss_folder(self, db_session):
        from module.domain.models.torrent import Torrent, TorrentState

        await self._seed(db_session, TorrentState.EXCLUDED)

        downloader = await self._delete_rss_2(db_session)

        deleted = [h for call in downloader.torrents_delete.await_args_list for h in call.args[0]]
        assert self.HASH_SHARED not in deleted
        survivor = await db_session.get(Torrent, 1)
        assert survivor is not None
        assert survivor.pikpak_cloud_path == self.FOLDER

    async def test_hash_owned_by_other_rss_bangumi_is_skipped(self, db_session):
        from module.domain.models.torrent import Torrent, TorrentState

        await self._seed(db_session, TorrentState.PENDING)
        db_session.add(Torrent(
            id=3, bangumi_id=2, rss_id=2, hash=self.HASH_OWN,
            name="[B] Old - 01.mkv", downloaded=True, pikpak_cloud_path=self.FOLDER,
        ))
        await db_session.commit()

        downloader = await self._delete_rss_2(db_session)

        downloader.torrents_delete.assert_awaited_once()
        hashes, tracked = downloader.torrents_delete.await_args.args
        assert list(hashes) == [self.HASH_OWN]
        assert [
            (t.hash, t.save_path, await tracked.owns_folder(t)) for t in tracked.torrents
        ] == [
            (self.HASH_OWN, self.FOLDER, False)
        ]
