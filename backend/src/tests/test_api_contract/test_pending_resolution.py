"""/api/v1/pending-resolution/* contract tests."""
from __future__ import annotations

import asyncio
import inspect
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from module.api.v1.pending_resolution import router as pending_router
from module.concurrency import registry
from module.concurrency.mutation import checked_entry, serialized
from module.concurrency.rate_limiter import RateLimiter
from module.concurrency.rss_lock import shared_rss_locks
from module.conf import settings
from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.torrent import Torrent
from module.mikan.client import MikanClient
from module.mikan.parser import MikanRef
from module.repositories.torrent import TorrentRepository
from module.scheduler.jobs.enrichment_retry import drain_pending
from module.services.pending_enrichment import PendingEnrichmentService
from module.services.pending_resolve import (
    PendingChanged,
    QueuedRow,
    Resolved,
    ResolvedPending,
    resolve_pending_row,
)
from module.services.pipeline.rss_pipeline import StoreOutcome

# ---------------------------------------------------------------------------
# App fixture — mirrors the pattern used by test_series.py / test_merge.py
# ---------------------------------------------------------------------------


@pytest.fixture
def app():
    """FastAPI app with pending-resolution router, auth bypass, and mocked DB."""
    from module.api.middleware.auth import get_current_user
    from module.database.engine import get_db_session

    application = FastAPI()
    application.include_router(pending_router, prefix="/api/v1")

    async def mock_get_current_user():
        return "testuser"

    application.dependency_overrides[get_current_user] = mock_get_current_user

    async def mock_get_session():
        yield AsyncMock()

    application.dependency_overrides[get_db_session] = mock_get_session
    return application


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mock_pending(info_hash: str = "h1", **overrides: Any) -> MagicMock:
    defaults = dict(
        info_hash=info_hash,
        raw_name="Test Torrent",
        homepage="https://mikan.example.com/h1",
        url="magnet:?xt=urn:btih:h1",
        rss_id=1,
        first_seen_at=datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
        attempt_count=0,
        last_error=None,
        last_attempt_at=None,
    )
    defaults.update(overrides)
    m = MagicMock()
    for k, v in defaults.items():
        setattr(m, k, v)
    return m


# ---------------------------------------------------------------------------
# GET /api/v1/pending-resolution/
# ---------------------------------------------------------------------------


class TestListPending:
    @pytest.mark.asyncio
    async def test_empty_list(self, client: TestClient) -> None:
        with patch("module.api.v1.pending_resolution.PendingEnrichmentService") as mock_cls:
            svc = AsyncMock()
            mock_cls.return_value = svc
            svc.list_pending.return_value = []

            resp = client.get("/api/v1/pending-resolution/")

        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 0
        assert body["items"] == []

    @pytest.mark.asyncio
    async def test_returns_items(self, client: TestClient) -> None:
        items = [_mock_pending("hA"), _mock_pending("hB")]
        with patch("module.api.v1.pending_resolution.PendingEnrichmentService") as mock_cls:
            svc = AsyncMock()
            mock_cls.return_value = svc
            svc.list_pending.return_value = items

            resp = client.get("/api/v1/pending-resolution/")

        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 2
        hashes = {i["info_hash"] for i in body["items"]}
        assert hashes == {"hA", "hB"}

    @pytest.mark.asyncio
    async def test_limit_applied(self, client: TestClient) -> None:
        items = [_mock_pending(f"h{i}") for i in range(5)]
        with patch("module.api.v1.pending_resolution.PendingEnrichmentService") as mock_cls:
            svc = AsyncMock()
            mock_cls.return_value = svc
            svc.list_pending.return_value = items

            resp = client.get("/api/v1/pending-resolution/?limit=2")

        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) == 2
        assert body["total"] == 5

    @pytest.mark.asyncio
    async def test_offset_applied(self, client: TestClient) -> None:
        items = [_mock_pending(f"h{i}") for i in range(4)]
        with patch("module.api.v1.pending_resolution.PendingEnrichmentService") as mock_cls:
            svc = AsyncMock()
            mock_cls.return_value = svc
            svc.list_pending.return_value = items

            resp = client.get("/api/v1/pending-resolution/?offset=2&limit=10")

        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) == 2
        assert body["items"][0]["info_hash"] == "h2"

    @pytest.mark.asyncio
    async def test_item_fields(self, client: TestClient) -> None:
        item = _mock_pending(
            "hZ",
            attempt_count=3,
            last_error="timeout",
            last_attempt_at=datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc),
        )
        with patch("module.api.v1.pending_resolution.PendingEnrichmentService") as mock_cls:
            svc = AsyncMock()
            mock_cls.return_value = svc
            svc.list_pending.return_value = [item]

            resp = client.get("/api/v1/pending-resolution/")

        result = resp.json()["items"][0]
        assert result["info_hash"] == "hZ"
        assert result["attempt_count"] == 3
        assert result["last_error"] == "timeout"
        assert result["last_attempt_at"] is not None


# ---------------------------------------------------------------------------
# POST /api/v1/pending-resolution/{info_hash}/retry
# ---------------------------------------------------------------------------

_HASH = "a" * 40
_REF = MikanRef(mikan_bangumi_id=99, mikan_subgroup_id=7, canonical_title="Show", poster_url=None)


def _counted(summary: dict[str, int]) -> dict[str, int]:
    return {name: n for name, n in summary.items() if n}


def _feed(rss_id: int) -> RSSItem:
    return RSSItem(
        id=rss_id, name=f"feed {rss_id}", aggregate=False, parser="mikan",
        url=f"https://mikanani.me/RSS/Bangumi?bangumiId=99&subgroupid=7&feed={rss_id}",
    )


async def _queue(session: AsyncSession, rss_id: int = 1, *, info_hash: str = _HASH) -> None:
    async with serialized(session):
        await PendingEnrichmentService(session).enqueue(
            info_hash=info_hash, raw_name="[G] Show 01", homepage=None,
            url=f"magnet:?xt=urn:btih:{info_hash}", rss_id=rss_id, published_at=None,
        )
        await session.commit()


def _resolver(resolve) -> MagicMock:
    """A resolver whose ``resolve`` returns or raises ``resolve``, or awaits
    it when it is a function."""
    if inspect.iscoroutinefunction(resolve) or isinstance(resolve, Exception):
        return MagicMock(resolve=AsyncMock(side_effect=resolve))
    return MagicMock(resolve=AsyncMock(return_value=resolve))


class _RetryWorld:
    """The route on a real database, each request with its own session."""

    def __init__(self, sessions, client: httpx.AsyncClient, monkeypatch) -> None:
        self.sessions = sessions
        self.client = client
        self._monkeypatch = monkeypatch

    def mikan(self, resolve) -> MagicMock:
        """Mikan answers ``resolve`` (see ``_resolver``) from now on."""
        resolver = _resolver(resolve)

        @asynccontextmanager
        async def opened(_session):
            yield resolver

        self._monkeypatch.setattr("module.api.v1.pending_resolution.open_mikan_resolver", opened)
        return resolver

    async def retry(self, info_hash: str = _HASH) -> httpx.Response:
        with checked_entry("pending: retry"):
            return await self.client.post(f"/api/v1/pending-resolution/{info_hash}/retry")

    async def queued(self) -> list[tuple[int, int, str | None]]:
        async with self.sessions() as session:
            rows = await PendingEnrichmentService(session).list_pending()
            return [(r.rss_id, r.attempt_count, r.last_error) for r in rows]

    async def stored(self) -> tuple[int, list[str]]:
        """How many bangumi there are, and the torrents' hashes."""
        async with self.sessions() as session:
            bangumi = await session.scalar(select(func.count(Bangumi.id)))
            return bangumi, list(await session.scalars(select(Torrent.hash)))


@pytest.fixture
async def world(db_session, monkeypatch):
    from module.api.middleware.auth import get_current_user
    from module.database.engine import get_db_session

    db_session.add_all([_feed(1), _feed(2)])
    await db_session.commit()
    await _queue(db_session)
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)

    async def own_session():
        async with sessions() as session:
            yield session

    application = FastAPI()
    application.include_router(pending_router, prefix="/api/v1")
    application.dependency_overrides[get_current_user] = lambda: "user"
    application.dependency_overrides[get_db_session] = own_session
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://fixture.invalid") as http:
        yield _RetryWorld(sessions, http, monkeypatch)


class TestRetryPending:
    async def test_a_retry_mikan_answers_stores_the_torrent_at_once(self, world, monkeypatch):
        async def episode_page(_client, _info_hash):
            return (
                '<div class="bangumi-title"><a href="/Home/Bangumi/99">Show</a></div>'
                '<a href="/Home/Bangumi/99#7">sub</a>',
                200,
            )

        monkeypatch.setattr(MikanClient, "fetch_episode_page", episode_page)
        monkeypatch.setitem(registry._LIMITERS, "mikan", RateLimiter(2, 0))

        response = await world.retry()

        assert response.status_code == 200
        body = response.json()
        assert (body["resolved"], body["mikan_bangumi_id"], body["mikan_subgroup_id"]) == (True, 99, 7)
        assert await world.stored() == (1, [_HASH])
        assert await world.queued() == []

    async def test_an_unknown_hash_answers_404(self, world):
        resolver = world.mikan(_REF)
        assert (await world.retry("b" * 40)).status_code == 404
        resolver.resolve.assert_not_awaited()

    @pytest.mark.parametrize(
        ("answer", "error"),
        [
            (RuntimeError("fetch failed"), "RuntimeError: fetch failed"),
            (None, "resolver returned None"),
        ],
    )
    async def test_a_retry_mikan_does_not_answer_counts_an_attempt(self, world, answer, error):
        world.mikan(answer)
        body = (await world.retry()).json()
        assert (body["resolved"], body["outcome"], body["error"]) == (False, "still_pending", error)
        assert await world.queued() == [(1, 1, error)]
        assert await world.stored() == (0, [])

    async def test_a_feed_deleted_while_mikan_is_asked_takes_its_queue_with_it(self, world):
        async def deletes_the_feed(_info_hash):
            async with world.sessions() as session, serialized(session):
                await session.execute(delete(RSSItem).where(RSSItem.id == 1))
                await session.commit()
            return _REF
        world.mikan(deletes_the_feed)
        body = (await world.retry()).json()
        assert (body["resolved"], body["outcome"]) == (False, "gone")
        assert await world.queued() == []
        assert await world.stored() == (0, [])

    async def test_a_torrent_that_cannot_be_stored_stays_queued(self, world, monkeypatch):
        monkeypatch.setattr(TorrentRepository, "create_or_ignore", AsyncMock(side_effect=RuntimeError("disk full")))
        world.mikan(_REF)
        body = (await world.retry()).json()
        error = "finalize_failed: RuntimeError: disk full"
        assert (body["resolved"], body["error"]) == (False, error)
        assert await world.queued() == [(1, 1, error)]
        assert await world.stored() == (0, [])

    async def test_a_torrent_its_rule_filters_out_is_not_reported_as_stored(self, world, db_session):
        """The bangumi's own filter decides the item: it leaves the queue,
        and no torrent was made."""
        await _queue(db_session, info_hash="b" * 40)
        world.mikan(_REF)
        assert (await world.retry()).json()["resolved"] is True
        async with serialized(db_session):
            (await db_session.scalars(select(Bangumi))).one().filter = "Show"
            await db_session.commit()

        body = (await world.retry("b" * 40)).json()

        assert (body["resolved"], body["outcome"]) == (False, "excluded_by_filter")
        assert body["error"]
        assert await world.queued() == []
        assert await world.stored() == (1, [_HASH])

    async def test_a_torrent_its_rule_excludes_is_not_reported_as_another_rules(self, world, db_session):
        """Another rule holds the same torrent; the show's own rule excludes it."""
        await _queue(db_session, info_hash="b" * 40)
        world.mikan(_REF)
        assert (await world.retry()).json()["resolved"] is True
        async with serialized(db_session):
            rule = (await db_session.scalars(select(Bangumi))).one()
            rule.filter = "Show"
            other = Bangumi(series_id=rule.series_id, group_name="other", mikan_subgroup_id=8)
            db_session.add(other)
            await db_session.flush()
            db_session.add(Torrent(bangumi_id=other.id, name="t", url="u", hash="b" * 40, pikpak_cloud_path="/x"))
            await db_session.commit()

        body = (await world.retry("b" * 40)).json()

        assert (body["resolved"], body["outcome"]) == (False, "excluded_by_filter")

    async def test_a_torrent_stored_now_is_reported_beside_an_older_row_of_no_rule(self, world, db_session):
        async with serialized(db_session):
            db_session.add(Torrent(name="t", url="u", hash=_HASH, pikpak_cloud_path="/x"))
            await db_session.commit()
        world.mikan(_REF)

        body = (await world.retry()).json()

        assert (body["resolved"], body["outcome"]) == (True, "stored")
        assert await world.stored() == (1, [_HASH, _HASH])

    async def test_two_retries_of_one_feed_at_once_both_resolve(self, world, db_session):
        await _queue(db_session, info_hash="b" * 40)
        asked, answer = asyncio.Event(), asyncio.Event()

        async def slow(_info_hash):
            asked.set()
            await answer.wait()
            return _REF

        world.mikan(slow)
        async with asyncio.timeout(10):
            first = asyncio.create_task(world.retry())
            await asked.wait()
            second = asyncio.create_task(world.retry("b" * 40))
            await asyncio.sleep(0.05)
            answer.set()
            outcomes = [(await reply).json()["outcome"] for reply in (first, second)]

        assert outcomes == ["stored", "stored"]
        assert await world.queued() == []

    async def test_a_retry_that_waits_for_another_keeps_no_database_connection(self, world, db_session):
        await _queue(db_session, info_hash="b" * 40)
        asked, answer = asyncio.Event(), asyncio.Event()

        async def slow(_info_hash):
            asked.set()
            await answer.wait()
            return _REF

        world.mikan(slow)
        async with asyncio.timeout(10), world.sessions() as session:
            first = asyncio.create_task(world.retry())
            await asked.wait()
            row = await PendingEnrichmentService(session).get("b" * 40)
            with checked_entry("pending: retry"):
                second = asyncio.create_task(
                    resolve_pending_row(session, QueuedRow.of(row), mikan_resolver=_resolver(_REF)))
            await asyncio.sleep(0.05)
            waits_connected = session.in_transaction()
            answer.set()
            assert (await first).json()["outcome"] == "stored"
            assert isinstance(await second, Resolved)
        assert not waits_connected

    async def test_a_torrent_the_new_rules_filter_excludes_is_held_for_review(self, world, monkeypatch):
        """The global filter, which a new rule takes, grew after it was queued."""
        monkeypatch.setattr(settings.rss_parser, "filter", ["Show"])
        world.mikan(_REF)

        body = (await world.retry()).json()

        assert (body["resolved"], body["outcome"]) == (True, "held_for_review")
        assert await world.queued() == []

    async def test_a_row_another_feed_queued_meanwhile_is_left_alone(self, world, db_session):
        async def replaced(_info_hash):
            async with serialized(db_session):
                await PendingEnrichmentService(db_session).remove(_HASH)
                await db_session.commit()
            await _queue(db_session, rss_id=2)
            return _REF

        world.mikan(replaced)
        body = (await world.retry()).json()
        assert (body["resolved"], body["outcome"]) == (False, "gone")
        assert body["error"]
        assert await world.queued() == [(2, 0, None)]
        assert await world.stored() == (0, [])

    async def test_a_row_removed_meanwhile_stores_nothing(self, world, db_session):
        async def removed(_info_hash):
            async with serialized(db_session):
                await PendingEnrichmentService(db_session).remove(_HASH)
                await db_session.commit()
            return _REF

        world.mikan(removed)
        body = (await world.retry()).json()
        assert (body["resolved"], body["outcome"]) == (False, "gone")
        assert body["error"]
        assert await world.stored() == (0, [])

    async def test_a_feed_being_refreshed_answers_busy_and_counts_nothing(self, world):
        resolver = world.mikan(_REF)
        refreshing = await shared_rss_locks().try_acquire(1)
        try:
            body = (await world.retry()).json()
        finally:
            refreshing.release()
        assert (body["resolved"], body["outcome"]) == (False, "busy")
        assert body["error"]
        resolver.resolve.assert_not_awaited()
        assert await world.queued() == [(1, 0, None)]
        assert (await world.retry()).json()["resolved"] is True

    @pytest.mark.parametrize("first", ["retry", "drain"])
    async def test_a_retry_and_the_scheduled_drain_at_once_store_one_torrent(self, world, first):
        asked, answer = asyncio.Event(), asyncio.Event()

        async def slow(_info_hash):
            asked.set()
            await answer.wait()
            return _REF

        async def drain(resolver):
            async with world.sessions() as session:
                with checked_entry("enrichment_retry"):
                    return await drain_pending(session, mikan_resolver=resolver)

        slow_resolver, late_resolver = _resolver(slow), _resolver(_REF)
        async with asyncio.timeout(10):
            if first == "retry":
                world.mikan(slow)
                retrying = asyncio.create_task(world.retry())
                await asked.wait()
                draining = asyncio.create_task(drain(late_resolver))
                await asyncio.sleep(0.05)
                answer.set()
                body = (await retrying).json()
                assert body["resolved"] is True
                assert _counted(await draining) == {"attempted": 1}
            else:
                draining = asyncio.create_task(drain(slow_resolver))
                await asked.wait()
                late_resolver = world.mikan(_REF)
                retrying = asyncio.create_task(world.retry())
                await asyncio.sleep(0.05)
                answer.set()
                body = (await retrying).json()
                assert (body["resolved"], body["outcome"]) == (False, "gone")
                assert _counted(await draining) == {"attempted": 1, "stored": 1}
        late_resolver.resolve.assert_not_awaited()
        assert await world.stored() == (1, [_HASH])
        assert await world.queued() == []


# ---------------------------------------------------------------------------
# POST /api/v1/pending-resolution/{info_hash}/resolve
# ---------------------------------------------------------------------------


class TestResolvePending:
    _URL = "https://mikanani.me/Home/Bangumi/3901#1243"
    _SEEN = {"rss_id": 3, "first_seen_at": "2026-12-01T00:00:00"}

    @pytest.mark.asyncio
    async def test_rejects_url_missing_subgroup(self, client: TestClient) -> None:
        resp = client.post(
            "/api/v1/pending-resolution/h1/resolve",
            json={
                "mikan_bangumi_url": "https://mikanani.me/Home/Bangumi/3901",
                "title": "Test Anime",
            },
        )
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_rejects_empty_title(self, client: TestClient) -> None:
        resp = client.post(
            "/api/v1/pending-resolution/h1/resolve",
            json={"mikan_bangumi_url": self._URL, "title": "   "},
        )
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_returns_404_when_pending_missing(self, client: TestClient) -> None:
        with patch(
            "module.api.v1.pending_resolution.resolve_with_mikan_url",
            AsyncMock(return_value=None),
        ):
            resp = client.post(
                "/api/v1/pending-resolution/h1/resolve",
                json={"mikan_bangumi_url": self._URL, "title": "Test Anime", **self._SEEN},
            )
        assert resp.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.parametrize("short_circuited", [True, False])
    async def test_returns_the_card_the_service_resolved(self, client: TestClient, short_circuited: bool) -> None:
        resolve = AsyncMock(return_value=ResolvedPending(42, self._URL, short_circuited, StoreOutcome.STORED))
        with patch("module.api.v1.pending_resolution.resolve_with_mikan_url", resolve):
            resp = client.post(
                "/api/v1/pending-resolution/h1/resolve",
                json={"mikan_bangumi_url": self._URL, "title": " Test Anime ", "season": 2, **self._SEEN},
            )

        assert resp.status_code == 200
        assert resp.json() == {
            "info_hash": "h1", "bangumi_id": 42, "mikan_bangumi_url": self._URL,
            "short_circuited": short_circuited, "outcome": "stored",
        }
        assert resolve.await_args.args[1:] == ("h1", self._URL, "Test Anime", 2)
        assert resolve.await_args.kwargs == {"expect_rss_id": 3, "expect_first_seen_at": "2026-12-01T00:00:00"}

    @pytest.mark.asyncio
    async def test_a_resolve_without_the_row_it_saw_is_asked_to_reload(self, client: TestClient) -> None:
        """Round 4 (G8): a page loaded before the WebUI sent the queued row
        it shows cannot apply its choice to another feed's row."""
        resolve = AsyncMock()
        with patch("module.api.v1.pending_resolution.resolve_with_mikan_url", resolve):
            resp = client.post(
                "/api/v1/pending-resolution/h1/resolve",
                json={"mikan_bangumi_url": self._URL, "title": "Test Anime"},
            )
        assert resp.status_code == 409
        resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_another_queued_row_under_the_hash_answers_409(self, client: TestClient) -> None:
        seen = "2024-01-01T00:00:00+00:00"
        resolve = AsyncMock(return_value=PendingChanged(2, "2024-02-01T00:00:00+00:00"))
        with patch("module.api.v1.pending_resolution.resolve_with_mikan_url", resolve):
            resp = client.post(
                "/api/v1/pending-resolution/h1/resolve",
                json={"mikan_bangumi_url": self._URL, "title": "Test Anime", "rss_id": 1, "first_seen_at": seen},
            )

        assert resp.status_code == 409
        assert resolve.await_args.kwargs == {"expect_rss_id": 1, "expect_first_seen_at": seen}
