from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from module.api.v1.check import router as check_router
from module.api.v1.log import router as log_router
from module.conf import LOG_PATH


@pytest.fixture
def app():
    app = FastAPI()
    
    async def mock_get_current_user():
        return "testuser"
    
    app.dependency_overrides[__import__("module.api.middleware.auth", fromlist=["get_current_user"]).get_current_user] = mock_get_current_user
    
    app.include_router(log_router)
    app.include_router(check_router)
    return app


@pytest.fixture
def client(app):
    return TestClient(app)


class TestLogEndpoints:
    def test_get_log_returns_string(self, client, tmp_path):
        log_file = tmp_path / "log.txt"
        log_file.write_text("line1\nline2\nline3\n")
        
        with patch("module.api.v1.log.LOG_PATH", log_file):
            response = client.get("/log")
            assert response.status_code == 200
            assert "text/plain" in response.headers.get("content-type", "")
            assert "line1" in response.text
            assert "line2" in response.text
            assert "line3" in response.text

    def test_get_log_last_100_lines(self, client, tmp_path):
        log_file = tmp_path / "log.txt"
        lines = [f"line{i}\n" for i in range(150)]
        log_file.write_text("".join(lines))
        
        with patch("module.api.v1.log.LOG_PATH", log_file):
            response = client.get("/log")
            assert response.status_code == 200
            assert "line50" in response.text
            assert "line149" in response.text
            assert "line0" not in response.text

    def test_get_log_right_after_a_rotation_shows_the_lines_before_it(self, client, tmp_path):
        log_file = tmp_path / "log.txt"
        log_file.write_text("new0\nnew1\n")
        (tmp_path / "log.txt.1").write_text("".join(f"old{i}\n" for i in range(150)))

        with patch("module.api.v1.log.LOG_PATH", log_file):
            lines = client.get("/log").text.splitlines()

        assert len(lines) == 100
        assert lines[0] == "old52"
        assert lines[-3:] == ["old149", "new0", "new1"]

    def test_get_log_survives_a_line_cut_by_a_crash(self, client, tmp_path):
        log_file = tmp_path / "log.txt"
        log_file.write_bytes("番组".encode()[:-1] + b"\nafter\n")

        with patch("module.api.v1.log.LOG_PATH", log_file):
            response = client.get("/log")

        assert response.status_code == 200
        assert response.text.endswith("after\n")

    def test_get_log_file_not_found(self, client, tmp_path):
        nonexistent = tmp_path / "nonexistent.txt"
        
        with patch("module.api.v1.log.LOG_PATH", nonexistent):
            response = client.get("/log")
            assert response.status_code == 404
            assert "Log file not found" in response.text

    def test_clear_log_success(self, client, tmp_path):
        log_file = tmp_path / "log.txt"
        log_file.write_text("some log content")
        
        with patch("module.api.v1.log.LOG_PATH", log_file):
            response = client.delete("/log/clear")
            assert response.status_code == 200
            assert response.json() == {
                "msg_en": "Log cleared successfully.",
                "msg_zh": "日志清除成功。"
            }
            assert log_file.read_text() == ""

    def test_clear_log_deletes_the_rotated_logs_only(self, client, tmp_path):
        log_file = tmp_path / "log.txt"
        log_file.write_text("now")
        for name in ("log.txt.1", "log.txt.19", "log.txt.saved", "bangumi.db"):
            (tmp_path / name).write_text("x")

        with patch("module.api.v1.log.LOG_PATH", log_file):
            assert client.delete("/log/clear").status_code == 200

        assert sorted(p.name for p in tmp_path.iterdir()) == ["bangumi.db", "log.txt", "log.txt.saved"]

    def test_clear_log_file_not_found(self, client, tmp_path):
        nonexistent = tmp_path / "nonexistent.txt"
        
        with patch("module.api.v1.log.LOG_PATH", nonexistent):
            response = client.delete("/log/clear")
            assert response.status_code == 404
            assert response.json() == {
                "msg_en": "Log file not found.",
                "msg_zh": "日志文件未找到。"
            }


class TestCheckEndpoints:
    def test_check_downloader_success(self, client):
        mock_downloader = AsyncMock()
        mock_downloader.check_host = AsyncMock(return_value=True)
        mock_downloader.auth = AsyncMock(return_value=True)
        
        with patch("module.api.v1.check.create_downloader") as mock_factory:
            mock_factory.return_value = mock_downloader
            response = client.get("/check/downloader")
            assert response.status_code == 200
            assert response.json() is True

    def test_check_downloader_host_unreachable(self, client):
        mock_downloader = AsyncMock()
        mock_downloader.check_host = AsyncMock(return_value=False)
        
        with patch("module.api.v1.check.create_downloader") as mock_factory:
            mock_factory.return_value = mock_downloader
            response = client.get("/check/downloader")
            assert response.status_code == 200
            assert response.json() is False

    def test_check_downloader_auth_failed(self, client):
        mock_downloader = AsyncMock()
        mock_downloader.check_host = AsyncMock(return_value=True)
        mock_downloader.auth = AsyncMock(return_value=False)
        
        with patch("module.api.v1.check.create_downloader") as mock_factory:
            mock_factory.return_value = mock_downloader
            response = client.get("/check/downloader")
            assert response.status_code == 200
            assert response.json() is False

    def test_check_downloader_exception(self, client):
        with patch("module.api.v1.check.create_downloader") as mock_factory:
            mock_factory.side_effect = Exception("Connection error")
            response = client.get("/check/downloader")
            assert response.status_code == 200
            assert response.json() is False
