"""API contract tests for bangumi endpoints."""
import asyncio
import sys
from datetime import datetime, timedelta
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from module.api.v1.bangumi import router as bangumi_router
from module.domain.card_completion import EpisodeFacts, after_scan
from module.domain.models.bangumi import Bangumi as OrmBangumi
from module.domain.models.series import Series
from module.domain.value_objects import ResponseModel
from module.repositories.torrent import CardEpisodes
from module.services import card_status
from module.services.rss_engine import BackfillResult


@pytest.fixture
def app():
    from module.api.middleware.auth import get_current_user
    from module.database.engine import get_db_session

    app = FastAPI()
    app.include_router(bangumi_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: "testuser"

    async def mock_get_session():
        yield AsyncMock()

    app.dependency_overrides[get_db_session] = mock_get_session
    return app


@pytest.fixture
def client(app):
    return TestClient(app)


T0 = datetime(2026, 12, 1, 12, 0)


@pytest.fixture
def forbid_downloader(monkeypatch):
    """Every create_downloader a loaded module.* holds fails the test."""
    def refuse(*_args, **_kwargs):
        raise AssertionError("/get/all must never reach the downloader")

    for loaded in tuple(sys.modules.values()):
        if getattr(loaded, "__name__", "").startswith("module.") and hasattr(loaded, "create_downloader"):
            monkeypatch.setattr(loaded, "create_downloader", refuse)


def _mock_bangumi_obj(**overrides):
    defaults = dict(
        id=1, official_title="Test Bangumi",
        title_raw="[Group] Test Bangumi - 01 [1080p]",
        season=1, season_raw="S01", group_name="Group",
        dpi="1080p", source="WEB-DL", subtitle="CHT",
        filter="1080p,WEB-DL", rss_link="https://example.com/rss",
        poster_link="https://example.com/poster.jpg", year="2024",
        added=True, deleted=False, eps_collect=False, offset=0,
        rule_name="Test Bangumi", save_path="/downloads/Bangumi/Test Bangumi",
        rss_id=1, pending_review=False, global_filter_matches=None,
    )
    defaults.update(overrides)
    m = MagicMock()
    for k, v in defaults.items():
        setattr(m, k, v)
    if not hasattr(m, "series"):
        m.series = MagicMock(
            canonical_title=defaults["official_title"],
            season=defaults["season"],
            poster_url=defaults["poster_link"] or None,
        )
    return m


def _orm_bangumi(id=1, official_title="Test Bangumi", season=1):
    """A transient ORM row with its series, as the repository returns it."""
    return OrmBangumi(
        id=id, rss_id=1, group_name="Group", dpi="1080p", source="WEB-DL",
        subtitle="CHT", eps_collect=False, offset=0, filter="1080p,WEB-DL",
        rss_link="https://example.com/rss", added=True, rule_name="Test Bangumi",
        deleted=False, pending_review=False, global_filter_matches=None,
        version=1,
        series=Series(
            canonical_title=official_title, season=season, year=2024, version=1,
            root_path="/downloads/Bangumi/Test Bangumi",
            poster_url="https://example.com/poster.jpg",
        ),
    )


class TestGetAllBangumi:
    """The card exists to show PikPak errors at a glance, the moment the page
    opens: /get/all answers from the database and the last downloader scan,
    never from the downloader itself."""

    @pytest.mark.asyncio
    async def test_get_all_success(self, client):
        mock_list = [
            _orm_bangumi(id=1, official_title="Test Bangumi 1"),
            _orm_bangumi(id=2, official_title="Test Bangumi 2", season=2),
        ]
        with patch("module.services.card_status.BangumiRepository") as mock_repo_cls, \
             patch("module.services.card_status.TorrentRepository") as mock_torrent_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.get_listed.return_value = mock_list
            mock_torrent = AsyncMock()
            mock_torrent_cls.return_value = mock_torrent
            mock_torrent.card_episodes.return_value = {1: CardEpisodes(0, []), 2: CardEpisodes(0, [])}
            response = client.get("/api/v1/bangumi/get/all")
            assert response.status_code == 200
            data = response.json()
            assert isinstance(data, list)
            assert len(data) == 2

    @pytest.mark.asyncio
    async def test_get_all_empty(self, client):
        with patch("module.services.card_status.BangumiRepository") as mock_repo_cls, \
             patch("module.services.card_status.TorrentRepository") as mock_torrent_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.get_listed.return_value = []
            mock_torrent = AsyncMock()
            mock_torrent_cls.return_value = mock_torrent
            mock_torrent.card_episodes.return_value = {}
            response = client.get("/api/v1/bangumi/get/all")
            assert response.status_code == 200
            assert response.json() == []

    @pytest.mark.asyncio
    async def test_get_all_returns_counts_without_the_downloader(self, client, forbid_downloader):
        """Counts arrive with the list, so the card shows X/Y with no
        spinner; a disabled card has no completed count."""
        enabled = _orm_bangumi(id=1, official_title="Test")
        disabled = _orm_bangumi(id=2, official_title="Off")
        disabled.deleted = True
        done = EpisodeFacts("a" * 40, T0)
        with patch("module.services.card_status.BangumiRepository") as mock_repo_cls, \
             patch("module.services.card_status.TorrentRepository") as mock_torrent_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.get_listed.return_value = [enabled, disabled]
            mock_torrent = AsyncMock()
            mock_torrent_cls.return_value = mock_torrent
            mock_torrent.card_episodes.return_value = {
                1: CardEpisodes(3, [done, EpisodeFacts("b" * 40, None)]),
                2: CardEpisodes(1, [done]),
            }
            response = client.get("/api/v1/bangumi/get/all")
        assert response.status_code == 200
        data = response.json()
        assert [(b["torrent_count"], b["episode_count"], b["completed_count"]) for b in data] == [
            (3, 2, 1), (1, 1, None),
        ]

    @pytest.mark.asyncio
    async def test_get_all_answers_while_a_scan_hangs(self, app, forbid_downloader):
        """A scan that hangs (PikPak slow or down) never holds up the page,
        and the cards keep the last scan's errors meanwhile."""
        card_status.CLOUD_STATUS.snapshot = after_scan({}, ["a" * 40], {"a" * 40: "error"}, T0 + timedelta(hours=1))
        never = asyncio.Event()

        async def hang():
            await never.wait()
            return {}

        scanning = asyncio.create_task(card_status.CLOUD_STATUS.refresh(["a" * 40], hang))
        await asyncio.sleep(0)
        try:
            with patch("module.services.card_status.BangumiRepository") as mock_repo_cls, \
                 patch("module.services.card_status.TorrentRepository") as mock_torrent_cls:
                mock_repo_cls.return_value.get_listed = AsyncMock(return_value=[_orm_bangumi(id=1)])
                mock_torrent_cls.return_value.card_episodes = AsyncMock(return_value={
                    1: CardEpisodes(2, [EpisodeFacts("a" * 40, T0), EpisodeFacts("b" * 40, T0)]),
                })
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
                    async with asyncio.timeout(1):
                        response = await http.get("/api/v1/bangumi/get/all")
            assert not scanning.done()
            assert response.status_code == 200
            assert response.json()[0]["completed_count"] == 1
        finally:
            scanning.cancel()

    def test_completion_status_is_gone(self, client):
        """The counts come with /get/all; the second request is gone."""
        assert client.get("/api/v1/bangumi/completion-status").status_code == 404


class TestGetBangumiById:

    @pytest.mark.asyncio
    async def test_get_by_id_success(self, client):
        with patch("module.api.v1.bangumi.BangumiRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.get_by_id.return_value = _orm_bangumi()
            response = client.get("/api/v1/bangumi/get/1")
            assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_get_by_id_not_found(self, client):
        with patch("module.api.v1.bangumi.BangumiRepository") as mock_repo_cls:
            mock_repo = AsyncMock()
            mock_repo_cls.return_value = mock_repo
            mock_repo.get_by_id.return_value = None
            response = client.get("/api/v1/bangumi/get/999")
            assert response.status_code == 404


@pytest.fixture
def page_shown():
    """The page showed what the mocked repositories hold: the check of
    ``services/shown.py`` (its own tests cover it) lets the delete through."""
    from module.services.shown import Shown

    with patch("module.services.bangumi_rules.shown_check.require", AsyncMock(return_value=Shown())):
        yield


class TestUpdateBangumi:

    @pytest.mark.asyncio
    async def test_update_success(self, client):
        update_data = {
            "official_title": "Updated Bangumi", "title_raw": "[Group] Updated - 01",
            "season": 2, "season_raw": "S02", "group_name": "Group",
            "dpi": "1080p", "source": "WEB-DL", "subtitle": "CHT",
            "filter": "1080p", "rss_link": "https://example.com/new",
            "poster_link": "", "year": "2024", "added": False, "deleted": False,
            "eps_collect": False, "offset": 0, "rule_name": "Updated Bangumi",
            "save_path": "/downloads", "rss_id": 1, "version": 1,
        }
        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls:
            with patch("module.services.bangumi_rules.TorrentRepository") as mock_t_cls:
                with patch("module.services.bangumi_rules.create_downloader") as mock_dl:
                    with patch("module.services.bangumi_rules.RenamerService") as mock_renamer_cls:
                        mock_b = AsyncMock()
                        mock_b_cls.return_value = mock_b
                        mock_b.get_by_id.return_value = _orm_bangumi()
                        mock_t = AsyncMock()
                        mock_t_cls.return_value = mock_t
                        mock_dl.return_value = AsyncMock()
                        mock_dl.return_value.move_torrent = AsyncMock()
                        mock_dl.return_value.torrents_info = AsyncMock(return_value=[])
                        mock_renamer = AsyncMock()
                        mock_renamer_cls.return_value = mock_renamer
                        mock_renamer.rename_bangumi.return_value = [{"torrent_id": 1, "file_count": 2}]
                        with patch("module.services.bangumi_rules.settings"):
                            response = client.patch("/api/v1/bangumi/update/1", json=update_data)
                        assert response.status_code == 200
                        data = response.json()
                        assert "msg_en" in data
                        mock_renamer.rename_bangumi.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_not_found(self, client):
        update_data = {
            "official_title": "Updated Bangumi", "title_raw": "[Group] Updated - 01",
            "season": 2, "season_raw": "S02", "group_name": "Group",
            "dpi": "1080p", "source": "WEB-DL", "subtitle": "CHT",
            "filter": "1080p", "rss_link": "https://example.com/new",
            "poster_link": "", "year": "2024", "added": False, "deleted": False,
            "eps_collect": False, "offset": 0, "rule_name": "Updated Bangumi",
            "save_path": "/downloads", "rss_id": 1, "version": 1,
        }
        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls:
            with patch("module.services.bangumi_rules.TorrentRepository"):
                with patch("module.services.bangumi_rules.create_downloader"):
                    mock_b = AsyncMock()
                    mock_b_cls.return_value = mock_b
                    mock_b.get_by_id.return_value = None
                    with patch("module.services.bangumi_rules.settings"):
                        response = client.patch("/api/v1/bangumi/update/999", json=update_data)
                    assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_update_returns_409_when_rename_lock_held(self, client):
        update_data = {
            "official_title": "Updated Bangumi", "title_raw": "[Group] Updated - 01",
            "season": 2, "season_raw": "S02", "group_name": "Group",
            "dpi": "1080p", "source": "WEB-DL", "subtitle": "CHT",
            "filter": "1080p", "rss_link": "https://example.com/new",
            "poster_link": "", "year": "2024", "added": False, "deleted": False,
            "eps_collect": False, "offset": 0, "rule_name": "Updated Bangumi",
            "save_path": "/downloads", "rss_id": 1, "version": 1,
        }
        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls:
            with patch("module.concurrency.rename_lock.try_acquire_rename_lock", new=AsyncMock(return_value=None)):
                mock_b = AsyncMock()
                mock_b_cls.return_value = mock_b
                mock_b.get_by_id.return_value = _mock_bangumi_obj(version=1)

                response = client.patch("/api/v1/bangumi/update/1", json=update_data)

                assert response.status_code == 409
                body = response.json()
                assert body["msg_en"] == "Rename is already in progress. Please try Apply again shortly."


@pytest.mark.usefixtures("page_shown")
class TestDeleteBangumi:

    @pytest.mark.asyncio
    async def test_delete_success(self, client):
        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls:
            with patch("module.services.bangumi_rules.TorrentRepository"):
                mock_b = AsyncMock()
                mock_b_cls.return_value = mock_b
                mock_b.get_by_id.return_value = _mock_bangumi_obj()
                response = client.request("DELETE", "/api/v1/bangumi/delete/1", params={"file": False}, json={"shown": {}})
                assert response.status_code == 200
                assert "msg_en" in response.json()


@pytest.mark.usefixtures("page_shown")
class TestDeleteManyBangumi:

    @pytest.mark.asyncio
    async def test_delete_many_success(self, client):
        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls:
            with patch("module.services.bangumi_rules.TorrentRepository"):
                mock_b = AsyncMock()
                mock_b_cls.return_value = mock_b
                mock_b.delete_many.return_value = 3
                response = client.request("DELETE", "/api/v1/bangumi/delete", json={"bangumi_id": [1, 2, 3], "shown": {}}, params={"file": False})
                assert response.status_code == 200
                assert "msg_en" in response.json()

    @pytest.mark.asyncio
    async def test_delete_many_with_files_calls_torrents_delete(self, client):
        """DELETE /bangumi/delete with file=true must invoke
        downloader.torrents_delete with the hashes of every torrent tied to
        the affected bangumi. Regression: batch delete was silently
        skipping the downloader call, leaving PikPak files orphaned.
        """
        # Bangumi has a real series row so _bangumi_save_path() returns a
        # concrete save_path.
        _series = MagicMock()
        _series.root_path = "/downloads/Bangumi/Test"
        _series.season = 1
        _bangumi = _mock_bangumi_obj(id=1)
        _bangumi.path_override = None
        _bangumi.series = _series

        # Three DB-torrents under the bangumi; torrents_info returns empty
        # so the fallback branch (get_visible_by_bangumi) is the one that
        # must feed torrents_delete.
        db_torrents = []
        for h in ("aaaa1111", "bbbb2222", "cccc3333"):
            t = MagicMock()
            t.hash = h
            db_torrents.append(t)

        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls, \
             patch("module.services.bangumi_rules.TorrentRepository") as mock_t_cls, \
             patch("module.services.bangumi_rules.create_downloader") as mock_dl, \
             patch("module.services.bangumi_rules.settings"):
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_by_id.return_value = _bangumi
            mock_b.delete_many.return_value = 1

            mock_t = AsyncMock()
            mock_t_cls.return_value = mock_t
            mock_t.get_visible_by_bangumi.return_value = db_torrents
            mock_t.get_hashes_owned_elsewhere.return_value = set()

            dl = AsyncMock()
            mock_dl.return_value = dl
            dl.torrents_info = AsyncMock(return_value=[])
            dl.torrents_delete = AsyncMock(return_value=True)

            response = client.request(
                "DELETE", "/api/v1/bangumi/delete",
                json={"bangumi_id": [1], "shown": {}}, params={"file": True},
            )

        assert response.status_code == 200, response.json()
        dl.torrents_delete.assert_called_once()
        args, kwargs = dl.torrents_delete.call_args
        sent_hashes = args[0] if args else kwargs.get("hashes")
        assert set(sent_hashes) == {"aaaa1111", "bbbb2222", "cccc3333"}
        assert kwargs.get("delete_files") is True

    @pytest.mark.asyncio
    async def test_delete_with_files_spares_sibling_group_on_same_save_path(self, client):
        """Two subtitle groups of the same series share one save_path.
        Deleting the group with no torrents must not delete the other
        group's torrents, even though the downloader lists them there.
        """
        _series = MagicMock()
        _series.root_path = "/downloads/Bangumi/Test"
        _series.season = 1
        _bangumi = _mock_bangumi_obj(id=2)
        _bangumi.path_override = None
        _bangumi.series = _series

        sibling = MagicMock()
        sibling.hash = "sibling1111"
        sibling.save_path = "/downloads/Bangumi/Test/Season 1"

        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls, \
             patch("module.services.bangumi_rules.TorrentRepository") as mock_t_cls, \
             patch("module.services.bangumi_rules.create_downloader") as mock_dl, \
             patch("module.services.bangumi_rules.settings"):
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_by_id.return_value = _bangumi

            mock_t = AsyncMock()
            mock_t_cls.return_value = mock_t
            mock_t.get_visible_by_bangumi.return_value = []

            dl = AsyncMock()
            mock_dl.return_value = dl
            dl.torrents_info = AsyncMock(return_value=[sibling])
            dl.torrents_delete = AsyncMock(return_value=True)

            response = client.request("DELETE", "/api/v1/bangumi/delete/2", params={"file": True}, json={"shown": {}})

        assert response.status_code == 200, response.json()
        dl.torrents_delete.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_with_files_keeps_hash_shared_with_sibling(self, client):
        """A hash that another bangumi also owns shares one downloader task.
        Delete must skip it and delete only this bangumi's own hashes.
        """
        own, shared = MagicMock(hash="own1111"), MagicMock(hash="shared2222")

        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls, \
             patch("module.services.bangumi_rules.TorrentRepository") as mock_t_cls, \
             patch("module.services.bangumi_rules.create_downloader") as mock_dl, \
             patch("module.services.bangumi_rules.settings"):
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_by_id.return_value = _mock_bangumi_obj(id=2)

            mock_t = AsyncMock()
            mock_t_cls.return_value = mock_t
            mock_t.get_visible_by_bangumi.return_value = [own, shared]
            mock_t.get_hashes_owned_elsewhere.return_value = {"shared2222"}

            dl = AsyncMock()
            mock_dl.return_value = dl
            dl.torrents_delete = AsyncMock(return_value=True)

            response = client.request("DELETE", "/api/v1/bangumi/delete/2", params={"file": True}, json={"shown": {}})

        assert response.status_code == 200, response.json()
        dl.torrents_delete.assert_awaited_once_with(
            ["own1111"], mock_t.tracked_with_ownership.return_value, delete_files=True
        )
        mock_t.tracked_with_ownership.assert_awaited_once_with(["own1111"])
        # read once, inside the change queue
        assert [c.args for c in mock_t.get_hashes_owned_elsewhere.await_args_list] == [
            (["own1111", "shared2222"], {2}),
        ]


class TestDisableBangumi:

    @pytest.mark.asyncio
    async def test_disable_success(self, client):
        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls:
            with patch("module.services.bangumi_rules.TorrentRepository"):
                mock_b = AsyncMock()
                mock_b_cls.return_value = mock_b
                mock_b.get_by_id.return_value = _mock_bangumi_obj()
                response = client.delete("/api/v1/bangumi/disable/1", params={"file": False})
                assert response.status_code == 200
                assert "msg_en" in response.json()


class TestDisableManyBangumi:

    @pytest.mark.asyncio
    async def test_disable_many_success(self, client):
        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls:
            with patch("module.services.bangumi_rules.TorrentRepository"):
                mock_b = AsyncMock()
                mock_b_cls.return_value = mock_b
                mock_b.disable_many.return_value = 3
                response = client.request("DELETE", "/api/v1/bangumi/disable", json={"bangumi_id": [1, 2, 3]}, params={"file": False})
                assert response.status_code == 200
                assert "msg_en" in response.json()


class TestEnableBangumi:

    @pytest.mark.asyncio
    async def test_enable_success(self, client):
        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls:
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_by_id.return_value = _mock_bangumi_obj()
            mock_b.is_merged_loser.return_value = False
            mock_b.cards_of_identity.return_value = []
            response = client.patch("/api/v1/bangumi/enable/1")
            assert response.status_code == 200
            assert "msg_en" in response.json()

    @pytest.mark.asyncio
    async def test_enable_refuses_a_show_another_shown_card_holds(self, client):
        with patch("module.services.bangumi_rules.BangumiRepository") as mock_b_cls:
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_by_id.return_value = _mock_bangumi_obj()
            mock_b.is_merged_loser.return_value = False
            mock_b.cards_of_identity.return_value = [7]
            response = client.patch("/api/v1/bangumi/enable/1")
            assert response.status_code == 409
            assert "#7" in response.json()["msg_en"]
            mock_b.update_simple.assert_not_called()


class TestResetAllBangumi:

    @pytest.mark.asyncio
    async def test_reset_all_success(self, client):
        with patch("module.api.v1.bangumi.BangumiRepository") as mock_b_cls:
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            response = client.delete("/api/v1/bangumi/reset/all")
            assert response.status_code == 200
            data = response.json()
            assert data["msg_en"] == "Reset all rules successfully."
            assert data["msg_zh"] == "重置所有规则成功。"


class TestRefreshPoster:

    @pytest.mark.asyncio
    async def test_refresh_poster_all_success(self, client):
        with patch("module.services.poster.BangumiRepository") as mock_b_cls, \
             patch("module.services.poster.PosterService") as mock_p_cls:
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_all.return_value = []
            mock_p_cls.return_value = AsyncMock()
            response = client.post("/api/v1/bangumi/refresh/poster/all")
            assert response.status_code == 200
            assert "msg_en" in response.json()

    @pytest.mark.asyncio
    async def test_refresh_poster_all_refreshes_only_stale_posters(self, client):
        stale = _mock_bangumi_obj(id=1, poster_link="posters/missing.jpg")
        fresh = _mock_bangumi_obj(id=2, poster_link="posters/ok.jpg")

        with patch("module.services.poster.BangumiRepository") as mock_b_cls, \
             patch("module.services.poster.PosterService") as mock_p_cls, \
             patch(
                 "module.services.poster.poster_needs_refresh",
                 side_effect=lambda b: b.id == 1,
             ):
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_all.return_value = [stale, fresh]
            poster_service = AsyncMock()
            mock_p_cls.return_value = poster_service

            response = client.post("/api/v1/bangumi/refresh/poster/all")

            assert response.status_code == 200
            poster_service.refresh_poster.assert_awaited_once_with(1)


class TestRefreshPosterById:

    @pytest.mark.asyncio
    async def test_refresh_poster_by_id_success(self, client):
        with patch("module.services.poster.BangumiRepository") as mock_b_cls, \
             patch("module.services.poster.PosterService") as mock_p_cls, \
             patch("module.services.poster.poster_needs_refresh", return_value=False):
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_by_id.return_value = _mock_bangumi_obj(poster_link="")
            poster_service = AsyncMock()
            mock_p_cls.return_value = poster_service
            response = client.post("/api/v1/bangumi/refresh/poster/1")
            assert response.status_code == 200
            assert "msg_en" in response.json()
            poster_service.refresh_poster.assert_awaited_once_with(1)


class TestGetTorrentStatus:

    @pytest.mark.parametrize(
        "renamed_at,online_torrents,expected_status,expected_progress",
        [
            (None, [("abc123", "downloading", 50)], "downloading", 50),
            ("2025-01-01", [], "archived", 1.0),
            (None, [], "missing", 0),
        ],
        ids=["online_match", "not_online_with_renamed_at", "not_online_without_renamed_at"],
    )
    @pytest.mark.asyncio
    async def test_torrent_status_variants(
        self, client, renamed_at, online_torrents, expected_status, expected_progress
    ):
        from datetime import datetime
        with patch("module.services.torrent_status.TorrentRepository") as mock_t_cls:
            with patch("module.services.torrent_status.create_downloader") as mock_dl:
                mock_t = AsyncMock()
                mock_t_cls.return_value = mock_t
                db_torrent = MagicMock()
                db_torrent.id = 1
                db_torrent.name = "Test Episode 01"
                db_torrent.url = "https://example.com/t"
                db_torrent.downloaded = True
                db_torrent.hash = "abc123"
                db_torrent.renamed_at = (
                    datetime.fromisoformat(renamed_at) if renamed_at else None
                )
                mock_t.get_visible_by_bangumi.return_value = [db_torrent]
                online = []
                for h, state, progress in online_torrents:
                    o = MagicMock()
                    o.hash = h
                    o.state = state
                    o.progress = progress
                    online.append(o)
                dl = AsyncMock()
                mock_dl.return_value = dl
                dl.torrents_info = AsyncMock(return_value=online)
                with patch("module.services.torrent_status.settings"):
                    response = client.get("/api/v1/bangumi/torrent/1")
                assert response.status_code == 200
                data = response.json()
                assert isinstance(data, list)
                assert len(data) == 1
                assert data[0]["name"] == "Test Episode 01"
                assert data[0]["status"] == expected_status
                assert data[0]["progress"] == expected_progress


class TestDownloadTorrent:

    @pytest.mark.parametrize(
        "torrent_hash,delete_side_effect,expect_delete_called,expect_delete_args,expect_status",
        [
            ("abc", None, True, None, 200),
            ("existing_hash", None, True, (["existing_hash"],), 200),
            # Round 4 (G7): a delete the downloader did not confirm adds
            # nothing, so the old task is never doubled or left orphaned.
            ("old_hash", Exception("delete failed"), True, None, 502),
            (None, None, False, None, 200),
        ],
        ids=["success", "deletes_old_before_add", "adds_nothing_if_delete_fails", "no_hash_skips_delete"],
    )
    @pytest.mark.asyncio
    async def test_download_torrent_variants(
        self, client, torrent_hash, delete_side_effect, expect_delete_called, expect_delete_args,
        expect_status,
    ):
        with patch("module.services.bangumi_download.TorrentRepository") as mock_t_cls:
            with patch("module.services.bangumi_download.BangumiRepository") as mock_b_cls:
                with patch("module.services.bangumi_download.create_downloader") as mock_dl, \
                        patch("module.services.download_submit.TorrentRepository", return_value=AsyncMock()):
                    mock_t = AsyncMock()
                    mock_t_cls.return_value = mock_t
                    mock_t.is_excluded = MagicMock(return_value=False)
                    mock_t.get_hashes_owned_elsewhere.return_value = set()
                    torrent = MagicMock()
                    torrent.id = 1
                    torrent.name = "Test"
                    torrent.url = "https://example.com/t"
                    torrent.bangumi_id = 1
                    torrent.hash = torrent_hash
                    torrent.downloaded = False
                    mock_t.get_by_id.return_value = torrent
                    mock_b = AsyncMock()
                    mock_b_cls.return_value = mock_b
                    mock_b.get_by_id.return_value = _mock_bangumi_obj()
                    dl = AsyncMock()
                    mock_dl.return_value = dl
                    dl.add_torrents = AsyncMock(return_value=True)
                    dl.torrents_delete = AsyncMock(side_effect=delete_side_effect, return_value=True)
                    with patch("module.services.bangumi_download.settings"):
                        response = client.post("/api/v1/bangumi/torrent/download", params={"torrent_id": 1})
                    assert response.status_code == expect_status
                    assert "msg_en" in response.json()
                    if expect_delete_called:
                        if expect_delete_args:
                            dl.torrents_delete.assert_called_once_with(
                                expect_delete_args[0],
                                mock_t.tracked_with_ownership.return_value,
                                delete_files=True,
                            )
                        else:
                            dl.torrents_delete.assert_called_once()
                    else:
                        dl.torrents_delete.assert_not_called()
                    if expect_status == 200:
                        dl.add_torrents.assert_called_once()
                    else:
                        dl.add_torrents.assert_not_called()


class TestActivatePendingBangumi:

    @pytest.mark.asyncio
    async def test_activate_success(self, client):
        with patch("module.services.bangumi_download.BangumiRepository") as mock_b_cls:
            with patch("module.services.bangumi_download.create_downloader") as mock_dl:
                with patch("module.services.bangumi_download.RSSEngine") as mock_engine:
                    mock_b = AsyncMock()
                    mock_b_cls.return_value = mock_b
                    mock_b.activate_pending.return_value = (True, "Activated")
                    mock_b.get_by_id.return_value = _mock_bangumi_obj()
                    dl = AsyncMock()
                    mock_dl.return_value = dl
                    mock_engine.download_bangumi = AsyncMock(return_value=BackfillResult(ok=True, message="Downloaded 3 torrents"))
                    with patch("module.services.bangumi_download.settings"):
                        response = client.post("/api/v1/bangumi/1/activate", json={"filter": "1080p"})
                    assert response.status_code == 200
                    data = response.json()
                    assert "msg_en" in data
                    assert "activated" in data["msg_en"].lower()

    @pytest.mark.asyncio
    async def test_activate_applies_manual_torrent_selections(self, client):
        with patch("module.services.bangumi_download.BangumiRepository") as mock_b_cls:
            with patch("module.services.bangumi_download.TorrentRepository") as mock_t_cls:
                with patch("module.services.bangumi_download.create_downloader") as mock_dl:
                    with patch("module.services.bangumi_download.RSSEngine") as mock_engine:
                        mock_b = AsyncMock()
                        mock_b_cls.return_value = mock_b
                        mock_b.activate_pending.return_value = (True, "Activated")
                        mock_b.get_by_id.return_value = _mock_bangumi_obj(rss_id=12)

                        mock_t = AsyncMock()
                        mock_t_cls.return_value = mock_t

                        dl = AsyncMock()
                        mock_dl.return_value = dl
                        mock_engine.download_bangumi = AsyncMock(
                            return_value=BackfillResult(ok=True, message="Downloaded 1 torrents")
                        )

                        with patch("module.services.bangumi_download.settings"):
                            response = client.post(
                                "/api/v1/bangumi/1/activate",
                                json={
                                    "filter": "720p",
                                    "included_hashes": ["keep_hash"],
                                    "excluded_hashes": ["drop_hash"],
                                },
                            )

                        assert response.status_code == 200
                        mock_t.exclude_hashes.assert_awaited_once_with(
                            ["drop_hash"],
                            1,
                            rss_id=12,
                        )
                        mock_engine.download_bangumi.assert_awaited_once_with(
                            ANY,
                            dl,
                            1,
                            included_hashes=["keep_hash"],
                        )

    @pytest.mark.asyncio
    async def test_activate_not_pending(self, client):
        with patch("module.services.bangumi_download.BangumiRepository") as mock_b_cls:
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.activate_pending.return_value = (False, "Bangumi not in pending review status")
            response = client.post("/api/v1/bangumi/1/activate")
            # Round 4: a second activate (a double click, two tabs) is a
            # conflict the WebUI words, not a bad request.
            assert response.status_code == 409
            assert "msg_en" in response.json()


class TestRetriggerRename:

    @pytest.mark.parametrize(
        "rename_result,expected_substr",
        [
            ([{"torrent_id": 1, "file_count": 3}], "3"),
            ([], "0"),
        ],
        ids=["success", "no_files"],
    )
    @pytest.mark.asyncio
    async def test_retrigger_rename_variants(self, client, rename_result, expected_substr):
        with patch("module.services.bangumi_rules.create_downloader") as mock_dl:
            with patch("module.services.bangumi_rules.RenamerService") as mock_renamer_cls:
                dl = AsyncMock()
                mock_dl.return_value = dl
                mock_renamer = AsyncMock()
                mock_renamer_cls.return_value = mock_renamer
                mock_renamer.rename_bangumi = AsyncMock(return_value=rename_result)
                with patch("module.services.bangumi_rules.settings"):
                    response = client.post("/api/v1/bangumi/1/retrigger-rename")
                assert response.status_code == 200
                data = response.json()
                assert "msg_en" in data
                assert expected_substr in data["msg_en"]

    @pytest.mark.asyncio
    async def test_retrigger_rename_returns_409_when_lock_held(self, client):
        with patch("module.concurrency.rename_lock.try_acquire_rename_lock", new=AsyncMock(return_value=None)):
            response = client.post("/api/v1/bangumi/1/retrigger-rename")
            assert response.status_code == 409
            data = response.json()
            assert data["msg_en"] == "Rename is already in progress. Please try again shortly."


class TestBackfillSource:

    @pytest.mark.asyncio
    async def test_backfill_source_success(self, client):
        with patch("module.services.bangumi_download.BangumiRepository") as mock_b_cls:
            with patch("module.services.bangumi_download.create_downloader") as mock_dl:
                with patch("module.services.bangumi_download.RSSEngine.download_bangumi") as mock_backfill:
                    mock_b = AsyncMock()
                    mock_b_cls.return_value = mock_b
                    mock_b.get_by_id.return_value = _mock_bangumi_obj(
                        rss_link="https://mikanani.me/RSS/Bangumi?bangumiId=1&subgroupid=2"
                    )
                    mock_dl.return_value = AsyncMock()
                    mock_backfill.return_value = BackfillResult(ok=True, count=2, message="Downloaded 2 torrents")

                    response = client.post("/api/v1/bangumi/1/backfill-source")

                    assert response.status_code == 200
                    data = response.json()
                    assert "msg_en" in data
                    assert "2" in data["msg_en"]

    @pytest.mark.asyncio
    async def test_backfill_source_rejects_non_season_rss(self, client):
        with patch("module.services.bangumi_download.BangumiRepository") as mock_b_cls:
            mock_b = AsyncMock()
            mock_b_cls.return_value = mock_b
            mock_b.get_by_id.return_value = _mock_bangumi_obj(
                rss_link="https://mikanani.me/RSS/MyBangumi?token=legacy"
            )

            response = client.post("/api/v1/bangumi/1/backfill-source")

            assert response.status_code == 400
            data = response.json()
            assert "season-specific" in data["msg_en"].lower()
