"""``scripts/ledger/bind_legacy_show.py`` against the real ``/api/v1/ledger``
routes, a SQLite ledger and FakeDrive: a dry run binds nothing, a confirm
binds every episode with one candidate, a second run changes nothing, and an
ambiguous episode or an answer it does not expect stops it with nothing bound."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from module.api.middleware.auth import get_current_user
from module.api.v1 import ledger as ledger_api
from module.conf import settings
from module.database.engine import get_db_session
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.ledger_ops_helpers import MKV
from tests.legacy_binding_helpers import Librarian
from tests.test_ledger.test_u5a_api import _Checked, episodes
from tests.tidy_helpers import SEASON

sys.path.insert(0, str(Path(__file__).parents[3]))
from scripts.ledger.bind_legacy_show import run  # noqa: E402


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


async def _show(lib, count: int = 3):
    olds = [await lib.old_episode(n) for n in range(1, count + 1)]
    return olds, olds[0].torrent.bangumi_id


async def _unbound(api) -> set[str]:
    return {key for key, e in (await episodes(api)).items() if e["legacy_binding"] is not None}


async def test_a_dry_run_binds_nothing_and_a_confirm_binds_every_episode_once(lib, api):
    olds, bangumi_id = await _show(lib)
    lines: list[str] = []

    assert await run(api, bangumi_id, confirm=False, out=lines.append) == 0
    assert await _unbound(api) == {"E01", "E02", "E03"}
    assert sum("candidate" in line for line in lines) == 3
    assert lines[-1].startswith("dry run: 3 episode(s)")

    lines.clear()
    assert await run(api, bangumi_id, confirm=True, out=lines.append) == 0
    assert await _unbound(api) == set()
    assert lines[-1] == "bound 3 episode(s)"

    lines.clear()
    assert await run(api, bangumi_id, confirm=True, out=lines.append) == 0
    assert lines == [f"bangumi {bangumi_id}: every episode is bound already"]
    assert lib.drive.write_calls == []


async def test_an_ambiguous_episode_stops_the_confirm_before_any_bind(lib, api):
    olds, bangumi_id = await _show(lib)
    lib.drive.put_file(lib.make(SEASON), "Show S01E02.mp4", size=700, mime_type=MKV)
    lines: list[str] = []

    assert await run(api, bangumi_id, confirm=True, out=lines.append) == 2
    assert await _unbound(api) == {"E01", "E02", "E03"}
    assert "E02 (ambiguous)" in lines[-2] and lines[-1] == "nothing was bound"


async def test_a_missing_video_needs_the_owner(lib, api):
    await lib.old_episode(1)
    old = await lib.old_episode(2, file=False)
    lines: list[str] = []

    assert await run(api, old.torrent.bangumi_id, confirm=True, out=lines.append) == 2
    assert await _unbound(api) == {"E01", "E02"}
    assert "E02 (no_file)" in lines[-2]


async def test_a_folder_it_cannot_read_stops_it(lib, api):
    olds, bangumi_id = await _show(lib)
    lib.drive.break_listing(lib.season_id(), after=0)
    lines: list[str] = []

    assert await run(api, bangumi_id, confirm=True, out=lines.append) == 1
    assert lines[0].startswith("stopped:") and "listing_incomplete" in lines[0]
    assert await _unbound(api) == {"E01", "E02", "E03"}


async def test_a_server_error_stops_it(lib, api):
    olds, bangumi_id = await _show(lib)

    async def broken(request):
        return httpx.Response(500, json={"msg": "boom"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(broken), base_url="http://ab") as client:
        lines: list[str] = []
        assert await run(client, bangumi_id, confirm=True, out=lines.append) == 1
    assert "answered 500" in lines[0]
    assert await _unbound(api) == {"E01", "E02", "E03"}


async def test_no_answer_mid_batch_stops_it_with_what_it_bound(lib, api):
    olds, bangumi_id = await _show(lib)
    asgi = api._transport
    binds = 0

    class TimesOut(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            nonlocal binds
            if request.url.path.endswith("/legacy-bind"):
                binds += 1
                if binds == 2:
                    raise httpx.ReadTimeout("timed out", request=request)
            return await asgi.handle_async_request(request)

    async with httpx.AsyncClient(transport=TimesOut(), base_url="http://ab") as client:
        lines: list[str] = []
        assert await run(client, bangumi_id, confirm=True, out=lines.append) == 1
    assert lines[-2].startswith("stopped: POST") and "ReadTimeout" in lines[-2]
    assert lines[-1] == "bound before the stop: E01"
    assert await _unbound(api) == {"E02", "E03"}
