"""TDD tests for PikPak downloader adapter.

Tests use mocked PikPakApi to verify pure async adapter behavior without
any threading or sync bridging.
"""

import json
import logging
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from pikpakapi.PikpakException import PikpakException

from module.conf import settings
from module.domain.value_objects import OwnedTorrents, TrackedTorrent
from module.services.downloader.interface import RenameOutcome, TorrentInfo
from module.services.downloader.pikpak import PikPakDownloader
from module.services.downloader.pikpak import session as pikpak_session
from module.services.downloader.pikpak import tasks as pikpak_tasks

DB_PATH = "/downloads/Bangumi"


def track(hashes, path=DB_PATH):
    """The database rows for ``hashes``, as a caller passes them in."""
    return [TrackedTorrent(hash=h, save_path=path) for h in hashes]


def owned(hashes, path=DB_PATH, owns_folder=False):
    """``track`` for a delete or move, whose folder check always answers ``owns_folder``."""

    async def check(_torrent):
        return owns_folder

    return OwnedTorrents(torrents=track(hashes, path), owns_folder=check)


def tracked_tasks(mock_instance, path=DB_PATH):
    """Track every mocked offline task at ``path``."""
    tasks = mock_instance.offline_list.return_value.get("tasks", [])
    urls = (t.get("file_url") or t.get("params", {}).get("url", "") for t in tasks)
    matches = (pikpak_tasks.MAGNET_HASH_PATTERN.search(url) for url in urls)
    return track(sorted({m.group(1).lower() for m in matches if m}), path)


def completed(torrent_hash, save_path=DB_PATH):
    return TorrentInfo(
        hash=torrent_hash, name="", state="completed", progress=1.0,
        save_path=save_path, size=0, files=[],
    )


def resolve_every_path(last_id="folder_123"):
    """``path_to_id`` of a drive where every requested folder exists: one
    record per part, stripped as pikpakapi strips it, the last one ``last_id``."""

    async def path_to_id(path, create=False):
        names = [p.strip() for p in path.split("/") if len(p) > 0]
        return [
            {"id": last_id if i == len(names) - 1 else f"id_{n}", "name": n}
            for i, n in enumerate(names)
        ]

    return path_to_id


@pytest.fixture(autouse=True)
def fresh_account_auth(monkeypatch):
    """Each test starts with no shared login state."""
    monkeypatch.setattr(pikpak_session, "_ACCOUNT", pikpak_session._AccountAuth())


@pytest.fixture
def base_above_save_paths(monkeypatch):
    """A base path the saved folders are strictly below: a whole save_path
    is trashed only there."""
    monkeypatch.setattr(settings.downloader, "path", "/downloads")


@pytest.fixture
def mock_pikpak_api():
    """Create a mock PikPakApi instance.

    Returns tuple of (MockClass, mock_instance) for configuring test behavior.
    """
    with patch("module.services.downloader.pikpak.session.PikPakApi") as MockApi:
        mock_instance = MagicMock()

        mock_instance.login = AsyncMock()
        mock_instance.refresh_access_token = AsyncMock()
        mock_instance.offline_download = AsyncMock(
            return_value={"task": {"id": "test_task_123"}}
        )
        mock_instance.offline_list = AsyncMock(return_value={"tasks": []})
        mock_instance.path_to_id = AsyncMock(side_effect=resolve_every_path())
        mock_instance.file_list = AsyncMock(return_value={"files": []})
        mock_instance.file_rename = AsyncMock()
        mock_instance.delete_tasks = AsyncMock()
        mock_instance.delete_to_trash = AsyncMock()
        mock_instance.file_batch_move = AsyncMock()

        mock_instance.access_token = "test_access_token"
        mock_instance.refresh_token = "test_refresh_token"
        mock_instance.user_id = "test_user_123"
        mock_instance.encode_token = MagicMock()
        mock_instance.PIKPAK_API_HOST = "api-drive.mypikpak.com"
        mock_instance.get_headers = MagicMock(return_value={"Authorization": "Bearer test"})
        mock_instance.httpx_client = AsyncMock()
        mock_instance.httpx_client.request = AsyncMock()

        MockApi.return_value = mock_instance
        yield MockApi, mock_instance


@pytest.fixture
def temp_config_dir():
    """Create a temporary directory for config files."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield tmpdir


@pytest.fixture
async def pikpak_downloader(mock_pikpak_api, temp_config_dir):
    """Create a PikPakDownloader instance with mocked dependencies."""
    MockApi, mock_instance = mock_pikpak_api

    with patch(
        "module.services.downloader.pikpak.session.TOKEN_FILE",
        os.path.join(temp_config_dir, "pikpak_token.json"),
    ):
        downloader = PikPakDownloader("test@example.com", "password123")
        yield downloader


@pytest.fixture
async def pikpak_downloader_with_token(mock_pikpak_api, temp_config_dir):
    """Create a PikPakDownloader with pre-existing valid token."""
    MockApi, mock_instance = mock_pikpak_api

    token_file = os.path.join(temp_config_dir, "pikpak_token.json")

    import time

    token_data = {
        "access_token": "existing_access_token",
        "refresh_token": "existing_refresh_token",
        "user_id": "existing_user_123",
        "expires_at": int(time.time()) + 7200,
    }
    os.makedirs(temp_config_dir, exist_ok=True)
    with open(token_file, "w") as f:
        json.dump(token_data, f)

    with patch("module.services.downloader.pikpak.session.TOKEN_FILE", token_file):
        downloader = PikPakDownloader("test@example.com", "password123")
        yield downloader


class TestPikPakDownloaderInit:
    """Tests for PikPakDownloader initialization."""

    @pytest.mark.asyncio
    async def test_init_without_token(self, pikpak_downloader, mock_pikpak_api):
        """Test initialization without existing token file."""
        _, mock_instance = mock_pikpak_api

        assert pikpak_downloader._session.username == "test@example.com"
        assert pikpak_downloader._client == mock_instance
        assert pikpak_downloader._session.token_expires_at == 0

    @pytest.mark.asyncio
    async def test_init_with_valid_token(
        self, pikpak_downloader_with_token, mock_pikpak_api
    ):
        """Test initialization loads existing valid token."""
        _, mock_instance = mock_pikpak_api

        assert mock_instance.access_token == "existing_access_token"
        assert mock_instance.refresh_token == "existing_refresh_token"
        assert mock_instance.user_id == "existing_user_123"
        assert mock_instance.encode_token.called

    @pytest.mark.asyncio
    async def test_init_with_expired_token(
        self, mock_pikpak_api, temp_config_dir
    ):
        """Test initialization loads expired token."""
        MockApi, mock_instance = mock_pikpak_api

        token_file = os.path.join(temp_config_dir, "pikpak_token.json")

        import time

        token_data = {
            "access_token": "expired_token",
            "refresh_token": "expired_refresh",
            "user_id": "user_123",
                "expires_at": int(time.time()) - 100,
        }
        os.makedirs(temp_config_dir, exist_ok=True)
        with open(token_file, "w") as f:
            json.dump(token_data, f)

        with patch("module.services.downloader.pikpak.session.TOKEN_FILE", token_file):
            downloader = PikPakDownloader("test@example.com", "password123")

            assert downloader._session.token_expires_at == 0
            assert mock_instance.encode_token.called


class TestPikPakDownloaderAuth:
    """Tests for PikPakDownloader authentication."""

    @pytest.mark.asyncio
    async def test_auth_success(self, pikpak_downloader, mock_pikpak_api):
        """Test successful authentication.

        With the new ensure_valid_token flow, auth() tries refresh first
        (since mock client has a truthy refresh_token). If refresh succeeds,
        login is never called.
        """
        _, mock_instance = mock_pikpak_api

        result = await pikpak_downloader.auth()

        assert result is True
        mock_instance.refresh_access_token.assert_called_once()

    @pytest.mark.asyncio
    async def test_auth_failure_propagates_exception(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test authentication failure raises exception.

        Both refresh and login must fail for auth() to propagate the error,
        since ensure_valid_token tries refresh first then falls through to login.
        """
        _, mock_instance = mock_pikpak_api
        mock_instance.refresh_access_token = AsyncMock(
            side_effect=Exception("Refresh failed")
        )
        mock_instance.login = AsyncMock(side_effect=Exception("Invalid credentials"))

        with pytest.raises(Exception, match="Invalid credentials"):
            await pikpak_downloader.auth()

    @pytest.mark.asyncio
    async def test_check_host_success(self, pikpak_downloader):
        """Test check_host returns True when API is reachable."""
        with patch("httpx.AsyncClient") as mock_client_class:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_client.get = AsyncMock(return_value=mock_response)
            mock_client_class.return_value.__aenter__ = AsyncMock(
                return_value=mock_client
            )
            mock_client_class.return_value.__aexit__ = AsyncMock()

            result = await pikpak_downloader.check_host()

            assert result is True

    @pytest.mark.asyncio
    async def test_check_host_failure(self, pikpak_downloader):
        """Test check_host returns False when API is unreachable."""
        import httpx

        with patch("module.services.downloader.pikpak.adapter.httpx.AsyncClient") as mock_client_class:
            # Create a mock that raises an exception when get() is called
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(
                side_effect=httpx.ConnectError("Connection refused")
            )
            # Make the mock work as an async context manager
            mock_client_class.return_value = AsyncMock()
            mock_client_class.return_value.__aenter__.return_value = mock_client
            mock_client_class.return_value.__aexit__.return_value = None

            result = await pikpak_downloader.check_host()

            assert result is False

    @pytest.mark.asyncio
    async def test_logout_is_noop(self, pikpak_downloader):
        """Test logout does nothing (preserves tokens)."""
        pikpak_downloader._session.token_expires_at = 12345

        await pikpak_downloader.logout()

        assert pikpak_downloader._session.token_expires_at == 12345


class TestPikPakDownloaderTorrents:
    """Tests for torrent operations."""

    @pytest.mark.asyncio
    async def test_add_torrents_single_url(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test adding a single magnet URL."""
        _, mock_instance = mock_pikpak_api

        result = await pikpak_downloader.add_torrents(
            urls=["magnet:?xt=urn:btih:abc123def456abc123def456abc123def456abc1&dn=test"],
            save_path="Test Series/Season 1",
        )

        assert result is True
        mock_instance.offline_download.assert_called_once()

    @pytest.mark.asyncio
    async def test_add_torrents_multiple_urls(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test adding multiple magnet URLs."""
        _, mock_instance = mock_pikpak_api

        urls = [
            "magnet:?xt=urn:btih:1111111111111111111111111111111111111111&dn=ep1",
            "magnet:?xt=urn:btih:2222222222222222222222222222222222222222&dn=ep2",
        ]

        result = await pikpak_downloader.add_torrents(
            urls=urls, save_path="Test Series/Season 1"
        )

        assert result is True
        assert mock_instance.offline_download.call_count == 2

    @pytest.mark.asyncio
    async def test_add_torrents_no_urls_returns_false(self, pikpak_downloader):
        """Test add_torrents returns False when no URLs provided."""
        result = await pikpak_downloader.add_torrents(urls=None)
        assert result is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tracked_earlier, expect_delete", [(True, True), (False, False)])
    async def test_add_torrents_clears_completed_task_whose_folder_is_empty(
        self, pikpak_downloader, mock_pikpak_api, tracked_earlier, expect_delete
    ):
        """A redownload removes the old completed task once its files are gone."""
        _, mock_instance = mock_pikpak_api
        h = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(return_value={"tasks": [{
            "id": "old_task", "phase": "PHASE_TYPE_COMPLETE",
            "file_url": f"magnet:?xt=urn:btih:{h}",
        }]})
        tracked = track([h], "/downloads/Bangumi/Show/Season 1") if tracked_earlier else ()

        with patch.object(pikpak_downloader._fs, "list_files_in_folder", AsyncMock(return_value=[])) as listing, \
             patch.object(pikpak_downloader._tasks, "delete", AsyncMock()) as delete_tasks:
            assert await pikpak_downloader.add_torrents(
                urls=[f"magnet:?xt=urn:btih:{h}"], save_path="Show/Season 1", tracked=tracked,
            ) is True

        if expect_delete:
            listing.assert_awaited_once_with("/downloads/Bangumi/Show/Season 1")
            delete_tasks.assert_awaited_once_with(task_ids=["old_task"], delete_files=False)
        else:
            delete_tasks.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_add_torrents_torrent_files_not_supported(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test that torrent files are rejected."""
        result = await pikpak_downloader.add_torrents(
            urls=None, torrent_files=[b"fake torrent content"]
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_torrents_info_completed(self, pikpak_downloader, mock_pikpak_api):
        """Test getting info about completed torrents."""
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "name": "Test Episode 01.mkv",
                        "phase": "PHASE_TYPE_COMPLETE",
                        "progress": 100,
                        "file_url": "magnet:?xt=urn:btih:abc123def456abc123def456abc123def456abc1",
                    }
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "folder_1", "name": "downloads"},
                {"id": "folder_2", "name": "Bangumi"},
            ]
        )
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [{"name": "Test Episode 01.mkv", "kind": "drive#file"}]
            }
        )

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="completed")

        assert len(result) == 1
        assert result[0].name == "Test Episode 01.mkv"
        assert result[0].state == "completed"
        assert result[0].progress == 1.0

    @pytest.mark.asyncio
    async def test_torrents_info_downloading(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test getting info about downloading torrents."""
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "name": "Downloading Episode.mkv",
                        "phase": "PHASE_TYPE_RUNNING",
                        "progress": 50,
                        "file_url": "magnet:?xt=urn:btih:abc123def456abc123def456abc123def456abc1",
                    }
                ]
            }
        )

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="downloading")

        assert len(result) == 1
        assert result[0].state == "downloading"
        assert result[0].progress == 0.5

    @pytest.mark.asyncio
    async def test_torrents_info_treats_task_file_deleted_with_files_as_completed(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Treat stale PikPak task as completed when files still exist in save_path."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "name": "Collection [01-12]",
                        "file_name": "Collection [01-12]",
                        "phase": "PHASE_TYPE_ERROR",
                        "message": "File deleted",
                        "progress": 100,
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                        "params": {"error_detail": "task_file_deleted"},
                    }
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(side_effect=resolve_every_path("season_id"))
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {"name": "Episode 01.mkv", "kind": "drive#file", "id": "e1"},
                    {"name": "Episode 02.mkv", "kind": "drive#file", "id": "e2"},
                ]
            }
        )

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="all")

        assert len(result) == 1
        assert result[0].state == "completed"
        assert len(result[0].files) == 2

    @pytest.mark.asyncio
    async def test_torrents_info_task_file_deleted_single_file_ignores_other_episode_root_files(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Single-episode deleted task should not reuse unrelated season files."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "name": "[LoliHouse] Nigetsuri - 04 [1080p].mkv",
                        "file_name": "[LoliHouse] Nigetsuri - 04 [1080p].mkv",
                        "phase": "PHASE_TYPE_ERROR",
                        "message": "File deleted",
                        "progress": 100,
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                        "params": {"error_detail": "task_file_deleted"},
                    }
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "dl_id", "name": "downloads"},
                {"id": "bg_id", "name": "Bangumi"},
            ]
        )
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {"name": "Nigetsuri S01E01.mkv", "kind": "drive#file", "id": "e1"},
                    {"name": "Nigetsuri S01E02.mkv", "kind": "drive#file", "id": "e2"},
                    {"name": "Nigetsuri S01E03.mkv", "kind": "drive#file", "id": "e3"},
                ]
            }
        )

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="all")

        assert len(result) == 1
        assert result[0].state == "error"
        assert result[0].files == []

    @pytest.mark.asyncio
    async def test_torrents_delete_single_hash(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test deleting a single torrent by hash."""
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "file_url": "magnet:?xt=urn:btih:abc123def456abc123def456abc123def456abc1",
                    }
                ]
            }
        )

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = "OK"
        mock_instance.httpx_client.request = AsyncMock(return_value=mock_response)

        result = await pikpak_downloader.torrents_delete(
            ["abc123def456abc123def456abc123def456abc1"],
            owned(["abc123def456abc123def456abc123def456abc1"]),
        )

        assert result is True
        mock_instance.offline_list.assert_called()

    @pytest.mark.asyncio
    async def test_torrents_delete_whose_task_delete_failed_is_not_reported_done(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """N12: PikPak may or may not have deleted the tasks. False keeps the
        caller's rows (``DownloaderRefused``), so the owner sees what is left
        and retries, instead of losing the record of files still there."""
        _, mock_instance = mock_pikpak_api
        target = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={"tasks": [{"id": "task_1", "file_url": f"magnet:?xt=urn:btih:{target}"}]}
        )
        mock_instance.httpx_client.request = AsyncMock(side_effect=Exception("connection reset"))

        result = await pikpak_downloader.torrents_delete([target], owned([target]))

        assert result is False

    @pytest.mark.asyncio
    async def test_torrents_delete_multiple_hashes(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test deleting multiple torrents."""
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(return_value={"tasks": []})

        hashes = [
            "1111111111111111111111111111111111111111",
            "2222222222222222222222222222222222222222",
        ]

        result = await pikpak_downloader.torrents_delete(hashes, owned(hashes))

        assert result is True
        mock_instance.offline_list.assert_called()

    @pytest.mark.asyncio
    async def test_torrents_delete_deletes_all_matching_task_ids(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test delete removes every PikPak task sharing the same torrent hash."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "name": "Episode 01",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    },
                    {
                        "id": "task_2",
                        "name": "Episode 01 duplicate",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    },
                ]
            }
        )

        mock_response = MagicMock(status_code=200, text="OK")
        mock_instance.httpx_client.request = AsyncMock(return_value=mock_response)

        result = await pikpak_downloader.torrents_delete(
            [target_hash], owned([target_hash]), delete_files=False
        )

        assert result is True
        mock_instance.httpx_client.request.assert_awaited_once()
        _, kwargs = mock_instance.httpx_client.request.await_args
        assert kwargs["params"]["task_ids"] == "task_1,task_2"
        assert kwargs["params"]["delete_files"] == "false"

    @pytest.mark.asyncio
    async def test_torrents_delete_keeps_a_task_whose_file_lives_in_another_folder(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Live /verify 2026-11-26: a delete removed every task of the hash in
        the account, also an older task whose file sat in another folder, and
        trashed that file. Only tasks whose file is in the tracked folder go."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "ours", "name": "Episode 07", "file_id": "our_file",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    },
                    {
                        "id": "theirs", "name": "Episode 07", "file_id": "their_file",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    },
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )
        parents = {"our_file": "season_folder", "their_file": "other_folder"}

        async def get_file(url, *args, **kwargs):
            file_id = url.rstrip("?").rsplit("/", 1)[-1]
            return {"id": file_id, "parent_id": parents[file_id], "trashed": False}

        mock_instance._request_get = AsyncMock(side_effect=get_file)
        mock_response = MagicMock(status_code=200, text="OK")
        mock_instance.httpx_client.request = AsyncMock(return_value=mock_response)

        result = await pikpak_downloader.torrents_delete(
            [target_hash], owned([target_hash]), delete_files=True
        )

        assert result is True
        _, kwargs = mock_instance.httpx_client.request.await_args
        assert kwargs["params"]["task_ids"] == "ours"
        trashed = [
            i for call in mock_instance.delete_to_trash.await_args_list
            for i in call.kwargs.get("ids", [])
        ]
        assert "their_file" not in trashed

    @pytest.mark.asyncio
    async def test_torrents_delete_keeps_their_task_when_our_folder_is_gone(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """path_to_id resolves a missing folder to its nearest parent; that
        parent is not our folder."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "theirs", "name": "Episode 07", "file_id": "their_file",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    },
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "show_dir", "name": "Show"},
            ]
        )
        mock_instance._request_get = AsyncMock(
            return_value={"id": "their_file", "parent_id": "show_dir", "trashed": False}
        )
        mock_instance.httpx_client.request = AsyncMock(
            return_value=MagicMock(status_code=200, text="OK")
        )

        await pikpak_downloader.torrents_delete(
            [target_hash], owned([target_hash], "/downloads/Show/Season 1"),
            delete_files=True,
        )

        mock_instance.httpx_client.request.assert_not_awaited()
        trashed = [
            i for call in mock_instance.delete_to_trash.await_args_list
            for i in call.kwargs.get("ids", [])
        ]
        assert "their_file" not in trashed

    @pytest.mark.asyncio
    async def test_torrents_delete_retries_when_reading_a_task_file_is_throttled(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """A throttled file read must not count as "file gone" and delete
        another client's task; the delete retries instead."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "theirs", "name": "Episode 07", "file_id": "their_file",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    },
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )
        mock_instance._request_get = AsyncMock(
            side_effect=[
                Exception("operation too frequent"),
                {"id": "their_file", "parent_id": "other_folder", "trashed": False},
            ]
        )
        mock_instance.httpx_client.request = AsyncMock(
            return_value=MagicMock(status_code=200, text="OK")
        )

        with patch(
            "module.services.downloader.pikpak.session.asyncio.sleep", AsyncMock()
        ):
            await pikpak_downloader.torrents_delete(
                [target_hash], owned([target_hash]), delete_files=True
            )

        assert mock_instance._request_get.await_count == 2
        mock_instance.httpx_client.request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_torrents_delete_keeps_a_task_whose_file_cannot_be_read(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "theirs", "name": "Episode 07", "file_id": "their_file",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    },
                ]
            }
        )
        mock_instance._request_get = AsyncMock(side_effect=Exception("captcha_invalid"))
        mock_instance.httpx_client.request = AsyncMock(
            return_value=MagicMock(status_code=200, text="OK")
        )

        await pikpak_downloader.torrents_delete(
            [target_hash], owned([target_hash]), delete_files=True
        )

        mock_instance.httpx_client.request.assert_not_awaited()

    @pytest.mark.usefixtures("base_above_save_paths")
    @pytest.mark.asyncio
    async def test_torrents_delete_trashes_a_sole_owners_folder_once(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )

        await pikpak_downloader.torrents_delete(
            [target_hash], owned([target_hash], owns_folder=True), delete_files=True
        )

        calls = [c.kwargs.get("ids") or c.args for c in mock_instance.delete_to_trash.await_args_list]
        assert len(calls) == len({str(c) for c in calls}) and len(calls) >= 1

    @pytest.mark.asyncio
    async def test_folder_id_reads_a_path_with_extra_slashes(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )

        assert await pikpak_downloader._fs.folder_id("/downloads//Bangumi/") == "season_folder"

    @pytest.mark.asyncio
    async def test_torrents_delete_recovers_a_revoked_session_while_locating_files(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "ours", "name": "Episode 07", "file_id": "our_file",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    },
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )
        mock_instance._request_get = AsyncMock(
            side_effect=[
                Exception("invalid refresh token"),
                {"id": "our_file", "parent_id": "season_folder", "trashed": False},
            ]
        )
        mock_instance.httpx_client.request = AsyncMock(
            return_value=MagicMock(status_code=200, text="OK")
        )
        recover = AsyncMock()

        with patch.object(pikpak_downloader._session, "recover_revoked_session", recover):
            await pikpak_downloader.torrents_delete(
                [target_hash], owned([target_hash]), delete_files=False
            )

        recover.assert_awaited_once()
        _, kwargs = mock_instance.httpx_client.request.await_args
        assert kwargs["params"]["task_ids"] == "ours"

    @pytest.mark.asyncio
    async def test_torrents_delete_keeps_the_folder_of_a_task_it_could_not_locate(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "unknown", "name": "Episode 07", "file_id": "a_file",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    },
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )
        mock_instance._request_get = AsyncMock(side_effect=Exception("captcha_invalid"))

        await pikpak_downloader.torrents_delete(
            [target_hash], owned([target_hash], owns_folder=True), delete_files=True
        )

        mock_instance.delete_to_trash.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_torrents_delete_retries_a_throttled_folder_lookup(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "ours", "name": "Episode 07", "file_id": "our_file",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    },
                ]
            }
        )
        chain = [
            {"id": "downloads_dir", "name": "downloads"},
            {"id": "season_folder", "name": "Bangumi"},
        ]
        mock_instance.path_to_id = AsyncMock(
            side_effect=[Exception("operation too frequent")] + [chain] * 10
        )
        mock_instance._request_get = AsyncMock(
            return_value={"id": "our_file", "parent_id": "season_folder", "trashed": False}
        )
        mock_instance.httpx_client.request = AsyncMock(
            return_value=MagicMock(status_code=200, text="OK")
        )

        with patch(
            "module.services.downloader.pikpak.session.asyncio.sleep", AsyncMock()
        ):
            await pikpak_downloader.torrents_delete(
                [target_hash], owned([target_hash]), delete_files=False
            )

        _, kwargs = mock_instance.httpx_client.request.await_args
        assert kwargs["params"]["task_ids"] == "ours"

    @pytest.mark.usefixtures("base_above_save_paths")
    @pytest.mark.asyncio
    async def test_torrents_delete_trashes_a_shared_folder_once_for_several_hashes(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        hashes = [
            "1111111111111111111111111111111111111111",
            "2222222222222222222222222222222222222222",
        ]
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )

        await pikpak_downloader.torrents_delete(
            hashes, owned(hashes, owns_folder=True), delete_files=True
        )

        assert mock_instance.delete_to_trash.await_count == 1

    @pytest.mark.usefixtures("base_above_save_paths")
    @pytest.mark.asyncio
    async def test_torrents_delete_trashes_a_folder_an_owner_holds_after_a_non_owner(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        not_owner = "1111111111111111111111111111111111111111"
        owner = "2222222222222222222222222222222222222222"
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )

        async def owns(torrent):
            return torrent.hash == owner

        await pikpak_downloader.torrents_delete(
            [not_owner, owner],
            OwnedTorrents(torrents=track([not_owner, owner]), owns_folder=owns),
            delete_files=True,
        )

        mock_instance.delete_to_trash.assert_awaited_once_with(ids=["season_folder"])

    @pytest.mark.asyncio
    async def test_torrents_delete_keeps_a_folder_spelled_with_a_trailing_slash(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        unknown = "1111111111111111111111111111111111111111"
        other = "2222222222222222222222222222222222222222"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "unknown", "name": "Episode 07", "file_id": "a_file",
                        "file_url": f"magnet:?xt=urn:btih:{unknown}",
                    },
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )
        mock_instance._request_get = AsyncMock(side_effect=Exception("captcha_invalid"))

        async def owns(_torrent):
            return True

        await pikpak_downloader.torrents_delete(
            [unknown, other],
            OwnedTorrents(
                torrents=[
                    TrackedTorrent(unknown, "/downloads/Bangumi/"),
                    TrackedTorrent(other, "/downloads/Bangumi"),
                ],
                owns_folder=owns,
            ),
            delete_files=True,
        )

        mock_instance.delete_to_trash.assert_not_awaited()

    @pytest.mark.usefixtures("base_above_save_paths")
    @pytest.mark.asyncio
    async def test_torrents_delete_tries_each_folder_cleanup_once_per_hash(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        hashes = [
            "1111111111111111111111111111111111111111",
            "2222222222222222222222222222222222222222",
        ]
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )
        asked: list[str] = []

        async def owns(torrent):
            asked.append(torrent.hash)
            return False

        await pikpak_downloader.torrents_delete(
            hashes, OwnedTorrents(torrents=track(hashes), owns_folder=owns),
            delete_files=True,
        )

        assert sorted(asked) == sorted(hashes)

    @pytest.mark.usefixtures("base_above_save_paths")
    @pytest.mark.asyncio
    async def test_torrents_delete_trashes_a_folder_spelled_with_a_trailing_slash(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )

        await pikpak_downloader.torrents_delete(
            [target_hash], owned([target_hash], "/downloads/Bangumi/", owns_folder=True),
            delete_files=True,
        )

        mock_instance.delete_to_trash.assert_awaited_once_with(ids=["season_folder"])

    @pytest.mark.asyncio
    async def test_torrents_delete_keeps_the_parent_of_a_folder_it_could_not_check(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        unknown = "1111111111111111111111111111111111111111"
        parent = "2222222222222222222222222222222222222222"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "unknown", "name": "Episode 07", "file_id": "a_file",
                        "file_url": f"magnet:?xt=urn:btih:{unknown}",
                    },
                ]
            }
        )

        async def path_to_id(path, create=False):
            names = [p for p in path.split("/") if p]
            return [{"id": "id_" + "_".join(names[: i + 1]), "name": n} for i, n in enumerate(names)]

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id)
        mock_instance._request_get = AsyncMock(side_effect=Exception("captcha_invalid"))

        async def owns(_torrent):
            return True

        await pikpak_downloader.torrents_delete(
            [unknown, parent],
            OwnedTorrents(
                torrents=[
                    TrackedTorrent(unknown, "/S/Season 1"),
                    TrackedTorrent(parent, "/S"),
                ],
                owns_folder=owns,
            ),
            delete_files=True,
        )

        mock_instance.delete_to_trash.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_torrents_delete_finds_its_task_in_a_folder_named_with_a_leading_space(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """pikpakapi strips each path part, so " Frieren" was created as
        "Frieren"; the task in it is ours."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "ours", "name": "Episode 01", "file_id": "our_file",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    },
                ]
            }
        )

        async def path_to_id(path, create=False):
            names = [p.strip() for p in path.split("/") if len(p) > 0]
            return [{"id": "id_" + "_".join(names[: i + 1]), "name": n} for i, n in enumerate(names)]

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id)
        mock_instance._request_get = AsyncMock(
            return_value={"id": "our_file", "parent_id": "id_downloads_Frieren_Season 1", "trashed": False}
        )
        mock_instance.httpx_client.request = AsyncMock(
            return_value=MagicMock(status_code=200, text="OK")
        )

        await pikpak_downloader.torrents_delete(
            [target_hash], owned([target_hash], "/downloads/ Frieren/Season 1"),
            delete_files=False,
        )

        _, kwargs = mock_instance.httpx_client.request.await_args
        assert kwargs["params"]["task_ids"] == "ours"

    @pytest.mark.usefixtures("base_above_save_paths")
    @pytest.mark.asyncio
    async def test_torrents_delete_trashes_its_own_folder_named_with_a_leading_space(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"

        async def path_to_id(path, create=False):
            names = [p.strip() for p in path.split("/") if len(p) > 0]
            return [{"id": "id_" + "_".join(names[: i + 1]), "name": n} for i, n in enumerate(names)]

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id)
        tree = {
            "id_downloads": [{"id": "id_downloads_Frieren", "name": "Frieren"}],
            "id_downloads_Frieren": [{"id": "id_downloads_Frieren_Season 1", "name": "Season 1"}],
        }

        async def file_list(parent_id=None, **_):
            return {"files": [
                {**entry, "kind": "drive#folder"} for entry in tree.get(parent_id, [])
            ]}

        mock_instance.file_list = AsyncMock(side_effect=file_list)

        await pikpak_downloader.torrents_delete(
            [target_hash],
            owned([target_hash], "/downloads/ Frieren/Season 1", owns_folder=True),
            delete_files=True,
        )

        mock_instance.delete_to_trash.assert_awaited_once_with(
            ids=["id_downloads_Frieren_Season 1"]
        )

    @pytest.mark.usefixtures("base_above_save_paths")
    @pytest.mark.asyncio
    @pytest.mark.parametrize("step", ["lookup", "trash"])
    async def test_torrents_delete_retries_a_throttled_folder_cleanup(
        self, pikpak_downloader, mock_pikpak_api, step
    ):
        """A throttled cleanup is retried, not reported as done with the folder left."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        throttled = PikpakException("Aborted - Your operation is too frequent")

        async def path_to_id(path, create=False):
            names = [p.strip() for p in path.split("/") if len(p) > 0]
            return [{"id": "id_" + "_".join(names[: i + 1]), "name": n} for i, n in enumerate(names)]

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id)
        if step == "lookup":
            calls = {"n": 0}

            async def lookup_once_throttled(path, create=False):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise throttled
                return await path_to_id(path, create)

            mock_instance.path_to_id.side_effect = lookup_once_throttled
        else:
            mock_instance.delete_to_trash = AsyncMock(side_effect=[throttled, None])

        with patch(
            "module.services.downloader.pikpak.session.asyncio.sleep", AsyncMock()
        ):
            assert await pikpak_downloader.torrents_delete(
                [target_hash],
                owned([target_hash], "/downloads/Frieren/Season 1", owns_folder=True),
                delete_files=True,
            ) is True

        trashed = call(ids=["id_downloads_Frieren_Season 1"])
        expected = [trashed] if step == "lookup" else [trashed, trashed]
        assert mock_instance.delete_to_trash.await_args_list == expected

    @pytest.mark.asyncio
    async def test_torrents_delete_keeps_going_when_a_folder_lookup_fails_for_good(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.path_to_id = AsyncMock(side_effect=PikpakException("bad request"))

        assert await pikpak_downloader.torrents_delete(
            [target_hash],
            owned([target_hash], "/downloads/Frieren/Season 1", owns_folder=True),
            delete_files=True,
        ) is True
        mock_instance.delete_to_trash.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_torrents_delete_retries_when_pikpak_is_busy(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(
            side_effect=[Exception("operation too frequent"), {"tasks": []}]
        )

        with patch(
            "module.services.downloader.pikpak.session.asyncio.sleep", AsyncMock()
        ):
            result = await pikpak_downloader.torrents_delete(
                ["abc123def456abc123def456abc123def456abc1"],
                owned(["abc123def456abc123def456abc123def456abc1"]),
            )

        assert result is True
        assert mock_instance.offline_list.await_count == 2

    @pytest.mark.asyncio
    async def test_torrents_delete_reads_folder_ids_fresh(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """A downloader reused across a folder's delete and re-create must not
        compare against the folder id pikpakapi cached before."""
        _, mock_instance = mock_pikpak_api
        mock_instance._path_id_cache = {"/downloads/Bangumi": "season_v1"}

        await pikpak_downloader.torrents_delete(
            ["abc123def456abc123def456abc123def456abc1"],
            owned(["abc123def456abc123def456abc123def456abc1"]),
        )

        assert mock_instance._path_id_cache == {}

    @pytest.mark.asyncio
    async def test_torrents_delete_fallback_cleans_lingering_direct_file(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test delete_files cleans direct file residue when task delete leaves files behind."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        task_name = "Episode 01.mkv"

        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "name": task_name,
                        "file_name": task_name,
                        "phase": "PHASE_TYPE_ERROR",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    }
                ]
            }
        )

        mock_response = MagicMock(status_code=200, text="OK")
        mock_instance.httpx_client.request = AsyncMock(return_value=mock_response)
        mock_instance.path_to_id = AsyncMock(side_effect=resolve_every_path("season_id"))
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {
                        "id": "file_1",
                        "name": task_name,
                        "kind": "drive#file",
                    }
                ]
            }
        )

        result = await pikpak_downloader.torrents_delete(
            [target_hash], owned([target_hash]), delete_files=True
        )

        assert result is True
        mock_instance.delete_to_trash.assert_awaited_once_with(ids=["file_1"])

    @pytest.mark.asyncio
    async def test_torrents_delete_fallback_uses_task_file_id_when_present(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test delete_files prefers raw PikPak file_id for lingering cleanup."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"

        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "name": "Collection [01-12]",
                        "file_name": "Collection [01-12]",
                        "file_id": "folder_123",
                        "phase": "PHASE_TYPE_ERROR",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    }
                ]
            }
        )

        mock_response = MagicMock(status_code=200, text="OK")
        mock_instance.httpx_client.request = AsyncMock(return_value=mock_response)
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "downloads_dir", "name": "downloads"},
                {"id": "season_folder", "name": "Bangumi"},
            ]
        )
        mock_instance._request_get = AsyncMock(
            return_value={"id": "folder_123", "parent_id": "season_folder", "trashed": False}
        )

        result = await pikpak_downloader.torrents_delete(
            [target_hash], owned([target_hash]), delete_files=True
        )

        assert result is True
        mock_instance.delete_to_trash.assert_awaited_once_with(ids=["folder_123"])

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("base_above_save_paths")
    async def test_torrents_delete_fallback_deletes_entire_save_path_for_sole_owner(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test delete_files can wipe the whole save_path when one hash owns it."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        season_path = "downloads/Bangumi/Season 1"

        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "name": "Collection [01-12]",
                        "phase": "PHASE_TYPE_ERROR",
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                    }
                ]
            }
        )

        mock_response = MagicMock(status_code=200, text="OK")
        mock_instance.httpx_client.request = AsyncMock(return_value=mock_response)
        mock_instance.path_to_id = AsyncMock(side_effect=resolve_every_path("season_id"))
        mock_instance.file_list = AsyncMock(return_value={"files": []})

        result = await pikpak_downloader.torrents_delete(
            [target_hash],
            owned([target_hash], season_path, owns_folder=True),
            delete_files=True,
        )

        assert result is True
        mock_instance.delete_to_trash.assert_awaited_once_with(ids=["season_id"])

    @pytest.mark.asyncio
    async def test_cleanup_entire_save_path_skips_path_shared_with_other_bangumi(
        self, pikpak_downloader
    ):
        """Another subtitle group's torrent in the same Season folder keeps it."""
        season_path = "downloads/Bangumi/Season 1"
        tracked = owned(["a" * 40], season_path, owns_folder=False)

        with patch.object(pikpak_downloader._fs, "find_file_id_by_path", AsyncMock(return_value="season_id")):
            assert await pikpak_downloader._cleanup_entire_save_path_if_safe(
                "a" * 40, tracked.torrents[0], tracked
            ) is False
        pikpak_downloader._client.delete_to_trash.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_held_hashes(self, pikpak_downloader, mock_pikpak_api):
        """Only the asked hashes that have an offline task come back."""
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "file_url": "magnet:?xt=urn:btih:abc123def456abc123def456abc123def456abc1",
                    },
                    {
                        "id": "task_2",
                        "file_url": "magnet:?xt=urn:btih:def456abc123def456abc123def456abc12345ef",
                    },
                ]
            }
        )

        result = await pikpak_downloader.held_hashes(
            ["ABC123DEF456ABC123DEF456ABC123DEF456ABC1", "f" * 40]
        )

        assert result == {"abc123def456abc123def456abc123def456abc1"}

    @pytest.mark.asyncio
    async def test_held_hashes_reads_past_the_task_cache(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """A task the user added after the cache filled still counts as held."""
        _, mock_instance = mock_pikpak_api
        added_elsewhere = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(return_value={"tasks": []})
        await pikpak_downloader._tasks.get_all()
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [{"id": "t", "file_url": f"magnet:?xt=urn:btih:{added_elsewhere}"}]
            }
        )

        assert await pikpak_downloader.held_hashes([added_elsewhere]) == {added_elsewhere}

    @pytest.mark.asyncio
    async def test_held_hashes_reads_every_page_of_tasks(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """A task on the second page of the task list still counts as held."""
        _, mock_instance = mock_pikpak_api
        on_page_two = "abc123def456abc123def456abc123def456abc1"
        pages = {
            None: {"tasks": [{"id": "a", "file_url": "magnet:?xt=urn:btih:" + "f" * 40}],
                   "next_page_token": "p2"},
            "p2": {"tasks": [{"id": "b", "file_url": f"magnet:?xt=urn:btih:{on_page_two}"}],
                   "next_page_token": ""},
        }
        mock_instance.offline_list = AsyncMock(
            side_effect=lambda next_page_token=None, **_kw: pages[next_page_token]
        )

        assert await pikpak_downloader.held_hashes([on_page_two]) == {on_page_two}
        assert mock_instance.offline_list.await_count == 2

    @pytest.mark.asyncio
    async def test_get_hash_status_map_treats_task_file_deleted_with_files_as_completed(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Hash status map should treat stale collection task as completed."""
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "name": "Collection [01-12]",
                        "file_name": "Collection [01-12]",
                        "phase": "PHASE_TYPE_ERROR",
                        "message": "File deleted",
                        "progress": 100,
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                        "params": {"error_detail": "task_file_deleted"},
                    }
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(side_effect=resolve_every_path("season_id"))
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {"name": "Episode 01.mkv", "kind": "drive#file", "id": "e1"},
                ]
            }
        )

        result = await pikpak_downloader.get_hash_status_map(tracked_tasks(mock_instance))

        assert result[target_hash] == "completed"

    @pytest.mark.asyncio
    async def test_get_hash_status_map_single_file_deleted_does_not_use_other_episode_root_files(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        target_hash = "abc123def456abc123def456abc123def456abc1"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_1",
                        "name": "[LoliHouse] Nigetsuri - 04 [1080p].mkv",
                        "file_name": "[LoliHouse] Nigetsuri - 04 [1080p].mkv",
                        "phase": "PHASE_TYPE_ERROR",
                        "message": "File deleted",
                        "progress": 100,
                        "file_url": f"magnet:?xt=urn:btih:{target_hash}",
                        "params": {"error_detail": "task_file_deleted"},
                    }
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "dl_id", "name": "downloads"},
                {"id": "bg_id", "name": "Bangumi"},
            ]
        )
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {"name": "Nigetsuri S01E01.mkv", "kind": "drive#file", "id": "e1"},
                    {"name": "Nigetsuri S01E02.mkv", "kind": "drive#file", "id": "e2"},
                    {"name": "Nigetsuri S01E03.mkv", "kind": "drive#file", "id": "e3"},
                ]
            }
        )

        result = await pikpak_downloader.get_hash_status_map(tracked_tasks(mock_instance))

        assert result[target_hash] == "error"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("view, attempts, expected", [
        ("torrents_info", 2, []),
        ("get_hash_status_map", 1, {}),
    ])
    async def test_task_views_keep_their_fetch_retry_scope(
        self, pikpak_downloader, view, attempts, expected
    ):
        """Only the torrent list retries transient fetch failures."""
        with patch.object(pikpak_downloader._tasks, "get_all", AsyncMock(
            side_effect=[RuntimeError("connection reset"), []]
        )) as fetch, patch("module.services.downloader.pikpak.session.asyncio.sleep", AsyncMock()):
            assert await getattr(pikpak_downloader, view)([]) == expected
        assert fetch.await_count == attempts

    @pytest.mark.asyncio
    async def test_task_views_preserve_untracked_states_and_filter_before_dedup(
        self, pikpak_downloader
    ):
        """Shared path lookup must retain each public view's selection rules."""
        from module.services.downloader.interface import TorrentFile

        tracked, untracked = "a" * 40, "b" * 40
        paths = track([tracked])
        tasks = [
            {"id": "error", "file_url": f"magnet:?xt=urn:btih:{tracked}", "phase": "PHASE_TYPE_ERROR"},
            {"id": "first", "name": "First", "params": {"url": f"magnet:?xt=urn:btih:{tracked.upper()}"}, "phase": "PHASE_TYPE_COMPLETE"},
            {"id": "second", "name": "Second", "file_url": f"magnet:?xt=urn:btih:{tracked}", "phase": "PHASE_TYPE_COMPLETE"},
            {"id": "untracked", "file_url": f"magnet:?xt=urn:btih:{untracked}", "phase": "PHASE_TYPE_PENDING"},
            {"id": "no-magnet", "phase": "PHASE_TYPE_RUNNING"},
        ]
        with patch.object(pikpak_downloader._tasks, "get_all", AsyncMock(return_value=tasks)), \
             patch("module.services.downloader.pikpak.adapter.resolve_task_files", AsyncMock(return_value=[
                 TorrentFile(name="Episode.mkv", size=1, path="Episode.mkv")
             ])):
            infos = await pikpak_downloader.torrents_info(paths)
            states = await pikpak_downloader.get_hash_status_map(paths)
            errors = await pikpak_downloader.torrents_info(paths, status_filter="error")

        assert [(info.hash, info.name, info.state) for info in infos] == [
            (tracked, "First", "completed"),
        ]
        assert states == {tracked: "completed", untracked: "stalledDL"}
        assert [(info.hash, info.state) for info in errors] == [(tracked, "error")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("paths", [
        [],
        [TrackedTorrent("A" * 40, "/caller"), TrackedTorrent("legacy-task", "/legacy")],
    ])
    async def test_caller_paths_are_the_only_paths(self, pikpak_downloader, paths):
        """Caller paths are authoritative, including an explicitly empty list."""
        tasks = [
            {"id": "tracked", "file_url": f"magnet:?xt=urn:btih:{'a' * 40}", "phase": "PHASE_TYPE_PENDING"},
            {"id": "legacy-task", "phase": "PHASE_TYPE_PENDING"},
        ]
        with patch.object(pikpak_downloader._tasks, "get_all", AsyncMock(return_value=tasks)), \
             patch("module.services.downloader.pikpak.adapter.resolve_task_files", AsyncMock(return_value=[])):
            infos = await pikpak_downloader.torrents_info(paths)

        assert {info.hash: info.save_path for info in infos} == {
            t.hash.lower(): t.save_path for t in paths
        }

    @pytest.mark.asyncio
    async def test_torrents_info_summarizes_untracked_tasks_without_warning_spam(
        self, pikpak_downloader, mock_pikpak_api, caplog
    ):
        _, mock_instance = mock_pikpak_api

        tracked_hash = "abc123def456abc123def456abc123def456abc1"
        untracked_hash = "def456abc123def456abc123def456abc123def4"

        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_tracked",
                        "name": "Tracked Show - 01",
                        "phase": "PHASE_TYPE_COMPLETE",
                        "progress": 100,
                        "file_url": f"magnet:?xt=urn:btih:{tracked_hash}",
                    },
                    {
                        "id": "task_untracked_1",
                        "name": "Untracked Show - 01",
                        "phase": "PHASE_TYPE_COMPLETE",
                        "progress": 100,
                        "file_url": f"magnet:?xt=urn:btih:{untracked_hash}",
                    },
                    {
                        "id": "task_untracked_2",
                        "name": "Untracked Show - 02",
                        "phase": "PHASE_TYPE_COMPLETE",
                        "progress": 100,
                        "file_url": f"magnet:?xt=urn:btih:{untracked_hash}",
                    },
                ]
            }
        )

        with caplog.at_level(logging.WARNING):
            result = await pikpak_downloader.torrents_info(
                track([tracked_hash], "/downloads/Bangumi/Tracked Show/Season 1"),
                status_filter="all",
            )

        assert len(result) == 1
        assert result[0].hash == tracked_hash
        assert "Skipping torrent Untracked Show - 01 - no cloud path in database" not in caplog.text
        assert "Skipping torrent Untracked Show - 02 - no cloud path in database" not in caplog.text


class TestCollectionTorrentDetection:
    MAGNET_HASH = "abc123def456abc123def456abc123def456abc1"
    MAGNET_URL = f"magnet:?xt=urn:btih:{MAGNET_HASH}"

    def _make_task(self, name: str, file_name: str = "", file_size: int = 0):
        return {
            "id": "task_1",
            "name": name,
            "phase": "PHASE_TYPE_COMPLETE",
            "progress": 100,
            "file_url": self.MAGNET_URL,
            "file_name": file_name,
            "file_size": file_size,
        }

    @pytest.mark.asyncio
    async def test_single_file_uses_task_file_name(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    self._make_task(
                        name="[Group] Episode 01.mkv",
                        file_name="[Group] Episode 01.mkv",
                        file_size=500_000_000,
                    )
                ]
            }
        )

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="completed")

        assert len(result) == 1
        assert len(result[0].files) == 1
        assert result[0].files[0].name == "[Group] Episode 01.mkv"
        assert result[0].files[0].size == 500_000_000
        mock_instance.file_list.assert_not_called()

    @pytest.mark.asyncio
    async def test_collection_folder_enumerates_files(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        folder_name = "[DMG&LoliHouse] Re Zero [WebRip 1080p HEVC-10bit AAC ASSx2]"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [self._make_task(name=folder_name, file_name=folder_name)]
            }
        )

        async def path_to_id_side_effect(path, create=False):
            if folder_name in path:
                return [
                    {"id": "dl_id", "name": "downloads"},
                    {"id": "bg_id", "name": "Bangumi"},
                    {"id": "col_id", "name": folder_name},
                ]
            return [
                {"id": "dl_id", "name": "downloads"},
                {"id": "bg_id", "name": "Bangumi"},
            ]

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id_side_effect)

        async def file_list_side_effect(parent_id=None, **_):
            if parent_id == "col_id":
                return {
                    "files": [
                        {"name": "episode01.mkv", "kind": "drive#file", "id": "e1"},
                        {"name": "episode02.mkv", "kind": "drive#file", "id": "e2"},
                        {"name": "subtitles.zip", "kind": "drive#file", "id": "s1"},
                    ]
                }
            if parent_id == "bg_id":
                return {
                    "files": [
                        {"name": folder_name, "kind": "drive#folder", "id": "col_id"},
                    ]
                }
            return {"files": []}

        mock_instance.file_list = AsyncMock(side_effect=file_list_side_effect)

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="completed")

        assert len(result) == 1
        files = result[0].files
        assert len(files) == 3
        assert files[0].name == f"{folder_name}/episode01.mkv"
        assert files[1].name == f"{folder_name}/episode02.mkv"
        assert files[2].name == f"{folder_name}/subtitles.zip"

    @pytest.mark.asyncio
    async def test_collection_folder_with_dotted_title_enumerates_files(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        folder_name = (
            "[Sakurato][202601] Arisugawa Ren tte Honto wa Onna Nanda yo ne. "
            "[01-08 Fin][1080P][简繁内封]"
        )
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [self._make_task(name=folder_name, file_name=folder_name)]
            }
        )

        async def path_to_id_side_effect(path, create=False):
            if folder_name in path:
                return [
                    {"id": "dl_id", "name": "downloads"},
                    {"id": "bg_id", "name": "Bangumi"},
                    {"id": "col_id", "name": folder_name},
                ]
            return [
                {"id": "dl_id", "name": "downloads"},
                {"id": "bg_id", "name": "Bangumi"},
            ]

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id_side_effect)

        async def file_list_side_effect(parent_id=None, **_):
            if parent_id == "col_id":
                return {
                    "files": [
                        {"name": "episode01.mkv", "kind": "drive#file", "id": "e1"},
                        {"name": "episode02.mkv", "kind": "drive#file", "id": "e2"},
                    ]
                }
            if parent_id == "bg_id":
                return {
                    "files": [
                        {"name": folder_name, "kind": "drive#folder", "id": "col_id"},
                    ]
                }
            return {"files": []}

        mock_instance.file_list = AsyncMock(side_effect=file_list_side_effect)

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="completed")

        assert len(result) == 1
        assert [f.name for f in result[0].files] == [
            f"{folder_name}/episode01.mkv",
            f"{folder_name}/episode02.mkv",
        ]

    @pytest.mark.asyncio
    async def test_collection_empty_folder_marks_missing(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        folder_name = "[Group] Collection [01-12]"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [self._make_task(name=folder_name, file_name=folder_name)]
            }
        )
        mock_instance.path_to_id = AsyncMock(return_value=None)

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="completed")

        assert len(result) == 1
        assert result[0].state == "missing"
        assert result[0].files == []

    @pytest.mark.asyncio
    async def test_no_file_name_falls_back_to_folder_listing(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [self._make_task(name="Some Task", file_name="")]
            }
        )
        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "dl_id", "name": "downloads"},
                {"id": "bg_id", "name": "Bangumi"},
            ]
        )
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {"name": "file.mkv", "kind": "drive#file", "id": "f1"},
                ]
            }
        )

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="completed")

        assert len(result) == 1
        assert len(result[0].files) == 1
        assert result[0].files[0].name == "file.mkv"


class TestPikPakDownloaderHashExtraction:
    """Tests for torrent hash extraction from magnet links."""

    @pytest.mark.asyncio
    async def test_extract_hash_from_magnet(self, pikpak_downloader):
        """Test extracting hash from standard magnet link."""
        url = "magnet:?xt=urn:btih:abc123def456abc123def456abc123def456abc1&dn=test"
        result = pikpak_tasks.extract_hash(url)
        assert result == "abc123def456abc123def456abc123def456abc1"

    @pytest.mark.asyncio
    async def test_extract_hash_case_insensitive(self, pikpak_downloader):
        """Test hash extraction is case insensitive."""
        url = "magnet:?xt=URN:BTIH:ABC123DEF456ABC123DEF456ABC123DEF456ABC1&dn=test"
        result = pikpak_tasks.extract_hash(url)
        assert result.lower() == "abc123def456abc123def456abc123def456abc1"

    @pytest.mark.asyncio
    async def test_extract_hash_no_match(self, pikpak_downloader):
        """Test hash extraction returns None for invalid URLs."""
        result = pikpak_tasks.extract_hash("https://example.com/not-a-magnet")
        assert result is None


class TestPikPakRenameFile:
    @pytest.mark.asyncio
    async def test_a_file_in_a_subfolder_never_renames_the_task_root(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """A collection task's file is its root folder; renaming it to an
        episode name would rename the whole collection."""
        _, mock_instance = mock_pikpak_api
        h = "c" * 40
        mock_instance.offline_list = AsyncMock(return_value={"tasks": [{
            "id": "task", "file_id": "batch_folder", "phase": "PHASE_TYPE_COMPLETE",
            "file_url": f"magnet:?xt=urn:btih:{h}",
        }]})

        with patch.object(pikpak_downloader._fs, "resolve_file_id", AsyncMock(return_value=None)):
            result = await pikpak_downloader.torrents_rename_file(
                completed(h), "Batch/SP/sp01.mkv", "Show S00E01.mkv"
            )

        assert result == RenameOutcome.ERROR
        mock_instance.file_rename.assert_not_awaited()
        mock_instance.file_batch_move.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_throttled_file_check_retries_the_re_rename(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        h = "d" * 40
        mock_instance.offline_list = AsyncMock(return_value={"tasks": [{
            "id": "task", "file_id": "episode_file", "phase": "PHASE_TYPE_COMPLETE",
            "file_url": f"magnet:?xt=urn:btih:{h}",
        }]})
        throttled = PikpakException("Aborted - Your operation is too frequent")

        with patch.object(pikpak_downloader._fs, "resolve_file_id", AsyncMock(return_value=None)), \
                patch.object(pikpak_downloader._fs, "is_file", AsyncMock(side_effect=[throttled, True])), \
                patch("module.services.downloader.pikpak.session.asyncio.sleep", AsyncMock()):
            result = await pikpak_downloader.torrents_rename_file(
                completed(h), "Raw 01.mkv", "Show S01E01.mkv"
            )

        assert result == RenameOutcome.OK
        mock_instance.file_rename.assert_awaited_once_with(
            id="episode_file", new_file_name="Show S01E01.mkv"
        )

    @pytest.mark.asyncio
    async def test_rename_conflict_leaves_source_name_and_location_unchanged(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """A destination collision is detected before any cloud mutation."""
        _, mock_instance = mock_pikpak_api
        old_path = "EP05 bundle/source.mp4"
        new_path = "令和的斑小姐 S01E05 - TV Ver.mp4"
        cloud_state = {"parent": "EP05 bundle", "name": "source.mp4"}

        async def path_to_id_side_effect(path, create=False):
            parts = [
                {"id": "downloads_id", "name": "downloads"},
                {"id": "bangumi_id", "name": "Bangumi"},
            ]
            if path == "/downloads/Bangumi":
                return parts
            if path == f"/downloads/Bangumi/{old_path}":
                return parts + [
                    {"id": "source_parent_id", "name": "EP05 bundle"},
                    {"id": "source_file_id", "name": "source.mp4"},
                ]
            if path == f"/downloads/Bangumi/{new_path}":
                return parts + [{"id": "target_file_id", "name": new_path}]
            if path == "/downloads/Bangumi/EP05 bundle":
                return parts + [
                    {"id": "source_parent_id", "name": "EP05 bundle"},
                ]
            return None

        async def move_side_effect(ids, to_parent_id):
            cloud_state["parent"] = "Bangumi"
            return {"ids": ids, "to_parent_id": to_parent_id}

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id_side_effect)
        mock_instance.file_list = AsyncMock(return_value={"files": []})
        mock_instance.file_batch_move = AsyncMock(side_effect=move_side_effect)
        mock_instance.file_rename = AsyncMock(
            side_effect=Exception("File name cannot be repeated")
        )

        result = await pikpak_downloader.torrents_rename_file(
            completed("abc123def456abc123def456abc123def456abc1"),
            old_path,
            new_path,
        )

        assert result is RenameOutcome.CONFLICT
        assert cloud_state == {"parent": "EP05 bundle", "name": "source.mp4"}

    @pytest.mark.asyncio
    async def test_rename_file_falls_back_to_parent_exact_name_lookup(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api

        old_name = "[Studio GreenTea] Kirei ni Shite Moraemasu ka [01].mp4"
        new_name = "能帮我弄干净吗？ S01E01.mp4"

        async def path_to_id_side_effect(path, create=False):
            if path == "/downloads/Bangumi":
                return [{"id": "downloads_id", "name": "downloads"}, {"id": "folder_id", "name": "Bangumi"}]
            if path in {
                f"/downloads/Bangumi/{old_name}",
                f"/downloads/Bangumi/{new_name}",
            }:
                return [{"id": "downloads_id", "name": "downloads"}, {"id": "folder_id", "name": "Bangumi"}]
            return None

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id_side_effect)
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {
                        "id": "file_id",
                        "name": old_name,
                        "kind": "drive#file",
                    }
                ]
            }
        )
        mock_instance.file_rename = AsyncMock(return_value={"id": "file_id"})

        result = await pikpak_downloader.torrents_rename_file(
            completed("abc123def456abc123def456abc123def456abc1"),
            old_name,
            new_name,
        )

        assert result is RenameOutcome.OK
        mock_instance.file_rename.assert_awaited_once_with(
            id="file_id",
            new_file_name=new_name,
        )

    @pytest.mark.asyncio
    async def test_rename_file_never_renames_a_folder_found_by_name(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """A name match that is a folder is not the file to rename."""
        _, mock_instance = mock_pikpak_api

        old_name = "[Group] Title - 01 [1080p]"
        new_name = "Title S01E01.mkv"

        async def path_to_id_side_effect(path, create=False):
            if path.startswith("/downloads/Bangumi"):
                return [{"id": "downloads_id", "name": "downloads"}, {"id": "folder_id", "name": "Bangumi"}]
            return None

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id_side_effect)
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {"id": "folder_named_like_file", "name": old_name, "kind": "drive#folder"}
                ]
            }
        )
        mock_instance.offline_list = AsyncMock(return_value={"tasks": []})
        mock_instance.file_rename = AsyncMock()

        result = await pikpak_downloader.torrents_rename_file(
            completed("abc123def456abc123def456abc123def456abc1"),
            old_name,
            new_name,
        )

        assert result is RenameOutcome.ERROR
        mock_instance.file_rename.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rename_file_skips_partial_resolution_warning_when_target_exists(
        self, pikpak_downloader, mock_pikpak_api, caplog
    ):
        _, mock_instance = mock_pikpak_api

        old_name = "[LoliHouse] Isekai Nonbiri Nouka 2 - 02 [WebRip 1080p HEVC-10bit AAC SRTx2].mkv"
        new_name = "异世界悠闲农家 第二季 S02E02.mkv"

        async def path_to_id_side_effect(path, create=False):
            if path == "/downloads/Bangumi":
                return [{"id": "downloads_id", "name": "downloads"}, {"id": "folder_id", "name": "Bangumi"}]
            if path in {
                f"/downloads/Bangumi/{old_name}",
                f"/downloads/Bangumi/{new_name}",
            }:
                return [{"id": "downloads_id", "name": "downloads"}, {"id": "folder_id", "name": "Bangumi"}]
            return None

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id_side_effect)
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {
                        "id": "target_file_id",
                        "name": new_name,
                        "kind": "drive#file",
                    }
                ]
            }
        )
        mock_instance.file_rename = AsyncMock()

        with caplog.at_level(logging.WARNING):
            result = await pikpak_downloader.torrents_rename_file(
                completed("abc123def456abc123def456abc123def456abc1"),
                old_name,
                new_name,
            )

        assert result is RenameOutcome.OK
        assert "Partial path resolution in _find_file_id_by_path" not in caplog.text
        assert "File not found for rename" not in caplog.text
        mock_instance.file_rename.assert_not_awaited()


class TestPikPakDownloaderTokenRefresh:
    """Tests for token refresh mechanism."""

    @pytest.mark.asyncio
    async def test_ensure_valid_token_valid(
        self, pikpak_downloader_with_token, mock_pikpak_api
    ):
        """Test ensure_valid_token does nothing when token is valid."""
        _, mock_instance = mock_pikpak_api

        await pikpak_downloader_with_token._session.ensure_valid_token()

        mock_instance.refresh_access_token.assert_not_called()
        mock_instance.login.assert_not_called()

    @pytest.mark.asyncio
    async def test_ensure_valid_token_expires_soon(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test ensure_valid_token refreshes when token expires soon."""
        _, mock_instance = mock_pikpak_api
        import time

        pikpak_downloader._session.token_expires_at = int(time.time()) + 120
        pikpak_downloader._client.refresh_token = "test_refresh"

        await pikpak_downloader._session.ensure_valid_token()

        mock_instance.refresh_access_token.assert_called_once()

    @pytest.mark.asyncio
    async def test_ensure_valid_token_no_refresh_token(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test ensure_valid_token re-authenticates when no refresh token."""
        _, mock_instance = mock_pikpak_api
        import time

        pikpak_downloader._session.token_expires_at = int(time.time()) - 100
        pikpak_downloader._client.refresh_token = None

        await pikpak_downloader._session.ensure_valid_token()

        mock_instance.login.assert_called_once()


class TestLoginCooldown:

    @pytest.mark.asyncio
    async def test_login_failure_sets_cooldown(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        mock_instance.refresh_token = None
        mock_instance.login = AsyncMock(side_effect=Exception("too frequent"))
        pikpak_downloader._client.refresh_token = None
        pikpak_downloader._session.token_expires_at = 0

        with pytest.raises(Exception, match="too frequent"):
            await pikpak_downloader._session.ensure_valid_token()

        assert pikpak_session._ACCOUNT.cooldown_until > 0

    @pytest.mark.asyncio
    async def test_cooldown_blocks_subsequent_login(
        self, pikpak_downloader, mock_pikpak_api
    ):
        import time

        _, mock_instance = mock_pikpak_api
        pikpak_downloader._session.token_expires_at = 0
        pikpak_downloader._client.refresh_token = None
        pikpak_session._ACCOUNT.cooldown_until = time.time() + 9999

        with pytest.raises(RuntimeError, match="cooldown"):
            await pikpak_downloader._session.ensure_valid_token()

        mock_instance.login.assert_not_called()

    @pytest.mark.asyncio
    async def test_successful_login_clears_cooldown(
        self, pikpak_downloader, mock_pikpak_api
    ):
        import time

        _, mock_instance = mock_pikpak_api
        pikpak_downloader._session.token_expires_at = 0
        pikpak_downloader._client.refresh_token = None
        pikpak_session._ACCOUNT.cooldown_until = time.time() - 1

        await pikpak_downloader._session.ensure_valid_token()

        mock_instance.login.assert_called_once()
        assert pikpak_session._ACCOUNT.cooldown_until == 0

    @pytest.mark.asyncio
    async def test_refresh_failure_falls_through_to_login(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        pikpak_downloader._session.token_expires_at = 0
        pikpak_downloader._client.refresh_token = "some_token"
        mock_instance.refresh_access_token = AsyncMock(
            side_effect=Exception("refresh failed")
        )

        await pikpak_downloader._session.ensure_valid_token()

        mock_instance.refresh_access_token.assert_called_once()
        mock_instance.login.assert_called_once()


class TestSharedAccountSession:
    """Every downloader in the process shares one PikPak session."""

    @staticmethod
    def _write_token(path, **fields):
        import time

        data = {
            "access_token": "old_access",
            "refresh_token": "old_refresh",
            "user_id": "u1",
            "expires_at": int(time.time()) + 7200,
        }
        data.update(fields)
        with open(path, "w") as f:
            json.dump(data, f)

    @pytest.mark.asyncio
    async def test_revoked_session_recovers_with_one_login_for_concurrent_tasks(
        self, temp_config_dir
    ):
        """Two tasks hit "invalid refresh token" together: one logs in, the
        other adopts the saved session, and both calls then succeed."""
        import asyncio

        token_file = os.path.join(temp_config_dir, "pikpak_token.json")
        self._write_token(token_file)
        logins = []

        def make_client(**_):
            client = MagicMock()
            client.encode_token = MagicMock()

            async def offline_list(**_):
                await asyncio.sleep(0)
                if client.access_token == "old_access":
                    raise PikpakException("invalid refresh token")
                return {"tasks": []}

            async def login():
                logins.append(client)
                client.access_token = "new_access"
                client.refresh_token = "new_refresh"

            client.offline_list = AsyncMock(side_effect=offline_list)
            client.login = AsyncMock(side_effect=login)
            return client

        with patch("module.services.downloader.pikpak.session.PikPakApi", side_effect=make_client), \
                patch("module.services.downloader.pikpak.session.TOKEN_FILE", token_file):
            a = PikPakDownloader("test@example.com", "password123")
            b = PikPakDownloader("test@example.com", "password123")
            results = await asyncio.gather(
                a.torrents_info([], status_filter="all"),
                b.torrents_info([], status_filter="all"),
            )

        assert len(logins) == 1
        assert results == [[], []]
        assert a._client.access_token == b._client.access_token == "new_access"


    @pytest.mark.asyncio
    async def test_repeated_revocation_does_not_log_in_again_within_interval(
        self, pikpak_downloader, mock_pikpak_api
    ):
        import time

        _, mock_instance = mock_pikpak_api
        pikpak_session._ACCOUNT.last_recovery_login_at = time.time()

        with pytest.raises(RuntimeError, match="not logging in again"):
            await pikpak_downloader._session.recover_revoked_session(
                Exception("invalid refresh token")
            )

        mock_instance.login.assert_not_awaited()


class TestStalePathDetection:
    """Tests for stale path detection in _list_files_in_folder."""

    @pytest.mark.asyncio
    async def test_stale_path_returns_empty_list(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Test that partial path resolution returns empty list."""
        _, mock_instance = mock_pikpak_api

        mock_instance.path_to_id = AsyncMock(
            return_value=[{"id": "bangumi_id", "name": "Bangumi"}]
        )

        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {"name": "Anime1", "kind": "drive#folder", "id": "a1"},
                    {"name": "Anime2", "kind": "drive#folder", "id": "a2"},
                    {"name": "video.mp4", "kind": "drive#file", "id": "v1"},
                ]
            }
        )

        files = await pikpak_downloader._fs.list_files_in_folder(
            "/Bangumi/Title/Season 4"
        )

        assert files == []
        # Only Bangumi is listed, to look for "Title" past the page pikpakapi read.
        mock_instance.file_list.assert_called_once_with(
            parent_id="bangumi_id", next_page_token=None
        )

    @pytest.mark.asyncio
    async def test_valid_path_returns_files(self, pikpak_downloader, mock_pikpak_api):
        """Test that full path resolution works normally."""
        _, mock_instance = mock_pikpak_api

        mock_instance.path_to_id = AsyncMock(
            return_value=[
                {"id": "bangumi_id", "name": "Bangumi"},
                {"id": "title_id", "name": "Title"},
                {"id": "season_id", "name": "Season 4"},
            ]
        )

        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {"name": "episode01.mkv", "kind": "drive#file", "id": "e1"},
                    {"name": "episode02.mkv", "kind": "drive#file", "id": "e2"},
                ]
            }
        )

        files = await pikpak_downloader._fs.list_files_in_folder(
            "/Bangumi/Title/Season 4"
        )

        assert len(files) == 2
        assert files[0].name == "episode01.mkv"
        assert files[1].name == "episode02.mkv"
        mock_instance.file_list.assert_called_once_with(parent_id="season_id", next_page_token=None)


class TestInvalidatePathCache:
    @pytest.mark.asyncio
    async def test_invalidate_path_cache_clears_cache(self, pikpak_downloader):
        pikpak_downloader._client._path_id_cache = {"/some/path": {"id": "old_id"}}
        pikpak_downloader._fs.invalidate_path_cache()
        assert pikpak_downloader._client._path_id_cache == {}

    @pytest.mark.asyncio
    async def test_torrents_info_calls_invalidate_path_cache(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(return_value={"tasks": []})

        with patch.object(pikpak_downloader._fs, "invalidate_path_cache"
        ) as mock_invalidate:
            await pikpak_downloader.torrents_info([])
            mock_invalidate.assert_called_once()


class TestCollectionRetriggerRootFiles:
    MAGNET_HASH = "abc123def456abc123def456abc123def456abc1"
    MAGNET_URL = f"magnet:?xt=urn:btih:{MAGNET_HASH}"
    FOLDER_NAME = "[DMG&LoliHouse] Re Zero [1080p]"

    def _make_task(self):
        return {
            "id": "task_1",
            "name": self.FOLDER_NAME,
            "phase": "PHASE_TYPE_COMPLETE",
            "progress": 100,
            "file_url": self.MAGNET_URL,
            "file_name": self.FOLDER_NAME,
            "file_size": 0,
        }

    @pytest.mark.asyncio
    async def test_retrigger_finds_files_moved_to_root(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """After first rename moves media from collection subfolder to save_path
        root, retrigger should still find those files via root scan."""
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(
            return_value={"tasks": [self._make_task()]}
        )

        call_count = 0

        async def path_to_id_side_effect(path, create=False):
            nonlocal call_count
            call_count += 1
            if self.FOLDER_NAME in path:
                return [
                    {"id": "dl_id", "name": "downloads"},
                    {"id": "bg_id", "name": "Bangumi"},
                    {"id": "col_id", "name": self.FOLDER_NAME},
                ]
            return [
                {"id": "dl_id", "name": "downloads"},
                {"id": "bg_id", "name": "Bangumi"},
            ]

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id_side_effect)

        file_list_call_count = 0

        async def file_list_side_effect(parent_id=None, **_):
            nonlocal file_list_call_count
            file_list_call_count += 1
            if parent_id == "col_id":
                return {"files": [
                    {"name": "subtitles.zip", "kind": "drive#file", "id": "s1"},
                ]}
            if parent_id == "bg_id":
                return {"files": [
                    {"name": "Re Zero S02E01.mkv", "kind": "drive#file", "id": "m1"},
                    {"name": "Re Zero S02E02.mkv", "kind": "drive#file", "id": "m2"},
                    {"name": self.FOLDER_NAME, "kind": "drive#folder", "id": "col_id"},
                ]}
            return {"files": []}

        mock_instance.file_list = AsyncMock(side_effect=file_list_side_effect)

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="completed")

        assert len(result) == 1
        files = result[0].files
        file_names = [f.name for f in files]
        assert f"{self.FOLDER_NAME}/subtitles.zip" in file_names
        assert "Re Zero S02E01.mkv" in file_names
        assert "Re Zero S02E02.mkv" in file_names
        assert len(files) == 3

    @pytest.mark.asyncio
    async def test_single_episode_collection_excludes_other_episode_root_files(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """A partially moved EP05 task must not absorb EP01-EP04 files."""
        _, mock_instance = mock_pikpak_api
        torrent_hash = "58e0ed2ee7005e95391e09c270942d7fbd5ce096"
        folder_name = (
            "[TV版&无修版] 令和的斑小姐 - EP05 "
            "[简／繁] (1080p H.264 AAC SRTx2)"
        )
        tv_name = "【7月】令和的斑小姐 05【TV Ver.】.mp4"
        alternate_name = (
            "【7月】令和的斑小姐 05"
            "【在令和时代这样没问题吗！？Ver.】.mp4"
        )
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_ep05",
                        "name": folder_name,
                        "phase": "PHASE_TYPE_COMPLETE",
                        "progress": 100,
                        "file_url": f"magnet:?xt=urn:btih:{torrent_hash}",
                        "file_name": folder_name,
                        "file_size": 0,
                    }
                ]
            }
        )

        async def path_to_id_side_effect(path, create=False):
            if folder_name in path:
                return [
                    {"id": "bangumi_id", "name": "Bangumi"},
                    {"id": "series_id", "name": "令和的斑小姐"},
                    {"id": "season_id", "name": "Season 1"},
                    {"id": "collection_id", "name": folder_name},
                ]
            return [
                {"id": "bangumi_id", "name": "Bangumi"},
                {"id": "series_id", "name": "令和的斑小姐"},
                {"id": "season_id", "name": "Season 1"},
            ]

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id_side_effect)

        async def file_list_side_effect(parent_id=None, **_):
            if parent_id == "collection_id":
                return {
                    "files": [
                        {"id": "tv05", "name": tv_name, "kind": "drive#file"},
                    ]
                }
            if parent_id == "season_id":
                return {
                    "files": [
                        {"id": "alt05", "name": alternate_name, "kind": "drive#file"},
                        {
                            "id": "ep03",
                            "name": "【7月】令和的斑小姐 03.mp4",
                            "kind": "drive#file",
                        },
                        {
                            "id": "ep02",
                            "name": (
                                "【7月】令和的斑小姐 02"
                                "【在令和时代这样没问题吗！？Ver.】.mp4"
                            ),
                            "kind": "drive#file",
                        },
                        {
                            "id": "generic",
                            "name": "令和的斑小姐.mp4",
                            "kind": "drive#file",
                        },
                        {
                            "id": "folder",
                            "name": folder_name,
                            "kind": "drive#folder",
                        },
                    ]
                }
            return {"files": []}

        mock_instance.file_list = AsyncMock(side_effect=file_list_side_effect)

        result = await pikpak_downloader.torrents_info(
            track([torrent_hash], "Bangumi/令和的斑小姐/Season 1"),
            status_filter="completed",
        )

        assert [file.name for file in result[0].files] == [
            f"{folder_name}/{tv_name}",
            alternate_name,
        ]

    @pytest.mark.asyncio
    async def test_root_files_excluded_by_collection_prefix_match(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Root files whose name matches a collection-prefixed name are still
        included because they have different relative paths — this is correct
        since they represent different physical locations."""
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(
            return_value={"tasks": [self._make_task()]}
        )

        async def path_to_id_side_effect(path, create=False):
            if self.FOLDER_NAME in path:
                return [
                    {"id": "dl_id", "name": "downloads"},
                    {"id": "bg_id", "name": "Bangumi"},
                    {"id": "col_id", "name": self.FOLDER_NAME},
                ]
            return [
                {"id": "dl_id", "name": "downloads"},
                {"id": "bg_id", "name": "Bangumi"},
            ]

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id_side_effect)

        async def file_list_side_effect(parent_id=None, **_):
            if parent_id == "col_id":
                return {"files": [
                    {"name": "episode01.mkv", "kind": "drive#file", "id": "e1"},
                ]}
            if parent_id == "bg_id":
                return {"files": [
                    {"name": "episode01.mkv", "kind": "drive#file", "id": "e1_root"},
                    {"name": self.FOLDER_NAME, "kind": "drive#folder", "id": "col_id"},
                ]}
            return {"files": []}

        mock_instance.file_list = AsyncMock(side_effect=file_list_side_effect)

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="completed")

        files = result[0].files
        names = [f.name for f in files]
        assert f"{self.FOLDER_NAME}/episode01.mkv" in names
        assert "episode01.mkv" in names
        assert len(files) == 2

    @pytest.mark.asyncio
    async def test_first_rename_no_root_files_still_works(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """On first rename (no files moved yet), root scan finds nothing extra
        and collection subfolder files are returned normally."""
        _, mock_instance = mock_pikpak_api
        mock_instance.offline_list = AsyncMock(
            return_value={"tasks": [self._make_task()]}
        )

        async def path_to_id_side_effect(path, create=False):
            if self.FOLDER_NAME in path:
                return [
                    {"id": "dl_id", "name": "downloads"},
                    {"id": "bg_id", "name": "Bangumi"},
                    {"id": "col_id", "name": self.FOLDER_NAME},
                ]
            return [
                {"id": "dl_id", "name": "downloads"},
                {"id": "bg_id", "name": "Bangumi"},
            ]

        mock_instance.path_to_id = AsyncMock(side_effect=path_to_id_side_effect)

        async def file_list_side_effect(parent_id=None, **_):
            if parent_id == "col_id":
                return {"files": [
                    {"name": "ep01.mkv", "kind": "drive#file", "id": "e1"},
                    {"name": "ep02.mkv", "kind": "drive#file", "id": "e2"},
                ]}
            if parent_id == "bg_id":
                return {"files": [
                    {
                        "name": self.FOLDER_NAME,
                        "kind": "drive#folder",
                        "id": "col_id",
                    },
                ]}
            return {"files": []}

        mock_instance.file_list = AsyncMock(side_effect=file_list_side_effect)

        result = await pikpak_downloader.torrents_info(tracked_tasks(mock_instance), status_filter="completed")

        files = result[0].files
        assert len(files) == 2
        assert files[0].name == f"{self.FOLDER_NAME}/ep01.mkv"
        assert files[1].name == f"{self.FOLDER_NAME}/ep02.mkv"

    @pytest.mark.asyncio
    async def test_task_that_saved_the_torrent_file_is_an_error_not_the_season(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """PikPak sometimes fetches a Mikan ``.torrent`` URL as a plain file:
        the task completes with ``file_name`` ``<hash>.torrent`` and no
        episode. It is a failed download, and it must not take the other
        episodes in the season folder as its files (prod torrent 1036)."""
        _, mock_instance = mock_pikpak_api
        torrent_hash = "24fe1aa35f507c2edc30492d44309e7d913f91f9"
        mock_instance.offline_list = AsyncMock(
            return_value={
                "tasks": [
                    {
                        "id": "task_torrent_file",
                        "name": f"{torrent_hash}.torrent",
                        "phase": "PHASE_TYPE_COMPLETE",
                        "progress": 100,
                        "file_url": (
                            "https://mikanani.me/Download/20260629/"
                            f"{torrent_hash}.torrent"
                        ),
                        "file_name": f"{torrent_hash}.torrent",
                        "file_size": 0,
                    }
                ]
            }
        )
        mock_instance.path_to_id = AsyncMock(side_effect=resolve_every_path("season_id"))
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {"id": "e2", "name": "Rakudai S01E02.mkv", "kind": "drive#file"},
                    {"id": "e3", "name": "Rakudai S01E03.mkv", "kind": "drive#file"},
                    {"id": "t", "name": f"{torrent_hash}.torrent", "kind": "drive#file"},
                ]
            }
        )
        tracked = track([torrent_hash], "Bangumi/Rakudai/Season 1")

        assert await pikpak_downloader.torrents_info(tracked, status_filter="completed") == []
        [info] = await pikpak_downloader.torrents_info(tracked)
        assert info.state == "error"
        assert info.files == []


class TestListDirectFilesInFolder:

    @pytest.mark.asyncio
    async def test_returns_only_files_not_folders(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        mock_instance.path_to_id = AsyncMock(
            return_value=[{"id": "root_id", "name": "Season 2"}]
        )
        mock_instance.file_list = AsyncMock(
            return_value={
                "files": [
                    {"name": "ep01.mkv", "kind": "drive#file", "id": "f1"},
                    {"name": "Subfolder", "kind": "drive#folder", "id": "d1"},
                    {"name": "ep02.mkv", "kind": "drive#file", "id": "f2"},
                ]
            }
        )

        files = await pikpak_downloader._fs.list_direct_files_in_folder("/Season 2")

        assert len(files) == 2
        assert files[0].name == "ep01.mkv"
        assert files[1].name == "ep02.mkv"

    @pytest.mark.asyncio
    async def test_returns_empty_for_missing_folder(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        mock_instance.path_to_id = AsyncMock(return_value=None)

        files = await pikpak_downloader._fs.list_direct_files_in_folder("/nonexistent")

        assert files == []

    @pytest.mark.asyncio
    async def test_handles_api_error_gracefully(
        self, pikpak_downloader, mock_pikpak_api
    ):
        _, mock_instance = mock_pikpak_api
        mock_instance.path_to_id = AsyncMock(side_effect=Exception("API error"))

        files = await pikpak_downloader._fs.list_direct_files_in_folder("/broken")

        assert files == []


class TestMoveTorrentSharedFolder:
    """A renamed file is not found by name; its folder holds other torrents."""

    @pytest.mark.asyncio
    async def test_a_renamed_torrent_already_in_the_folder_is_moved_without_a_listing(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Its file is not found by name; listing a shared folder would refuse
        the move, so every rename tick would retry it."""
        _, mock_instance = mock_pikpak_api
        h = "f" * 40
        torrent = MagicMock(hash=h)
        torrent.name = "Raw 01.mkv"

        with patch.object(pikpak_downloader._session, "ensure_valid_token", AsyncMock()), \
             patch.object(pikpak_downloader._fs, "get_or_create_folder", AsyncMock(return_value="season")), \
             patch.object(pikpak_downloader, "torrents_info", AsyncMock(return_value=[torrent])), \
             patch.object(pikpak_downloader._fs, "find_file_or_folder_id_by_name", AsyncMock(return_value=(None, ""))), \
             patch.object(pikpak_downloader._fs, "list_all_file_ids_in_folder", AsyncMock(return_value=["x"])) as listing, \
             patch.object(pikpak_downloader._fs, "remove_empty_folders", AsyncMock()):
            moved = await pikpak_downloader.move_torrent(
                [h], owned([h], "/dl/ Shared/Season 1", owns_folder=False), "/dl/Shared/Season 1"
            )

        assert moved == [h]
        listing.assert_not_awaited()
        mock_instance.file_batch_move.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_move_into_the_folder_it_is_in_keeps_that_folder(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """" Show" and "Show" name one PikPak folder: never clean it up as an
        emptied source."""
        _, mock_instance = mock_pikpak_api
        h = "e" * 40
        torrent = MagicMock(hash=h)
        torrent.name = "Raw 01.mkv"

        with patch.object(pikpak_downloader._session, "ensure_valid_token", AsyncMock()), \
             patch.object(pikpak_downloader._fs, "get_or_create_folder", AsyncMock(return_value="season")), \
             patch.object(pikpak_downloader, "torrents_info", AsyncMock(return_value=[torrent])), \
             patch.object(pikpak_downloader._fs, "find_file_or_folder_id_by_name", AsyncMock(return_value=("f1", "drive#file"))), \
             patch.object(pikpak_downloader._fs, "remove_empty_folders", AsyncMock()) as cleanup:
            moved = await pikpak_downloader.move_torrent(
                [h], owned([h], "/dl/ Show/Season 1", owns_folder=True), "/dl/Show/Season 1"
            )

        assert moved == [h]
        cleanup.assert_not_awaited()
        mock_instance.file_batch_move.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_folder_that_cannot_be_listed_fails_the_move(
        self, pikpak_downloader, mock_pikpak_api
    ):
        """Moving none of a torrent's files is not a move to record."""
        _, mock_instance = mock_pikpak_api
        found, renamed = "a" * 40, "b" * 40
        torrents = [MagicMock(hash=found), MagicMock(hash=renamed)]
        torrents[0].name = "Raw 01.mkv"
        torrents[1].name = "Raw 02.mkv"

        async def by_name(_folder, name):
            return ("f1", "drive#file") if name == "Raw 01.mkv" else (None, "")

        with patch.object(pikpak_downloader._session, "ensure_valid_token", AsyncMock()), \
             patch.object(pikpak_downloader._fs, "get_or_create_folder", AsyncMock(return_value="dest")), \
             patch.object(pikpak_downloader, "torrents_info", AsyncMock(return_value=torrents)), \
             patch.object(pikpak_downloader._fs, "find_file_or_folder_id_by_name", AsyncMock(side_effect=by_name)), \
             patch.object(pikpak_downloader._fs, "list_all_file_ids_in_folder", AsyncMock(return_value=None)), \
             patch.object(pikpak_downloader._fs, "remove_empty_folders", AsyncMock()):
            moved = await pikpak_downloader.move_torrent(
                [found, renamed],
                owned([found, renamed], "/old/Season 1", owns_folder=True),
                "/new/Season 1",
            )

        assert moved is None
        mock_instance.file_batch_move.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shared, expect_move", [(True, False), (False, True)])
    async def test_whole_folder_fallback_only_when_folder_not_shared(
        self, pikpak_downloader, mock_pikpak_api, shared, expect_move
    ):
        _, mock_instance = mock_pikpak_api
        h = "a" * 40
        torrent = MagicMock(hash=h)
        torrent.name = "Raw Name [01]"

        with patch.object(pikpak_downloader._session, "ensure_valid_token", AsyncMock()), \
             patch.object(pikpak_downloader._fs, "get_or_create_folder", AsyncMock(return_value="dest")), \
             patch.object(pikpak_downloader, "torrents_info", AsyncMock(return_value=[torrent])), \
             patch.object(pikpak_downloader._fs, "find_file_or_folder_id_by_name", AsyncMock(return_value=(None, None))), \
             patch.object(pikpak_downloader._fs, "list_all_file_ids_in_folder", AsyncMock(return_value=["f1", "f2"])), \
             patch.object(pikpak_downloader._fs, "remove_empty_folders", AsyncMock()):
            moved = await pikpak_downloader.move_torrent(
                [h], owned([h], "/shared/Season 1", owns_folder=not shared), "/new/Season 2"
            )

        assert moved == ([h] if expect_move else [])
        if expect_move:
            mock_instance.file_batch_move.assert_awaited_once()
        else:
            mock_instance.file_batch_move.assert_not_awaited()
