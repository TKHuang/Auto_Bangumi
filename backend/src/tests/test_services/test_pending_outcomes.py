"""What storing a torrent of the pending queue came to: one answer for the
page's Retry, the scheduled retry and the owner's own resolve, and the card
it makes. Real route, real job and real SQLite; only Mikan is faked."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from module.concurrency.mutation import checked_entry, serialized
from module.concurrency.rss_lock import shared_rss_locks
from module.conf import settings
from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.mikan.parser import MikanRef, build_canonical_bangumi_url
from module.repositories.mikan_ref import MikanEpisodeRefRepository
from module.repositories.torrent import TorrentRepository
from module.scheduler.jobs.enrichment_retry import drain_pending
from module.services.pending_enrichment import PendingEnrichmentService
from module.services.pipeline.rss_pipeline import RssPipeline

HASH = "a" * 40
SHOW, GROUP = 99, 7
NAME = "[ANi] 幼女战记 - 02 [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]"
REF = MikanRef(mikan_bangumi_id=SHOW, mikan_subgroup_id=GROUP, canonical_title="幼女战记", poster_url=None)
FEED = "https://mikanani.me/RSS/MyBangumi?token=t"

#: What the owner did to the show's card before: (its columns, the state of
#: its row of this torrent), and the one true answer.
CASES = {
    "stored": ({}, None),
    "held_for_review": ({"pending_review": True}, None),
    "excluded_by_filter": ({"filter": "1080"}, None),
    "rule_disabled": ({"deleted": True}, None),
    "deselected": ({}, TorrentState.EXCLUDED),
}


def _mikan(answer):
    """A resolver that answers ``answer``, or awaits it."""

    async def resolve(info_hash):
        return await answer(info_hash) if callable(answer) else answer

    return SimpleNamespace(resolve=resolve)


class World:
    def __init__(self, sessions, http, monkeypatch):
        self.sessions = sessions
        self.http = http
        self.monkeypatch = monkeypatch

    async def card(self, columns, row_state=None):
        async with self.sessions() as session, serialized(session):
            session.add(Series(id=1, mikan_bangumi_id=SHOW, canonical_title="幼女战记",
                               normalized_title="幼女战记", season=1, root_path="/b/幼女战记"))
            await session.flush()
            session.add(Bangumi(id=1, series_id=1, mikan_subgroup_id=GROUP, rss_id=1, rss_link="",
                                **{"group_name": "ANi", "filter": "", **columns}))
            await session.flush()
            if row_state is not None:
                session.add(Torrent(bangumi_id=1, rss_id=1, name=NAME, url="u", hash=HASH,
                                    state=row_state, downloaded=True))
            await session.commit()

    async def queue(self, name=NAME, info_hash=HASH):
        async with self.sessions() as session, serialized(session):
            await PendingEnrichmentService(session).enqueue(
                info_hash=info_hash, raw_name=name, homepage=None, url="magnet:?xt=urn:btih:" + info_hash,
                rss_id=1, published_at=None)
            await session.commit()

    async def retry(self, answer=REF):
        @asynccontextmanager
        async def opened(_session):
            yield _mikan(answer)

        self.monkeypatch.setattr("module.api.v1.pending_resolution.open_mikan_resolver", opened)
        with checked_entry("pending: retry"):
            reply = await self.http.post(f"/api/v1/pending-resolution/{HASH}/retry")
        assert reply.status_code == 200, reply.text
        return reply.json()

    async def drain(self, answer=REF):
        async with self.sessions() as session:
            with checked_entry("enrichment_retry"):
                return await drain_pending(session, mikan_resolver=_mikan(answer))

    async def resolve(self, mikan_id=SHOW, subgroup=GROUP, title="幼女战记"):
        """The owner names the show on the page."""
        listed = (await self.http.get("/api/v1/pending-resolution/")).json()["items"][0]
        with checked_entry("pending: resolve"):
            reply = await self.http.post(f"/api/v1/pending-resolution/{HASH}/resolve", json={
                "mikan_bangumi_url": build_canonical_bangumi_url(mikan_id, subgroup), "title": title,
                "season": 1, "rss_id": listed["rss_id"], "first_seen_at": listed["first_seen_at"]})
        assert reply.status_code == 200, reply.text
        return reply.json()

    async def refresh(self, answer=None, name=NAME):
        """The scheduled refresh reads the torrent from the feed."""
        from module.services.pipeline.rss_pipeline import feed_item

        async with self.sessions() as session:
            pipeline = RssPipeline(session, lock_registry=shared_rss_locks(), mikan_resolver=_mikan(answer))
            item = feed_item(info_hash=HASH, raw_name=name, homepage=None, url="magnet:?xt=urn:btih:" + HASH,
                             rss_id=1, rss_link=FEED)
            with checked_entry("rss_refresh"):
                return await pipeline.run_for_feed(1, [item])

    async def queued(self):
        async with self.sessions() as session:
            return [row.info_hash for row in await PendingEnrichmentService(session).list_pending()]

    async def cards(self):
        async with self.sessions() as session:
            return list(await session.scalars(select(Bangumi).order_by(Bangumi.id)))

    async def sendable(self):
        """What the next refresh sends to the downloader."""
        async with self.sessions() as session:
            return [torrent.hash for torrent in await TorrentRepository(session).get_sendable()]


@pytest.fixture
async def world(db_session, monkeypatch):
    from module.api.middleware.auth import get_current_user
    from module.api.v1.pending_resolution import router
    from module.database.engine import get_db_session

    db_session.add(RSSItem(id=1, name="my", url=FEED, aggregate=True, parser="mikan"))
    await db_session.commit()
    # As the app's own sessions are (database/engine.py).
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False, autoflush=False)

    async def own_session():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: "user"
    app.dependency_overrides[get_db_session] = own_session
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.invalid") as http:
        yield World(sessions, http, monkeypatch)


# ------------------------------------------------------------ the one answer


@pytest.mark.parametrize("outcome", CASES)
async def test_a_retry_says_what_became_of_the_torrent(world, outcome):
    await world.card(*CASES[outcome])
    await world.queue()

    body = await world.retry()

    assert body["outcome"] == outcome
    assert body["resolved"] is (outcome in ("stored", "held_for_review"))
    assert bool(body["error"]) is (outcome != "stored")
    assert await world.queued() == []
    assert await world.sendable() == ([HASH] if outcome == "stored" else [])


@pytest.mark.parametrize("outcome", CASES)
async def test_the_scheduled_retry_counts_what_became_of_the_torrent(world, outcome):
    await world.card(*CASES[outcome])
    await world.queue()

    summary = await world.drain()

    assert {name: n for name, n in summary.items() if n} == {"attempted": 1, outcome: 1}
    assert await world.queued() == []
    assert await world.sendable() == ([HASH] if outcome == "stored" else [])


@pytest.mark.parametrize("outcome", ["stored", "held_for_review", "excluded_by_filter", "deselected"])
async def test_the_owners_own_resolve_says_what_became_of_the_torrent(world, outcome):
    await world.card(*CASES[outcome])
    await world.queue()

    body = await world.resolve()

    assert (body["bangumi_id"], body["outcome"]) == (1, outcome)
    assert await world.queued() == []
    assert await world.sendable() == ([HASH] if outcome == "stored" else [])


async def test_a_resolve_of_a_disabled_show_turns_it_on_and_stores_the_torrent(world):
    """An explicit subscribe: the tombstone comes back, so nothing is disabled."""
    await world.card({"deleted": True})
    await world.queue()

    assert (await world.resolve())["outcome"] == "stored"
    assert await world.sendable() == [HASH]


@pytest.mark.parametrize("way", ["retry", "drain"])
async def test_a_card_that_is_not_active_is_a_disabled_rule(world, way):
    await world.card({"active": False})
    await world.queue()

    if way == "retry":
        assert (await world.retry())["outcome"] == "rule_disabled"
    else:
        assert (await world.drain())["rule_disabled"] == 1
    assert await world.sendable() == []


@pytest.mark.parametrize("way", ["retry", "drain"])
async def test_a_new_show_the_global_filter_matches_is_held_for_review(world, way, monkeypatch):
    """The filter grew after the torrent was queued: the queue does with it
    what the feed does, instead of a card in use that never downloads it."""
    monkeypatch.setattr(settings.rss_parser, "filter", ["CHT"])
    await world.queue()

    if way == "retry":
        assert (await world.retry())["outcome"] == "held_for_review"
    else:
        assert (await world.drain())["held_for_review"] == 1
    (card,) = await world.cards()
    assert (card.pending_review, card.global_filter_matches) == (True, "CHT")


async def test_the_answer_reads_the_card_as_it_is_in_its_turn(world):
    """The owner disables the show while Mikan answers for the second row of
    one drain, whose session already read the card for the first."""
    await world.card({})
    await world.queue()
    await world.queue(name=NAME.replace("02", "03"), info_hash="b" * 40)

    async def answer(info_hash):
        if info_hash != HASH:
            async with world.sessions() as owner, serialized(owner):
                await owner.execute(update(Bangumi).values(pending_review=True))
                await owner.commit()
        return REF

    async with world.sessions() as session:
        read_before = await session.get(Bangumi, 1)
        with checked_entry("enrichment_retry"):
            summary = await drain_pending(session, mikan_resolver=_mikan(answer))

    assert read_before.id == 1
    assert (summary["stored"], summary["held_for_review"]) == (1, 1)


# --------------------------------------------- one builder for feed and queue


@pytest.mark.parametrize("way", ["retry", "drain", "resolve"])
async def test_a_card_made_from_the_queue_is_the_one_the_feed_makes(world, db_session, way):
    def facts(card):
        return card.group_name, card.subtitle, card.dpi, card.source, card.filter, card.rss_link, card.rss_id

    await world.queue()
    await getattr(world, way)()
    (from_queue,) = await world.cards()
    async with serialized(db_session):
        for table in (Torrent, Bangumi, Series):
            await db_session.execute(table.__table__.delete())
        await db_session.commit()
    await world.refresh(REF)
    (from_feed,) = await world.cards()

    assert facts(from_queue) == facts(from_feed)
    assert facts(from_queue)[:4] == ("ANi", "CHT", "1080P", "WEB-DL")


# ---------------------------------- the owner named the show: it stays named


async def test_a_torrent_the_owner_resolved_is_not_queued_again(world):
    """Mikan has no page for it, so the next refresh gets no answer either."""
    await world.queue()
    await world.resolve()

    result = await world.refresh(None)

    assert (result.items_enqueued, result.items_resolved) == (0, 1)
    assert await world.queued() == []
    assert len(await world.cards()) == 1


@pytest.mark.parametrize("late", [None, MikanRef(5, 6, "Another show")], ids=["no_answer", "another_show"])
async def test_a_refresh_that_asked_mikan_before_the_owner_resolved_keeps_the_owners_show(world, late):
    await world.queue()
    asked, answered = asyncio.Event(), asyncio.Event()

    async def slow(_info_hash):
        asked.set()
        await answered.wait()
        return late

    async with asyncio.timeout(10):
        refreshing = asyncio.create_task(world.refresh(slow))
        await asked.wait()
        resolved = await world.resolve()
        answered.set()
        await refreshing

    assert await world.queued() == []
    assert [card.id for card in await world.cards()] == [resolved["bangumi_id"]]


@pytest.mark.parametrize("status", ["failed", "non_mikan", "ok"])
async def test_what_mikan_answers_late_never_replaces_the_show_the_owner_named(db_session, status):
    repo = MikanEpisodeRefRepository(db_session)
    await repo.upsert(HASH, "failed", last_error="503")
    await repo.upsert(HASH, "owner", mikan_bangumi_id=SHOW, mikan_subgroup_id=GROUP, canonical_title="Show")

    await repo.upsert(HASH, status, mikan_bangumi_id=5, mikan_subgroup_id=6, canonical_title="Another")

    named = await repo.get(HASH)
    assert (named.parse_status, named.mikan_bangumi_id, named.mikan_subgroup_id) == ("owner", SHOW, GROUP)
    assert await repo.last_success_at() is None, "the owner's word says nothing about Mikan's health"


async def test_a_resolve_that_cannot_store_the_torrent_changes_nothing(world, monkeypatch):
    await world.queue()

    async def full(*_args):
        raise RuntimeError("disk full")

    monkeypatch.setattr(TorrentRepository, "create_or_ignore", full)
    with pytest.raises(RuntimeError, match="disk full"):
        await world.resolve()

    assert await world.queued() == [HASH]
    assert await world.cards() == []
