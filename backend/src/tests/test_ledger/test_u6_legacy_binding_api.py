"""``/api/v1/ledger``'s legacy audit and confirm as the WebUI calls them,
against a real SQLite ledger and FakeDrive, every request a checked entry."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from module.api.middleware.auth import get_current_user
from module.api.v1 import ledger as ledger_api
from module.conf import settings
from module.database.engine import get_db_session
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.legacy_binding_helpers import Librarian
from tests.test_ledger.test_u5a_api import _Checked, episodes


@pytest.fixture
async def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)
    async with ledger_session(tmp_path / "api.db") as session:
        librarian = Librarian(session)
        monkeypatch.setattr(ledger_api, "_drive", lambda: librarian.drive)
        yield librarian


@pytest.fixture
async def api(lib):
    app = FastAPI()
    app.include_router(ledger_api.router, prefix="/api/v1")
    app.add_middleware(_Checked)

    async def user():
        return "owner"

    async def db():
        yield lib.session

    app.dependency_overrides[get_current_user] = user
    app.dependency_overrides[get_db_session] = db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ab") as client:
        yield client


def confirmation(shown: dict, file_id: str) -> dict:
    binding = shown["legacy_binding"]
    return {"member_id": binding["member_id"], "file_id": file_id,
            "fingerprint": binding["audit"]["fingerprint"], "shown_slot_version": shown["slot_version"]}


async def test_the_owner_audits_then_confirms_over_http(lib, api):
    old = await lib.old_episode()
    url = f"/api/v1/ledger/episodes/{old.slot_id}"
    shown = (await episodes(api))["E03"]
    assert shown["legacy_binding"] == {
        "member_id": old.member_id, "kind": "no_file_id", "recorded_file_id": None, "recorded_size": 700,
        "audit": None}
    audit = await api.post(f"{url}/legacy-audit")
    assert (audit.status_code, audit.json()["result"], audit.json()["code"]) == (200, "done", "candidate")
    shown = (await episodes(api))["E03"]
    unnamed = await api.post(f"{url}/legacy-bind", json={"member_id": old.member_id, "file_id": old.file_id})
    assert unnamed.status_code == 422
    stale = await api.post(f"{url}/legacy-bind",
                           json=dict(confirmation(shown, old.file_id), fingerprint="0" * 64))
    assert (stale.status_code, stale.json()["code"]) == (409, "listing_changed")
    other = await api.post(f"{url}/legacy-bind", json=confirmation(shown, "F999999"))
    assert (other.status_code, other.json()["code"]) == (422, "not_bindable")
    done = await api.post(f"{url}/legacy-bind", json=confirmation(shown, old.file_id))
    assert (done.status_code, done.json()["result"], done.json()["action"]) == (200, "done", "legacy_bind")
    assert (await episodes(api))["E03"]["legacy_binding"] is None
    again = await api.post(f"{url}/legacy-audit")
    assert (again.status_code, again.json()["code"]) == (422, "not_legacy")
    missing = await api.post("/api/v1/ledger/episodes/999/legacy-audit")
    assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
    assert lib.drive.write_calls == []


async def test_a_source_not_read_in_full_answers_waiting(lib, api):
    old = await lib.old_episode()
    lib.drive.break_listing(lib.season_id(), after=0)
    answer = await api.post(f"/api/v1/ledger/episodes/{old.slot_id}/legacy-audit")
    assert (answer.status_code, answer.json()["code"]) == (202, "listing_incomplete")


async def test_qbittorrent_has_no_legacy_binding_actions(lib, api, monkeypatch):
    old = await lib.old_episode()
    monkeypatch.setattr(settings.downloader, "type", "qbittorrent")
    url = f"/api/v1/ledger/episodes/{old.slot_id}"
    for answer in (await api.post(f"{url}/legacy-audit"),
                   await api.post(f"{url}/legacy-bind", json={"member_id": old.member_id, "file_id": old.file_id,
                                                             "fingerprint": "x", "shown_slot_version": 1})):
        assert (answer.status_code, answer.json()["code"]) == (409, "ledger_disabled")
    assert lib.drive.calls == []
