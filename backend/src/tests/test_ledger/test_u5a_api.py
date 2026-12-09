"""``/api/v1/ledger``: the version center and the owner's decisions as the
WebUI calls them, against a real SQLite ledger and FakeDrive playing
PikPak; every request runs as a checked entry, like ``CheckedRequests``."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from module.api.middleware.auth import get_current_user
from module.api.v1 import ledger as ledger_api
from module.concurrency.mutation import checked_entry
from module.conf import settings
from module.database.engine import get_db_session
from module.domain.ledger_states import AttemptProblem
from module.services.downloader.cloud_drive import DriveError
from module.services.ledger_center import AttemptActions
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.ledger_ops_helpers import MKV, Owner
from tests.test_ledger.test_u5a_legacy_swaps import leftover_swap
from tests.tidy_helpers import SEASON

VERSIONS = f"{SEASON}/.versions"


class _Checked:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        with checked_entry(f"{scope['method']} {scope['path']}"):
            await self.app(scope, receive, send)


@pytest.fixture
async def ow(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)
    async with ledger_session(tmp_path / "api.db") as session:
        owner = Owner(session)
        monkeypatch.setattr(ledger_api, "_drive", lambda: owner.drive)
        yield owner


@pytest.fixture
async def api(ow):
    app = FastAPI()
    app.include_router(ledger_api.router, prefix="/api/v1")
    app.add_middleware(_Checked)

    async def user():
        return "owner"

    async def db():
        yield ow.session

    app.dependency_overrides[get_current_user] = user
    app.dependency_overrides[get_db_session] = db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ab") as client:
        yield client


async def two_waiting(ow):
    """E03 and E04 placed from group A, B's release of each waiting."""
    for ep in ("03", "04"):
        await ow.placed(f"[A] Show - {ep} [1080p].mkv")
    for ep in ("03", "04"):
        _, attempt = await ow.single(f"[B] Show - {ep} [1080p].mkv", 800, group="B")
        await ow.tidy_attempt(attempt)


async def episodes(api, **params):
    answer = await api.get("/api/v1/ledger/versions", params=params)
    assert answer.status_code == 200
    return {e["episode_key"]: e for show in answer.json()["shows"] for e in show["episodes"]}


class TestVersions:
    async def test_the_overview_and_one_episode(self, ow, api):
        await two_waiting(ow)
        answer = (await api.get("/api/v1/ledger/versions")).json()
        assert (answer["inbox_path"], answer["waiting_count"], answer["ledger_enabled"]) == (INBOX, 2, True)
        eps = await episodes(api, waiting_only="true")
        assert sorted(eps) == ["E03", "E04"] and all(len(e["awaiting"]) == 1 for e in eps.values())
        one = await api.get(f"/api/v1/ledger/versions/{eps['E03']['slot_id']}")
        assert one.status_code == 200 and one.json()["episode_key"] == "E03"
        missing = await api.get("/api/v1/ledger/versions/999")
        assert (missing.status_code, missing.json()["code"]) == (404, "not_found")


class TestDecisions:
    async def test_a_batch_answers_each_item_and_a_stale_one_changes_nothing(self, ow, api):
        await two_waiting(ow)
        eps = await episodes(api)
        e3, e4 = eps["E03"], eps["E04"]
        items = [
            {"slot_id": e3["slot_id"], "member_id": e3["awaiting"][0]["member_id"], "action": "replace",
             "shown_slot_version": e3["slot_version"]},
            {"slot_id": e4["slot_id"], "member_id": e4["awaiting"][0]["member_id"], "action": "reject",
             "shown_slot_version": e4["slot_version"] - 1},
        ]
        answer = await api.post("/api/v1/ledger/decisions", json={"items": items})
        assert answer.status_code == 200
        body = answer.json()
        assert [(r["action"], r["result"], r["http_status"], r["code"]) for r in body["results"]] == [
            ("replace", "done", 200, None), ("reject", "conflict", 409, "version_conflict")]
        assert body["summary"]["done"] == 1 and body["summary"]["conflict"] == 1
        assert ow.names(VERSIONS) == ["Show S01E03 - Previous.mkv"]
        eps = await episodes(api)
        assert eps["E03"]["awaiting"] == [] and len(eps["E03"]["shelf"]) == 1
        assert len(eps["E04"]["awaiting"]) == 1 and eps["E04"]["rejected"] == []

    async def test_switch_back_and_forth_from_the_shelf(self, ow, api):
        await two_waiting(ow)
        e3 = (await episodes(api))["E03"]
        first = e3["active"]["member_id"]
        replaced = await api.post(f"/api/v1/ledger/episodes/{e3['slot_id']}/replace",
                                  json={"member_id": e3["awaiting"][0]["member_id"],
                                        "shown_slot_version": e3["slot_version"]})
        assert replaced.status_code == 200 and replaced.json()["result"] == "done"
        for _ in range(2):
            e3 = (await episodes(api))["E03"]
            (shelved,) = e3["shelf"]
            switched = await api.post(f"/api/v1/ledger/episodes/{e3['slot_id']}/switch",
                                      json={"member_id": shelved["member_id"],
                                            "shown_slot_version": e3["slot_version"]})
            assert switched.status_code == 200, switched.json()
            assert (await episodes(api))["E03"]["active"]["member_id"] == shelved["member_id"]
        assert (await episodes(api))["E03"]["active"]["member_id"] != first
        assert "Show S01E03.mkv" in ow.names(SEASON)

    async def test_errors(self, ow, api):
        await two_waiting(ow)
        e3 = (await episodes(api))["E03"]
        member = e3["awaiting"][0]["member_id"]
        stale = await api.post(f"/api/v1/ledger/episodes/{e3['slot_id']}/reject",
                               json={"member_id": member, "shown_slot_version": e3["slot_version"] + 5})
        assert (stale.status_code, stale.json()["code"]) == (409, "version_conflict")
        gone = await api.post("/api/v1/ledger/episodes/999/replace", json={"member_id": 1, "shown_slot_version": 1})
        assert (gone.status_code, gone.json()["code"]) == (404, "not_found")
        refused = await api.post(f"/api/v1/ledger/episodes/{e3['slot_id']}/reject",
                                 json={"member_id": e3["active"]["member_id"],
                                       "shown_slot_version": e3["slot_version"]})
        assert (refused.status_code, refused.json()["result"]) == (422, "refused")
        unshown = await api.post(f"/api/v1/ledger/episodes/{e3['slot_id']}/replace", json={"member_id": member})
        assert unshown.status_code == 422
        bogus = await api.post(f"/api/v1/ledger/episodes/{e3['slot_id']}/delete",
                               json={"member_id": member, "shown_slot_version": e3["slot_version"]})
        assert bogus.status_code == 422

    async def test_without_pikpak_every_action_is_409_and_reads_still_answer(self, ow, api, monkeypatch):
        await two_waiting(ow)
        monkeypatch.setattr(settings.downloader, "type", "qbittorrent")
        e3 = (await episodes(api))["E03"]
        answer = await api.post(f"/api/v1/ledger/episodes/{e3['slot_id']}/replace",
                                json={"member_id": e3["awaiting"][0]["member_id"],
                                      "shown_slot_version": e3["slot_version"]})
        assert (answer.status_code, answer.json()["code"]) == (409, "ledger_disabled")
        assert (await api.get("/api/v1/ledger/attention")).json()["ledger_enabled"] is False


class TestAttention:
    async def test_a_stopped_op_is_listed_and_retried(self, ow, api):
        await two_waiting(ow)
        e3 = (await episodes(api))["E03"]
        theirs = ow.drive.put_file(ow.folder(SEASON), "Show S01E03.mp4", mime_type="video/mp4")
        stopped = await api.post(f"/api/v1/ledger/episodes/{e3['slot_id']}/replace",
                                 json={"member_id": e3["awaiting"][0]["member_id"],
                                       "shown_slot_version": e3["slot_version"]})
        assert (stopped.status_code, stopped.json()["result"], stopped.json()["code"]) == (202, "needs_owner", "name_taken")
        assert theirs in stopped.json()["detail"]
        (item,) = (await api.get("/api/v1/ledger/attention")).json()["ops"]
        assert item["error_code"] == "name_taken" and "retry" in item["actions"]
        ow.drive.vanish(theirs)
        retried = await api.post(f"/api/v1/ledger/ops/{item['op_id']}/retry")
        assert (retried.status_code, retried.json()["op_state"]) == (200, "committed")
        assert (await api.get("/api/v1/ledger/attention")).json()["count"] == 0

    async def test_the_owner_names_the_episode_of_an_ambiguous_attempt(self, ow, api):
        files = {"[A] Show - 04 [1080p].mkv": 700}
        torrent = await ow.torrent("[A] Show - 03 [1080p]", files)
        attempt = await ow.complete(torrent, {"[A] Show - 04 [1080p].mkv": (700, MKV)},
                                    root_name="[A] Show - 03 [1080p]")
        assert (await ow.tidy_attempt(attempt)).problem is AttemptProblem.AMBIGUOUS_EPISODE
        (item,) = (await api.get("/api/v1/ledger/attention")).json()["attempts"]
        assert item["problem"] == "ambiguous_episode"
        bad = await api.post(f"/api/v1/ledger/attempts/{attempt}/assign-episode", json={"episode": 0})
        assert bad.status_code == 422
        done = await api.post(f"/api/v1/ledger/attempts/{attempt}/assign-episode", json={"episode": 4})
        assert done.status_code == 200, done.json()
        assert ow.names(SEASON) == ["Show S01E04.mkv"]
        gone = await api.post("/api/v1/ledger/attempts/999/abandon")
        assert gone.status_code == 404

    async def test_a_leftover_swap_is_probed_then_restored(self, ow, api):
        swap_id, _, _, old = await leftover_swap(ow)
        (listed,) = (await api.get("/api/v1/ledger/legacy-swaps")).json()["swaps"]
        assert listed["swap_id"] == swap_id and listed["leftover"]
        theirs = ow.drive.put_file(ow.folder(SEASON), "Show S01E03.mkv", size=710, mime_type=MKV)
        probe = (await api.post(f"/api/v1/ledger/legacy-swaps/{swap_id}/probe")).json()["probe"]
        assert (probe["safe"], probe["reason"]) == (False, "official_name_taken")
        refused = await api.post(f"/api/v1/ledger/legacy-swaps/{swap_id}/restore")
        assert (refused.status_code, refused.json()["code"]) == (422, "official_name_taken")
        ow.drive.vanish(theirs)
        restored = await api.post(f"/api/v1/ledger/legacy-swaps/{swap_id}/restore")
        assert restored.status_code == 200 and restored.json()["probe"]["safe"]
        assert ow.drive.path_of(old) == f"{SEASON}/Show S01E03.mkv"
        assert (await api.get("/api/v1/ledger/attention")).json()["legacy_swaps"] == []
        missing = await api.post("/api/v1/ledger/legacy-swaps/999/probe")
        assert missing.status_code == 404


class TestADriveErrorAnswersTheSameAloneOrInABatch:
    async def test_a_drive_error_is_waiting_drive_error_for_one_button_and_for_the_batch(self, ow, api, monkeypatch):
        async def broken(self, attempt_id):
            raise DriveError("PikPak timed out")

        monkeypatch.setattr(AttemptActions, "recheck", broken)
        alone = await api.post("/api/v1/ledger/attempts/7/recheck")
        assert alone.status_code == 202
        batch = await api.post("/api/v1/ledger/answers", json={"items": [
            {"kind": "attempt", "id": 7, "action": "recheck"}]})
        assert batch.status_code == 200
        (item,) = batch.json()["results"]
        expected = {"action": "recheck", "result": "waiting", "code": "drive_error", "detail": "PikPak timed out"}
        assert {k: alone.json()[k] for k in expected} == expected
        assert {k: item[k] for k in expected} == expected
        assert item["http_status"] == alone.status_code
