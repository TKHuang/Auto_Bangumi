"""Round 4 measurement (the owner's ask): while a refresh submits to a
downloader that takes ``AB_SLOW_DOWNLOADER_SECONDS`` per call (PikPak at
its slowest; 1 s by default, the report runs it with 10), the WebUI's
other changes and reads each wait less than 200 ms.

The submit holds the downloader lane and hands the change queue back while
the downloader answers (``outside_queue``), so an edit of another card, an
enable, a disable that keeps files and a list read never wait for it.
Numbers print with ``-s``."""
import asyncio
import os
import time
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.models.bangumi import BangumiUpdate
from module.repositories.bangumi import BangumiRepository
from module.scheduler.jobs import rss_refresh
from module.services import bangumi_rules

pytestmark = pytest.mark.asyncio

DELAY = float(os.getenv("AB_SLOW_DOWNLOADER_SECONDS", "1"))
FEEDS = 2
UI_CARD = 999
LIMIT = 0.2


async def _seed(session) -> None:
    for n in range(1, FEEDS + 1):
        session.add(RSSItem(id=n, name=f"feed{n}", url=f"https://feeds.invalid/{n}", aggregate=False,
                            parser="mikan", enabled=True))
        session.add(Series(id=n, mikan_bangumi_id=n, canonical_title=f"S{n}", normalized_title=f"s{n}",
                           season=1, root_path=f"/b/S{n}"))
    session.add(Series(id=UI_CARD, mikan_bangumi_id=UI_CARD, canonical_title="UI", normalized_title="ui",
                       season=1, root_path="/b/UI"))
    await session.flush()
    for n in range(1, FEEDS + 1):
        session.add(Bangumi(id=n, series_id=n, rss_id=n, rss_link=f"https://feeds.invalid/{n}",
                            group_name="G", filter="", eps_collect=True))
        session.add(Torrent(bangumi_id=n, rss_id=n, name=f"S{n} - 01", url=f"u{n}",
                            hash=f"{n:040d}", downloaded=False))
    session.add(Bangumi(id=UI_CARD, series_id=UI_CARD, rss_link="", group_name="G", filter=""))
    await session.commit()


def _slow_downloader(in_flight: asyncio.Event):
    dl = AsyncMock()

    async def add(**_kwargs):
        in_flight.set()
        await asyncio.sleep(DELAY)
        return True

    dl.add_torrents.side_effect = add
    dl.held_hashes.return_value = set()
    dl.torrents_info.return_value = []
    return dl


async def _no_items(_url, *_a, **_k):
    return []


def _filter_edit(text: str) -> BangumiUpdate:
    return BangumiUpdate(
        official_title="UI", season=1, title_raw="", group_name="G", filter=text, rss_link="",
        eps_collect=False, offset=0, added=False, deleted=False,
    )


async def test_the_webui_never_waits_for_a_slow_downloader(db_session):
    await _seed(db_session)
    sessions = async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False)
    in_flight = asyncio.Event()
    dl = _slow_downloader(in_flight)
    waits: dict[str, list[float]] = {"edit rule": [], "enable": [], "disable (keep files)": [], "list cards": []}

    async def timed(name, call):
        async with sessions() as session:
            started = time.monotonic()
            result = await call(session)
            waits[name].append(time.monotonic() - started)
            return result

    async def webui(done: asyncio.Event):
        await in_flight.wait()
        turn = 0
        while not done.is_set():
            edit = await timed("edit rule", lambda s: bangumi_rules.update_rule(s, UI_CARD, _filter_edit(f"x{turn}")))
            assert edit.status, edit.msg_en
            off = await timed("disable (keep files)", lambda s: bangumi_rules.disable_rule(s, UI_CARD, False))
            assert off.status, off.msg_en
            on = await timed("enable", lambda s: bangumi_rules.enable_rule(s, UI_CARD))
            assert on.status, on.msg_en
            listed = await timed("list cards", lambda s: BangumiRepository(s).get_listed())
            assert listed
            turn += 1
            await asyncio.sleep(0.05)

    with patch.object(rss_refresh, "AsyncSessionLocal", sessions), \
            patch.object(rss_refresh, "create_downloader", return_value=dl), \
            patch.object(rss_refresh.RSSEngine, "parse_rss_feed", _no_items):
        done = asyncio.Event()
        ui = asyncio.create_task(webui(done))
        started = time.monotonic()
        result = await rss_refresh.run_refresh_once()
        refresh_seconds = time.monotonic() - started
        done.set()
        await ui

    assert result.ok
    assert dl.add_torrents.await_count == FEEDS
    summary = ", ".join(
        f"{name} max {max(times) * 1000:.0f} ms over {len(times)}" for name, times in waits.items()
    )
    print(
        f"\n[slow downloader] {FEEDS} submits of {DELAY:.1f}s each, refresh {refresh_seconds:.1f}s; "
        f"WebUI meanwhile: {summary}"
    )
    for name, times in waits.items():
        assert times, name
        assert max(times) < LIMIT, (name, max(times))
