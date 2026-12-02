"""How long a WebUI change waits in the one change queue while a scheduled
refresh of 20 feeds runs (Wave 3 round 3 measurement).

The refresh reads each feed over the network outside the queue and submits
each torrent as its own queue turn, so a WebUI change waits for at most the
one submit in flight, never for the whole refresh. The downloader and the
feed reads are fakes with fixed delays; the numbers print with ``-s``."""
import asyncio
import statistics
import time
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.scheduler.jobs import rss_refresh
from module.services import bangumi_rules

pytestmark = pytest.mark.asyncio

FEEDS = 20
TORRENTS_PER_FEED = 5
FEED_READ_SECONDS = 0.1
SUBMIT_SECONDS = 0.03
UI_CARD = 999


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
    session.add(Bangumi(id=UI_CARD, series_id=UI_CARD, rss_link="", group_name="G", filter=""))
    await session.flush()
    for n in range(1, FEEDS + 1):
        for e in range(TORRENTS_PER_FEED):
            session.add(Torrent(bangumi_id=n, rss_id=n, name=f"S{n} - {e + 1:02d}", url=f"u{n}-{e}",
                                hash=f"{n:020d}{e:020d}", downloaded=False))
    await session.commit()


def _fake_downloader():
    dl = AsyncMock()

    async def add(**_kwargs):
        await asyncio.sleep(SUBMIT_SECONDS)
        return True

    dl.add_torrents.side_effect = add
    dl.held_hashes.return_value = set()
    dl.torrents_info.return_value = []
    return dl


async def _feed_read(_url, *_a, **_k):
    await asyncio.sleep(FEED_READ_SECONDS)
    return []


async def test_a_webui_change_waits_for_one_submit_not_the_whole_refresh(db_session):
    await _seed(db_session)
    sessions = async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False)
    dl = _fake_downloader()
    waits: list[float] = []

    async def webui_toggles(done: asyncio.Event):
        turn = 0
        while not done.is_set():
            async with sessions() as session:
                started = time.monotonic()
                if turn % 2 == 0:
                    result = await bangumi_rules.disable_rule(session, UI_CARD, False)
                else:
                    result = await bangumi_rules.enable_rule(session, UI_CARD)
                waits.append(time.monotonic() - started)
                assert result.status, result.msg_en
            turn += 1
            await asyncio.sleep(0.02)

    with patch.object(rss_refresh, "AsyncSessionLocal", sessions), \
            patch.object(rss_refresh, "create_downloader", return_value=dl), \
            patch.object(rss_refresh.RSSEngine, "parse_rss_feed", _feed_read):
        done = asyncio.Event()
        ui = asyncio.create_task(webui_toggles(done))
        started = time.monotonic()
        result = await rss_refresh.run_refresh_once()
        refresh_seconds = time.monotonic() - started
        done.set()
        await ui

    assert result.ok
    assert dl.add_torrents.await_count == FEEDS * TORRENTS_PER_FEED
    waits.sort()
    p95 = waits[int(len(waits) * 0.95) - 1]
    print(
        f"\n[queue latency] refresh of {FEEDS} feeds / {FEEDS * TORRENTS_PER_FEED} submits: "
        f"{refresh_seconds:.2f}s; {len(waits)} WebUI changes meanwhile: "
        f"mean {statistics.mean(waits) * 1000:.0f} ms, p95 {p95 * 1000:.0f} ms, "
        f"max {waits[-1] * 1000:.0f} ms (one submit = {SUBMIT_SECONDS * 1000:.0f} ms)"
    )
    assert len(waits) >= 20
    assert waits[-1] < 0.5
    assert waits[-1] < refresh_seconds / 5
