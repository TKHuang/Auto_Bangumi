"""bcrypt runs off the event loop, and importing it spends no bcrypt round."""

import asyncio
import importlib
import time
from unittest.mock import AsyncMock, patch

import bcrypt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import module.security.password as password_module
from module.domain.models import User
from module.models.user import UserUpdate
from module.repositories.user import UserRepository


def _loop_recorder(calls: list, result=None):
    """A stand-in that records whether it ran while an event loop runs.

    ``asyncio.to_thread`` runs it in a worker thread, where no loop runs; a
    direct call from an ``async def`` runs it on the loop's thread."""

    def run(*args):
        try:
            asyncio.get_running_loop()
            calls.append("on_loop")
        except RuntimeError:
            calls.append("off_loop")
        return result

    return run


class TestDummyHash:
    def test_import_spends_no_bcrypt_round(self, monkeypatch):
        calls = []
        monkeypatch.setattr(bcrypt, "hashpw", lambda *a: calls.append(a))
        monkeypatch.setattr(bcrypt, "gensalt", lambda *a, **k: calls.append(a))
        try:
            importlib.reload(password_module)
        finally:
            monkeypatch.undo()
            importlib.reload(password_module)
        assert calls == []

    def test_dummy_hash_is_a_cost_12_bcrypt_hash(self):
        dummy = password_module._DUMMY_HASH
        assert dummy.startswith(b"$2b$12$") and len(dummy) == 60
        assert bcrypt.checkpw(b"unused", dummy) is False
        assert bcrypt.checkpw(b"adminadmin", dummy) is False

    def test_dummy_verify_costs_about_a_real_verify(self):
        real = password_module.hash_password("adminadmin")
        start = time.perf_counter()
        password_module.verify_password("wrong-password", real)
        verify = time.perf_counter() - start
        start = time.perf_counter()
        password_module.dummy_verify_password()
        dummy = time.perf_counter() - start
        assert dummy > verify / 3


@pytest.fixture
def client():
    from module.api.v1.auth import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    return TestClient(app)


class TestAuthRoutesOffLoop:
    def test_unknown_user_dummy_verify_runs_off_loop(self, client):
        repo = AsyncMock()
        repo.get_by_username.return_value = None
        calls: list = []
        with (
            patch("module.api.v1.auth.UserRepository", return_value=repo),
            patch("module.api.v1.auth.dummy_verify_password", _loop_recorder(calls)),
        ):
            response = client.post(
                "/api/v1/auth/login", data={"username": "nobody", "password": "x" * 8}
            )
        assert response.status_code == 401
        assert calls == ["off_loop"]

    @pytest.mark.parametrize("ok, status", [(True, 200), (False, 401)])
    def test_verify_runs_off_loop(self, client, ok, status):
        repo = AsyncMock()
        repo.get_by_username.return_value = User(id=1, username="admin", password="h")
        calls: list = []
        with (
            patch("module.api.v1.auth.UserRepository", return_value=repo),
            patch("module.api.v1.auth.verify_password", _loop_recorder(calls, ok)),
        ):
            response = client.post(
                "/api/v1/auth/login", data={"username": "admin", "password": "x" * 8}
            )
        assert response.status_code == status
        assert calls == ["off_loop"]

    def test_update_password_hashes_off_loop(self, client):
        from module.api.middleware.auth import get_current_user

        client.app.dependency_overrides[get_current_user] = lambda: "admin"
        repo = AsyncMock()
        repo.get_by_username.return_value = User(id=1, username="admin", password="h")
        calls: list = []
        with (
            patch("module.api.v1.auth.UserRepository", return_value=repo),
            patch("module.api.v1.auth.hash_password", _loop_recorder(calls, "hashed")),
            patch("module.api.v1.auth.get_db_session"),
        ):
            response = client.post("/api/v1/auth/update", json={"password": "new-password"})
        assert response.status_code == 200, response.text
        assert calls == ["off_loop"]
        repo.update_password.assert_awaited_once_with(1, "hashed")

    def test_real_bcrypt_login_still_works(self, client):
        hashed = password_module.hash_password("adminadmin")
        repo = AsyncMock()
        repo.get_by_username.return_value = User(id=1, username="admin", password=hashed)
        with patch("module.api.v1.auth.UserRepository", return_value=repo):
            good = client.post(
                "/api/v1/auth/login", data={"username": "admin", "password": "adminadmin"}
            )
            bad = client.post(
                "/api/v1/auth/login", data={"username": "admin", "password": "nope-nope"}
            )
        assert good.status_code == 200 and "access_token" in good.json()
        assert bad.status_code == 401


@pytest.mark.asyncio
class TestUserRepositoryOffLoop:
    async def _admin(self, session) -> UserRepository:
        repo = UserRepository(session)
        await repo.create(
            {"username": "admin", "password": password_module.hash_password("adminadmin")}
        )
        await session.commit()
        return repo

    async def test_auth_user_and_update_user_run_bcrypt_off_loop(self, async_session):
        repo = await self._admin(async_session)
        calls: list = []
        with patch("module.repositories.user.verify_password", _loop_recorder(calls, True)):
            result = await repo.auth_user(User(username="admin", password="adminadmin"))
        assert result.status is True
        with patch("module.repositories.user.hash_password", _loop_recorder(calls, "h2")):
            user = await repo.update_user("admin", UserUpdate(password="another-one"))
        assert user.password == "h2"
        assert calls == ["off_loop", "off_loop"]

    async def test_auth_user_real_bcrypt(self, async_session):
        repo = await self._admin(async_session)
        ok = await repo.auth_user(User(username="admin", password="adminadmin"))
        bad = await repo.auth_user(User(username="admin", password="wrong-one"))
        assert (ok.status, bad.status) == (True, False)
