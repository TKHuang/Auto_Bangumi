from datetime import UTC, datetime

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker

from module.api.middleware.auth import get_current_user
from module.api.v1 import jellyfin as api
from module.conf import jellyfin as config
from module.domain.ledger_states import OpKind, OpState, OpTrigger
from module.domain.models.ledger import LedgerOp
from module.services import jellyfin as service


@pytest.fixture
async def library(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORE", tmp_path / "settings.enc")
    monkeypatch.setattr(
        service,
        "AsyncSessionLocal",
        async_sessionmaker(db_session.bind, expire_on_commit=False),
    )
    item = dict(
        Id="ep1",
        Type="Episode",
        Name="第 1 集",
        SeriesName="Show",
        SeriesId="series",
        ParentIndexNumber=1,
        IndexNumber=1,
        SeasonId="season",
        Path="/Show/Season 1/Show S01E01.mp4",
    )

    async def episodes(self, library_id):
        yield item.copy()

    async def get(self, item_id):
        return item.copy()

    async def resolve(self, episode, traditional):
        return "第一個故事"

    async def rename(self, item_id, expected, title):
        if item["Name"] != expected:
            return False
        item["Name"] = title
        if item.pop("timeout", False):
            raise httpx.ReadTimeout("lost response")
        return True

    async def libraries(self):
        return [{"id": "shows", "name": "TV"}]

    for name, method in [
        ("episodes", episodes),
        ("item", get),
        ("resolve", resolve),
        ("rename", rename),
        ("libraries", libraries),
    ]:
        monkeypatch.setattr(service.JellyfinClient, name, method)
    cfg = config.Settings(
        enabled=True, url="http://fixture", api_key="a" * 32, library_id="shows"
    )
    return cfg, item


async def test_undo_skips_manual_edits_and_is_not_reapplied(library):
    cfg, item = library
    assert (await service.scan(cfg)).repaired == 1
    assert item["Name"] == "第一個故事"
    assert (await service.scan(cfg)).repaired == 0
    [row] = await service.history(cfg)
    assert row["before"] == "第 1 集" and row["after"] == item["Name"]
    assert not await service.undo(
        cfg.model_copy(update={"library_id": "other"}), row["id"]
    )
    item["Name"] = "我的標題"
    assert not await service.undo(cfg, row["id"])
    assert item["Name"] == "我的標題"
    item["Name"] = row["after"]
    assert await service.undo(cfg, row["id"])
    assert (await service.scan(cfg)).repaired == 0
    assert item["Name"] == row["before"]
    assert (await service.history(cfg))[0]["undone"]


async def test_server_applied_edit_before_timeout(library):
    cfg, item = library
    item["timeout"] = True
    assert (await service.scan(cfg)).failed == 1
    assert (await service.scan(cfg)).repaired == 0
    [row] = await service.history(cfg)
    assert await service.undo(cfg, row["id"])
    assert item["Name"] == "第 1 集"


async def test_placement_delays_and_retries_when_bangumi_was_late(
    library, db_session, monkeypatch
):
    cfg, item = library
    now = 1800000000
    monkeypatch.setattr(service, "time", lambda: now)
    cfg.periodic = False
    cfg.downloads_since = now - 60
    cfg.save()
    db_session.add(
        LedgerOp(
            kind=OpKind.PLACE,
            trigger=OpTrigger.AUTO,
            state=OpState.COMMITTED,
            account_key="fixture",
            finished_at=datetime.fromtimestamp(now, UTC),
        )
    )
    await db_session.commit()
    now += 599
    await service.jellyfin_job()
    assert item["Name"] == "第 1 集"

    async def missing(*args):
        return None

    with monkeypatch.context() as patch:
        patch.setattr(service.JellyfinClient, "resolve", missing)
        now += 1
        await service.jellyfin_job()
    now += 3599
    await service.jellyfin_job()
    assert item["Name"] == "第 1 集"
    now += 1
    await service.jellyfin_job()
    assert item["Name"] == "第一個故事"


async def test_authenticated_settings_keep_key_on_same_server_only(library):
    cfg, _ = library
    app = FastAPI()
    app.include_router(api.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/jellyfin/"
    ) as client:
        assert (await client.get("settings")).status_code == 401
        app.dependency_overrides[get_current_user] = lambda: "admin"
        assert not (await client.get("settings")).json()["enabled"]
        assert (await client.post("scan")).status_code == 409
        payload = cfg.public() | {"api_key": cfg.api_key}
        assert (
            await client.put("settings", json=payload | {"library_id": ""})
        ).status_code == 400
        response = await client.put("settings", json=payload)
        assert response.json() == cfg.public()
        assert (
            cfg.api_key not in response.text
            and cfg.api_key.encode() not in config.STORE.read_bytes()
        )
        assert (
            await client.post("test", json={"url": cfg.url + "/"})
        ).status_code == 200
        assert (
            await client.post("test", json={"url": "http://other"})
        ).status_code == 400
        async with service.writer:
            assert (await client.post("scan")).status_code == 409
        assert (await client.post("scan")).json()["repaired"] == 1
        [row] = (await client.get("history")).json()
        assert (await client.post(f"history/{row['id']}/undo")).json() == {"ok": True}
