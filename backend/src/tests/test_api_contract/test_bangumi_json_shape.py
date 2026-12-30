"""Pin the exact JSON the WebUI reads for bangumi rows.

These run the real routers against a real SQLite DB: a Bangumi row with its
Series loaded, as every repository read returns it. The expected bodies are
byte-for-byte what the API returned before the Bangumi type boundary change
(ticket 07), key order included, plus the ``version`` and ``series_version``
keys added on purpose for stale-edit detection (ticket 13 item 16).
"""
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from module.domain.models.bangumi import Bangumi
from module.domain.models.base import Base
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState


def _body(content) -> bytes:
    return json.dumps(
        content, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")
    ).encode("utf-8")


FRIEREN = {
    "id": 1, "rss_id": 1, "official_title": "Frieren", "year": "2023",
    "title_raw": "", "season": 2, "season_raw": None, "group_name": "LoliHouse",
    "dpi": "1080p", "source": "WEB-DL", "subtitle": "CHT", "eps_collect": True,
    "offset": 3, "filter": "720,\\d+-\\d+", "rss_link": "https://mikanani.me/RSS/a",
    "poster_link": "posters/f.jpg", "added": True, "rule_name": "frieren rule",
    "save_path": "/data/Bangumi/Frieren (2023)/Season 2", "deleted": False,
    "pending_review": False, "global_filter_matches": None,
    "torrent_count": 0, "episode_count": 0, "completed_count": None,
    "version": 1, "series_version": 1,
    "custom_save_path": False,
}
CUSTOM = {
    "id": 2, "rss_id": 1, "official_title": "", "year": None,
    "title_raw": "", "season": 1, "season_raw": None, "group_name": "Unknown",
    "dpi": None, "source": None, "subtitle": None, "eps_collect": False,
    "offset": 0, "filter": "", "rss_link": "", "poster_link": None,
    "added": False, "rule_name": None, "save_path": "/custom/path",
    "deleted": False, "pending_review": False, "global_filter_matches": None,
    "torrent_count": 0, "episode_count": 0, "completed_count": None,
    "version": 1, "series_version": 1,
    "custom_save_path": True,
}
PENDING = {
    "id": 3, "rss_id": 2, "official_title": "Dandadan", "year": None,
    "title_raw": "", "season": 1, "season_raw": None, "group_name": "ANi",
    "dpi": None, "source": None, "subtitle": None, "eps_collect": False,
    "offset": 0, "filter": "720", "rss_link": "https://mikanani.me/RSS/agg",
    "poster_link": "https://img.example/d.jpg", "added": False, "rule_name": None,
    "save_path": "/data/Bangumi/Dandadan/Season 1", "deleted": False,
    "pending_review": True, "global_filter_matches": "合集, 简",
    "torrent_count": 0, "episode_count": 0, "completed_count": None,
    "version": 1, "series_version": 1,
    "custom_save_path": False,
}


@pytest.fixture
async def session_maker(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'shape.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        session.add_all([
            RSSItem(id=1, url="https://mikanani.me/RSS/a", name="a"),
            RSSItem(id=2, url="https://mikanani.me/RSS/agg", name="agg", aggregate=True),
            Series(
                id=1, canonical_title="Frieren", normalized_title="frieren",
                season=2, year=2023, root_path="/data/Bangumi/Frieren (2023)",
                poster_url="posters/f.jpg",
            ),
            Series(
                id=2, canonical_title="", normalized_title="", season=1,
                root_path="/data/Bangumi/Untitled",
            ),
            Series(
                id=3, canonical_title="Dandadan", normalized_title="dandadan",
                season=1, root_path="/data/Bangumi/Dandadan",
                poster_url="https://img.example/d.jpg",
            ),
        ])
        await session.flush()
        session.add_all([
            Bangumi(
                id=1, rss_id=1, series_id=1, group_name="LoliHouse", dpi="1080p",
                source="WEB-DL", subtitle="CHT", eps_collect=True, offset=3,
                filter="720,\\d+-\\d+", rss_link="https://mikanani.me/RSS/a",
                added=True, rule_name="frieren rule",
            ),
            Bangumi(
                id=2, rss_id=1, series_id=2, filter="", path_override="/custom/path",
            ),
            Bangumi(
                id=3, rss_id=2, series_id=3, group_name="ANi", filter="720",
                rss_link="https://mikanani.me/RSS/agg", pending_review=True,
                global_filter_matches="合集, 简",
            ),
        ])
        await session.flush()
        session.add_all([
            Torrent(bangumi_id=1, name="Frieren 01", url="u1", hash="a" * 40),
            Torrent(bangumi_id=1, name="Frieren 02", url="u2", hash="b" * 40),
            Torrent(
                bangumi_id=1, name="", url="", hash="c" * 40,
                downloaded=True, state=TorrentState.EXCLUDED,
            ),
        ])
        await session.commit()
    yield maker
    await engine.dispose()


@pytest.fixture
async def client(session_maker):
    from module.api.middleware.auth import get_current_user
    from module.api.v1.bangumi import router as bangumi_router
    from module.api.v1.rss import router as rss_router
    from module.database.engine import get_db_session

    app = FastAPI()
    app.include_router(bangumi_router, prefix="/api/v1")
    app.include_router(rss_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: "testuser"

    async def _session():
        async with session_maker() as session:
            yield session

    app.dependency_overrides[get_db_session] = _session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_get_all_json(client):
    resp = await client.get("/api/v1/bangumi/get/all")
    assert resp.status_code == 200
    assert resp.content == _body([
        {**FRIEREN, "torrent_count": 2, "episode_count": 2, "completed_count": 0},
        {**CUSTOM, "completed_count": 0},
    ])


async def test_get_one_json_series_fields(client):
    resp = await client.get("/api/v1/bangumi/get/1")
    assert resp.status_code == 200
    assert resp.content == _body(FRIEREN)


async def test_get_one_json_path_override_and_missing_poster(client):
    resp = await client.get("/api/v1/bangumi/get/2")
    assert resp.status_code == 200
    assert resp.content == _body(CUSTOM)


async def test_get_one_missing_is_404(client):
    resp = await client.get("/api/v1/bangumi/get/99")
    assert resp.status_code == 404
    assert resp.content == _body({
        "msg_en": "Can't find data with 99", "msg_zh": "无法找到 id 99 的数据",
    })


async def test_rss_pending_json(client):
    resp = await client.get("/api/v1/rss/2/pending")
    assert resp.status_code == 200
    assert resp.content == _body([PENDING])


async def test_rss_aggregate_pending_json(client):
    resp = await client.get("/api/v1/rss/aggregate/pending/2")
    assert resp.status_code == 200
    assert resp.content == _body({
        "pending_count": 1,
        "active_count": 0,
        "bangumi": [{
            "id": 3, "rss_id": 2, "official_title": "Dandadan", "year": None,
            "season": 1, "group_name": "ANi", "dpi": None, "source": None,
            "subtitle": None, "filter": "720",
            "rss_link": "https://mikanani.me/RSS/agg",
            "poster_link": "https://img.example/d.jpg", "pending_review": True,
            "global_filter_matches": ["合集", "简"],
        }],
    })


def _update_payload(row: dict, **changes) -> dict:
    payload = {k: v for k, v in row.items() if k not in (
        "id", "pending_review", "global_filter_matches", "torrent_count", "episode_count",
        "completed_count",
    )}
    payload.update(changes)
    return payload


@asynccontextmanager
async def _patched_update_route():
    downloader = MagicMock()
    downloader.move_torrent = AsyncMock(return_value=True)
    renamer = MagicMock()
    renamer.return_value.rename_bangumi = AsyncMock(return_value=[])
    with patch("module.services.bangumi_rules.create_downloader", return_value=downloader), \
         patch("module.services.bangumi_rules.RenamerService", renamer), \
         patch("module.services.bangumi_rules.settings") as settings:
        settings.downloader.path = "/downloads"
        settings.bangumi_manage.rename_method = "pn"
        yield downloader, renamer


async def test_update_writes_series_and_path_override(client):
    payload = _update_payload(
        FRIEREN, official_title="Sousou no Frieren", season=3, year="2024",
        poster_link=None, title_raw="ignored", season_raw="S3",
        group_name="SweetSub", offset=1, rule_name=None, rss_id=None,
    )
    async with _patched_update_route() as (downloader, renamer):
        resp = await client.patch("/api/v1/bangumi/update/1", json=payload)
    assert resp.status_code == 200
    saved = {
        **FRIEREN,
        "rss_id": None, "official_title": "Sousou no Frieren", "year": "2024",
        "season": 3, "group_name": "SweetSub", "offset": 1,
        "poster_link": None, "rule_name": None,
        "save_path": "/downloads/Sousou no Frieren (2024)/Season 3",
        "version": 2, "series_version": 2, "custom_save_path": True,
    }
    # The message reads the title after the update: old_data is the same
    # identity-map row the repository just wrote. ``data`` is that row.
    assert resp.content == _body({
        "msg_en": "Update rule for Sousou no Frieren",
        "msg_zh": "更新 Sousou no Frieren 规則",
        "data": saved,
    })
    downloader.move_torrent.assert_awaited_once()
    assert downloader.move_torrent.await_args.args[1] == (
        "/downloads/Sousou no Frieren (2024)/Season 3"
    )
    renamer.return_value.rename_bangumi.assert_awaited_once_with(downloader, 1)

    after = await client.get("/api/v1/bangumi/get/1")
    assert after.content == _body(saved)


async def test_update_with_null_year_clears_series_year(client):
    payload = _update_payload(FRIEREN, year=None, filter="1080")
    async with _patched_update_route() as (downloader, renamer):
        resp = await client.patch("/api/v1/bangumi/update/1", json=payload)
    assert resp.status_code == 200
    renamer.return_value.rename_bangumi.assert_not_awaited()

    after = await client.get("/api/v1/bangumi/get/1")
    assert after.content == _body({
        **FRIEREN, "filter": "1080", "year": None,
        "save_path": "/downloads/Frieren/Season 2",
        "version": 2, "series_version": 2, "custom_save_path": True,
    })


async def test_update_from_a_stale_version_is_409(client):
    async with _patched_update_route() as (downloader, renamer):
        resp = await client.patch(
            "/api/v1/bangumi/update/1",
            json=_update_payload(FRIEREN, official_title="Stale", series_version=0),
        )
    assert resp.status_code == 409
    assert resp.content == _body({
        "msg_en": "This bangumi was changed elsewhere. Reload the page and edit again.",
        "msg_zh": "该番剧已在别处被修改，请重新加载页面后再编辑。",
        "error_type": "version_conflict",
    })
    downloader.move_torrent.assert_not_awaited()
    after = await client.get("/api/v1/bangumi/get/1")
    assert after.content == _body(FRIEREN)


async def test_update_missing_is_404(client):
    async with _patched_update_route():
        resp = await client.patch(
            "/api/v1/bangumi/update/99", json=_update_payload(FRIEREN)
        )
    assert resp.status_code == 404


async def test_analysis_candidate_json(client):
    from module.models import BangumiCandidate as Candidate

    candidate = Candidate(
        official_title="Frieren", year="2023", title_raw="Sousou no Frieren",
        season=2, season_raw="S2", group_name="LoliHouse", dpi="1080p",
        rss_link="https://mikanani.me/RSS/a", poster_link="posters/f.jpg",
    )
    with patch("module.api.v1.rss.analyser") as analyser:
        analyser.link_to_data = AsyncMock(return_value=candidate)
        resp = await client.post(
            "/api/v1/rss/analysis", json={"url": "https://mikanani.me/RSS/a"}
        )
    assert resp.status_code == 200
    assert resp.content == _body({
        "id": None, "rss_id": None, "official_title": "Frieren", "year": "2023",
        "title_raw": "Sousou no Frieren", "season": 2, "season_raw": "S2",
        "group_name": "LoliHouse", "dpi": "1080p", "source": None,
        "subtitle": None, "eps_collect": False, "offset": 0,
        "filter": "720,\\d+-\\d+", "rss_link": "https://mikanani.me/RSS/a",
        "poster_link": "posters/f.jpg", "added": False, "rule_name": None,
        "save_path": None, "deleted": False, "pending_review": False,
        "global_filter_matches": None, "torrent_count": 0, "episode_count": 0,
        "completed_count": None, "version": None,
    })
