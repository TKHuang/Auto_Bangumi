"""A subscribe or unsubscribe on Mikan is decided first and finished
whatever happens to the request: after a crash at any step or an answer that
got lost, Mikan and the cards agree within two ticks, or the page lists what
is still open. No command runs under another login, on a card the owner did
not see, or after a newer opposite one (``services/subscription.py``)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Awaitable, Callable, Optional
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from module.concurrency.mutation import checked_entry
from module.conf.log import mask_secrets
from module.domain.models.bangumi import Bangumi
from module.domain.models.base import Base
from module.domain.models.owed import MikanCommand
from module.domain.models.torrent import Torrent
from module.mikan.session_store import MikanSessionStore
from module.services import mikan_account, subscription
from module.services.bangumi_merge import undo_and_commit
from module.services.mikan_errors import ServiceError
from tests.fake_mikan import FakeMikan
from tests.fake_qbittorrent import holds
from tests.shown_helpers import mikan_shown, unsub_shown
from tests.test_services.test_subscription import MY_BANGUMI, _feed, _rule
from tests.test_services.test_wave3_round2 import (
    _listed_of_identity,
    _merged_disabled_loser_and_buried_card,
)

pytestmark = pytest.mark.asyncio

SHOW, ANI, KIRARA = 4031, 583, 615
OTHER_SHOW = (1, 1)
POSTS = ("/Home/SubscribeBangumi", "/Home/UnsubscribeBangumi")


class Crash(BaseException):
    """The process dies here."""


class World:
    """AutoBangumi on one database file and one session file, over one
    Mikan. ``step`` counts what an outsider can see happen (a commit, a
    request Mikan handled); the process dies after the ``dies_after``th."""

    def __init__(self, tmp_path, engine) -> None:
        self.site = FakeMikan()
        self.engine = engine
        self.path = tmp_path / "mikan_session.enc"
        self.steps = 0
        self.dies_after: Optional[int] = None
        self.on_answer: Optional[Callable[[httpx.Request], Awaitable[None]]] = None
        self.headers: dict[str, str] = {}
        self.delays_posts = False
        self.in_transit: list[httpx.Request] = []
        """The changes AutoBangumi gave up waiting for and Mikan has not got
        yet, oldest first (``delays_posts``)."""
        self.start()

    def start(self) -> None:
        """A new process: nothing in memory is left of the last one."""
        self.account = self.site.client(self.path)
        self.account._transport = httpx.MockTransport(self._handle)
        self.dies_after = None

    def _step(self) -> None:
        self.steps += 1
        if self.steps == self.dies_after:
            raise Crash

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.delays_posts and request.url.path in POSTS:
            self.in_transit.append(request)
            raise httpx.ReadTimeout("timed out")
        answer = await self.site.handle(request)
        answer.headers.update(self.headers)
        self._step()
        if self.on_answer is not None and request.url.path in POSTS:
            await self.on_answer(request)
        return answer

    async def arrive(self, index: int = 0) -> None:
        """Mikan gets a delayed change now and does it."""
        assert (await self.site.handle(self.in_transit.pop(index))).json() == {"success": True}

    def session(self) -> AsyncSession:
        world = self

        class Counted(AsyncSession):
            async def commit(self) -> None:
                await super().commit()
                world._step()

        return Counted(self.engine, expire_on_commit=False)

    async def log_in(self, username: str = "owner") -> None:
        self.site.username = username
        self.site.subscriptions.setdefault(OTHER_SHOW, 0)
        await self.account.login(username, self.site.password)

    async def tick(self, times: int = 1) -> None:
        for _ in range(times):
            async with self.session() as session:
                with checked_entry("job mikan_commands"):
                    await subscription.finish_commands(session, self.account)

    @staticmethod
    def at(**time):
        """That much time later."""
        now = subscription._now
        return patch.object(subscription, "_now", lambda: now() + timedelta(**time))

    async def later(self, **time) -> None:
        """A tick after that much time."""
        with self.at(**time):
            await self.tick()

    async def open(self) -> list[dict]:
        async with self.session() as session:
            return (await mikan_account.account_status(session, self.account))["open_commands"]

    async def cards(self) -> dict[int, tuple]:
        """Each card as the owner finds it: off, hidden, fed by a feed, how
        many downloads."""
        async with self.session() as session:
            found = {}
            for row in (await session.execute(select(Bangumi).order_by(Bangumi.id))).scalars():
                torrents = (await session.execute(select(Torrent.id).where(Torrent.bangumi_id == row.id))).all()
                found[row.id] = (row.deleted, not row.active, row.rss_id is not None, len(torrents))
            return found

    def mikan(self) -> set:
        return set(self.site.subscriptions) - {OTHER_SHOW}


ON = (False, False, True, 1)
KEPT = (True, False, False, 1)
BURIED = (True, True, True, 0)
"""A buried card still names its feed; the refresh respects the tombstone."""


@pytest.fixture
async def world(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    downloader = AsyncMock()
    holds(downloader)
    with patch("module.services.rss_feeds.create_downloader", return_value=downloader):
        made = World(tmp_path, engine)
        await made.log_in()
        async with made.session() as session:
            await _feed(session, 1, MY_BANGUMI, aggregate=True)
            await _rule(session, 10, rss_id=1, subgroup=ANI, hashes=("a" * 40,))
            await _rule(session, 11, rss_id=1, subgroup=KIRARA, hashes=("b" * 40,), series_id=10)
        yield made
    await engine.dispose()


# ----------------------------------------------------------- what the owner does


async def subscribe(world: World, subgroup: Optional[int] = ANI):
    async with world.session() as session:
        with checked_entry("api: subscribe"):
            return await subscription.mikan_subscribe(
                session, world.account, mikan_bangumi_id=SHOW, subgroup_id=subgroup, language=0,
                trigger_refresh=False)


async def unsubscribe(world: World, subgroup: Optional[int] = ANI, *, keep: bool):
    async with world.session() as session:
        shown = await mikan_shown(session, SHOW, subgroup)
        with checked_entry("api: unsubscribe"):
            return await subscription.mikan_unsubscribe(
                session, world.account, mikan_bangumi_id=SHOW, subgroup_id=subgroup, keep_bangumi=keep,
                shown=shown)


async def unsubscribe_card(world: World, card: int = 10, *, keep: bool):
    async with world.session() as session:
        shown = await unsub_shown(session, card)
        with checked_entry("api: unsubscribe"):
            return await subscription.unsubscribe_card(
                session, world.account, card, keep_bangumi=keep, shown=shown)


@dataclass(frozen=True)
class Choice:
    """One thing the owner asks, from ``before`` to ``after``: what Mikan
    subscribes and the cards 10 and 11."""

    ask: Callable[[World], Awaitable[dict]]
    before: tuple[set, dict]
    after: tuple[set, dict]
    older: Callable[[World], Awaitable[dict]]
    """The opposite choice, which changes nothing at ``before``."""


BOTH_ON = ({(SHOW, ANI), (SHOW, KIRARA)}, {10: ON, 11: ON})
WHOLE_SHOW = ({(SHOW, None)}, {10: ON, 11: ON})
CHOICES = {
    "subscribe a kept card's show": Choice(
        subscribe, ({(SHOW, KIRARA)}, {10: KEPT, 11: ON}), BOTH_ON,
        lambda w: unsubscribe(w, keep=True)),
    "subscribe a dropped card's show": Choice(
        subscribe, ({(SHOW, KIRARA)}, {10: (True, True, True, 0), 11: ON}),
        (BOTH_ON[0], {10: (False, False, True, 0), 11: ON}),
        lambda w: unsubscribe(w, keep=True)),
    "unsubscribe a card, keep it": Choice(
        lambda w: unsubscribe_card(w, keep=True), BOTH_ON, ({(SHOW, KIRARA)}, {10: KEPT, 11: ON}),
        subscribe),
    "unsubscribe a card, drop it": Choice(
        lambda w: unsubscribe_card(w, keep=False), BOTH_ON, ({(SHOW, KIRARA)}, {10: BURIED, 11: ON}),
        subscribe),
    "unsubscribe on the Mikan page, keep": Choice(
        lambda w: unsubscribe(w, keep=True), BOTH_ON, ({(SHOW, KIRARA)}, {10: KEPT, 11: ON}),
        subscribe),
    "unsubscribe on the Mikan page, drop": Choice(
        lambda w: unsubscribe(w, keep=False), BOTH_ON, ({(SHOW, KIRARA)}, {10: BURIED, 11: ON}),
        subscribe),
    "unsubscribe the whole show, keep": Choice(
        lambda w: unsubscribe(w, None, keep=True), WHOLE_SHOW, (set(), {10: KEPT, 11: KEPT}),
        lambda w: subscribe(w, None)),
    "unsubscribe the whole show, drop": Choice(
        lambda w: unsubscribe(w, None, keep=False), WHOLE_SHOW, (set(), {10: BURIED, 11: BURIED}),
        lambda w: subscribe(w, None)),
}


@pytest.fixture(params=list(CHOICES.values()), ids=list(CHOICES))
def choice(request) -> Choice:
    return request.param


async def set_up(world: World, state: tuple[set, dict]) -> None:
    subscribed, cards = state
    world.site.subscriptions = {OTHER_SHOW: 0, **dict.fromkeys(subscribed, 0)}
    async with world.session() as session:
        for card, (off, hidden, fed, downloads) in cards.items():
            row = await session.get_one(Bangumi, card)
            row.deleted, row.active, row.rss_id = off, not hidden, 1 if fed else None
            if not downloads:
                await session.execute(Torrent.__table__.delete().where(Torrent.bangumi_id == card))
        await session.commit()


async def now(world: World) -> tuple[set, dict]:
    return world.mikan(), await world.cards()


# ------------------------------------------------------- C7: a crash at any step


async def test_a_crash_after_any_step_ends_with_mikan_and_the_cards_agreeing(world, choice):
    await set_up(world, choice.before)
    died_with_mikan_done = 0
    for step in range(1, 100):
        world.steps, world.dies_after = 0, step
        try:
            await choice.ask(world)
        except Crash:
            pass
        else:
            break
        mikan_did_it = world.mikan() == choice.after[0]
        died_with_mikan_done += mikan_did_it
        world.start()
        await world.tick(2)

        if mikan_did_it:
            assert await now(world) == choice.after, f"died after step {step}"
            assert await world.open() == []
        else:
            assert await now(world) == choice.before, f"died after step {step}"
            await world.later(minutes=6)
            assert await now(world) == choice.before
            assert await world.open() == [], f"died after step {step}"
        await set_up(world, choice.before)
    assert died_with_mikan_done >= 2, "the crash right after Mikan did it was tried"
    assert await now(world) == choice.after
    assert await world.open() == []


async def test_a_tick_that_dies_at_any_step_is_finished_by_the_next(world, choice):
    await set_up(world, choice.before)
    for step in range(1, 100):
        world.on_answer = _lost
        with pytest.raises(ServiceError):
            await choice.ask(world)
        world.on_answer = None
        world.steps, world.dies_after = 0, step
        died = False
        try:
            await world.tick()
        except Crash:
            died = True
        world.start()
        await world.tick()

        assert await now(world) == choice.after, f"died after step {step}"
        assert await world.open() == []
        if not died:
            break
        await set_up(world, choice.before)
    assert step > 3


# ---------------------------------------------------- C7, C8: an answer that is lost


async def _lost(_request) -> None:
    raise httpx.ReadTimeout("timed out")


async def test_a_lost_answer_is_shown_as_unknown_and_finished_on_a_tick(world, choice):
    await set_up(world, choice.before)
    world.on_answer = _lost

    with pytest.raises(ServiceError) as answer:
        await choice.ask(world)

    assert answer.value.status_code == 502 and answer.value.data["remote_state"] == "unknown"
    assert "Nothing was changed" not in answer.value.msg_en
    assert world.mikan() == choice.after[0] and await world.cards() == choice.before[1]
    (still_open,) = await world.open()
    assert still_open["mikan_bangumi_id"] == SHOW and still_open["finishes_itself"] is True
    await world.tick()
    assert await now(world) == choice.after
    assert await world.open() == []


async def test_a_change_mikan_never_got_waits_five_minutes_and_changes_nothing(world, choice):
    await set_up(world, choice.before)
    world.site.on_post = lambda: world.site._maybe_fail("timeout")

    with pytest.raises(ServiceError) as answer:
        await choice.ask(world)

    assert answer.value.data["remote_state"] == "unknown"
    await world.tick(2)
    await world.later(minutes=4, seconds=50)
    assert len(await world.open()) == 1, "Mikan may still be working on it"
    await world.later(minutes=6)
    assert await world.open() == []
    assert await now(world) == choice.before


async def test_a_change_mikan_surely_never_got_leaves_nothing_open(world):
    """The login ran out and Mikan refuses the saved password: the change
    was not made, and the page may say so."""
    world.site.expire_sessions()
    world.site.password = "changed-on-mikan"
    world.site.subscriptions = {(SHOW, ANI): 0}

    with pytest.raises(ServiceError) as answer:
        await unsubscribe_card(world, keep=False)

    assert (answer.value.status_code, answer.value.error_code) == (409, "mikan_auth_failed")
    assert "remote_state" not in answer.value.data
    assert await world.open() == [] and (await world.cards())[10] == ON


async def test_a_retry_mikan_refuses_keeps_the_first_try_open(world):
    """The first answer was lost, and the retry never reached Mikan: whether
    Mikan did the first is still unknown."""
    await set_up(world, BOTH_ON)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, keep=False)
    world.on_answer = None
    world.site.expire_sessions()
    password, world.site.password = world.site.password, "changed-on-mikan"

    with pytest.raises(ServiceError) as retry:
        await unsubscribe_card(world, keep=False)

    assert retry.value.error_code == "mikan_auth_failed" and retry.value.data["remote_state"] == "unknown"
    assert "earlier change" in retry.value.msg_en
    (still_open,) = await world.open()
    assert still_open["finishes_itself"] is False, "Mikan refuses the login it needs"
    world.site.password = password
    session = world.account._store.load()
    session.auth_failed = False
    world.account._store.save(session)
    await world.tick()
    assert (await world.cards())[10] == BURIED


# ------------------------------------------- C7: several requests of one show


class Gate:
    """Mikan does a change and holds its answer until ``open``."""

    def __init__(self, world: World, *paths: str) -> None:
        self.reached, self.open = asyncio.Event(), asyncio.Event()
        self.paths = paths
        world.on_answer = self

    async def __call__(self, request) -> None:
        if request.url.path in self.paths and not self.reached.is_set():
            self.reached.set()
            await asyncio.wait_for(self.open.wait(), 5)


async def test_two_subgroups_subscribed_at_once_both_come_back(world):
    await set_up(world, (set(), {10: KEPT, 11: KEPT}))
    gate = Gate(world, POSTS[0])

    first = asyncio.create_task(subscribe(world, ANI))
    await gate.reached.wait()
    second = asyncio.create_task(subscribe(world, KIRARA))
    await asyncio.sleep(0.05)
    gate.open.set()
    answers = await asyncio.gather(first, second)

    assert [a["remote"] for a in answers] == ["subscribed", "subscribed"]
    assert await now(world) == BOTH_ON


async def test_two_new_subgroups_never_fight_over_one_disabled_card(world):
    """A subscribe of a subgroup without a card takes over a disabled card of
    the show. The second one finds it taken: its card is built by the
    refresh, and no other card is turned on for it."""
    await set_up(world, (set(), {10: BURIED, 11: KEPT}))
    gate = Gate(world, POSTS[0])
    first = asyncio.create_task(subscribe(world, 701))
    await gate.reached.wait()
    second = asyncio.create_task(subscribe(world, 702))
    await asyncio.sleep(0.05)
    gate.open.set()

    assert [a["remote"] for a in await asyncio.gather(first, second)] == ["subscribed", "subscribed"]
    async with world.session() as session:
        rows = (await session.execute(select(Bangumi).order_by(Bangumi.id))).scalars().all()
        assert [(row.id, row.mikan_subgroup_id) for row in rows if not row.deleted] == [(11, 701)]
        assert {row.mikan_subgroup_id for row in rows if row.deleted} == {ANI, KIRARA}
    assert await world.open() == []


async def test_two_subgroups_asked_at_once_are_both_finished_after_a_crash(world):
    await set_up(world, (set(), {10: KEPT, 11: KEPT}))
    world.on_answer = _lost
    for subgroup in (ANI, KIRARA):
        with pytest.raises(ServiceError):
            await subscribe(world, subgroup)
    assert [c["subgroup_id"] for c in await world.open()] == [ANI, KIRARA]

    world.start()
    await world.tick()

    assert await now(world) == BOTH_ON


async def test_an_older_subscribe_never_runs_after_a_newer_unsubscribe(world):
    """Mikan did the subscribe, the process died, and the owner unsubscribed
    the show before any tick."""
    await set_up(world, ({(SHOW, KIRARA)}, {10: KEPT, 11: ON}))
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await subscribe(world)
    world.start()
    world.on_answer = None

    await unsubscribe(world, keep=True)
    await world.tick(2)

    assert await now(world) == ({(SHOW, KIRARA)}, {10: KEPT, 11: ON})
    assert [c["wanted"] for c in await world.open()] == ["unsubscribed"], "nobody knows the subscribe is done"
    await world.later(minutes=6)
    assert await now(world) == ({(SHOW, KIRARA)}, {10: KEPT, 11: ON})
    assert await world.open() == []


async def test_the_newer_choice_is_asked_again_when_mikan_did_only_the_older_one(world):
    """Mikan did the subscribe, whose answer was lost, and never got the
    unsubscribe that took its place."""
    before = ({(SHOW, KIRARA)}, {10: KEPT, 11: ON})
    await set_up(world, before)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await subscribe(world)
    world.on_answer = None
    world.site.on_post = lambda: world.site._maybe_fail("timeout")
    with pytest.raises(ServiceError):
        await unsubscribe(world, keep=True)

    await world.tick(2)
    assert [(c["subgroup_id"], c["wanted"], c["asks_again"]) for c in await world.open()] == [
        (ANI, "unsubscribed", True)]
    await world.later(minutes=7)
    assert len(await world.open()) == 1, "Mikan did not get it this time either"
    world.site.on_post = None
    await world.later(minutes=14)

    assert await world.open() == []
    assert await now(world) == before


async def test_a_newer_opposite_choice_wins_while_mikan_answers_the_older(world):
    await set_up(world, BOTH_ON)
    gate = Gate(world, POSTS[1])
    older = asyncio.create_task(unsubscribe_card(world, keep=False))
    await gate.reached.wait()
    newer = asyncio.create_task(subscribe(world))
    await asyncio.sleep(0.05)
    gate.open.set()

    with pytest.raises(ServiceError) as answer:
        await older
    assert (answer.value.error_code, answer.value.data) == ("superseded", {"remote": "unsubscribed"})
    assert (await newer)["remote"] == "subscribed"
    assert await now(world) == BOTH_ON
    assert await world.open() == []


async def test_a_choice_for_the_whole_show_replaces_those_of_its_subgroups(world):
    await set_up(world, BOTH_ON)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe(world, ANI, keep=True)
    with pytest.raises(ServiceError):
        await subscribe(world, None)
    assert [(c["subgroup_id"], c["wanted"]) for c in await world.open()] == [(None, "subscribed")]
    with pytest.raises(ServiceError):
        await unsubscribe(world, KIRARA, keep=True)
    assert [(c["subgroup_id"], c["wanted"]) for c in await world.open()] == [(KIRARA, "unsubscribed")]


async def test_a_tick_leaves_a_change_whose_request_still_runs_to_it(world):
    await set_up(world, BOTH_ON)
    gate = Gate(world, POSTS[1])
    asking = asyncio.create_task(unsubscribe_card(world, keep=True))
    await gate.reached.wait()
    asked = len(world.site.calls)
    await world.later(minutes=6)
    assert len(world.site.calls) == asked and (await world.cards())[10] == ON
    gate.open.set()
    assert (await asking)["kept_bangumi_ids"] == [10]


# ---------------------------------------- an older request that arrives late


async def lost_on_the_way(world: World, ask: Callable[[World], Awaitable[dict]]) -> None:
    """The owner asks, and AutoBangumi gives up waiting before Mikan got it."""
    world.delays_posts = True
    with pytest.raises(ServiceError) as answer:
        await ask(world)
    assert answer.value.data["remote_state"] == "unknown"
    world.delays_posts = False


async def test_a_late_older_request_never_undoes_the_newer_choice(world, choice):
    """The first request was under way when the owner chose again; Mikan does
    it after the newer one succeeded (Review2Gpt 5)."""
    await set_up(world, choice.before)
    await lost_on_the_way(world, choice.older)
    await choice.ask(world)
    await world.arrive()
    world.start()

    await world.tick(2)
    assert len(await world.open()) == 1, "Mikan has the older choice, and the page says it is not finished"
    await world.later(minutes=6)

    assert await now(world) == choice.after
    assert await world.open() == []


async def test_the_page_says_a_newer_choice_holds_here_and_mikan_is_checked_once_more(world, choice):
    await set_up(world, choice.before)
    await lost_on_the_way(world, choice.older)
    (waits,) = await world.open()
    assert (waits["in_force_here"], waits["asks_again"]) == (False, False)

    await choice.ask(world)

    assert await now(world) == choice.after
    (still_open,) = await world.open()
    assert still_open["wanted"] != waits["wanted"]
    assert (still_open["in_force_here"], still_open["asks_again"], still_open["finishes_itself"]) == (True, True, True)
    await world.later(minutes=5, seconds=50)
    assert len(await world.open()) == 1, "the older one may still arrive"
    posts = [path for method, path in world.site.calls if path in POSTS]
    await world.later(minutes=6)
    assert await world.open() == [], "it never did"
    assert await now(world) == choice.after
    assert [path for method, path in world.site.calls if path in POSTS] == posts, "Mikan had it: not asked again"


@pytest.mark.parametrize("arrives", ["while AutoBangumi is down", "between two ticks", "never"])
async def test_a_crash_after_any_step_with_an_older_request_under_way(world, choice, arrives):
    recorded_deaths = 0
    for step in range(1, 100):
        world.start()
        world.in_transit.clear()
        async with world.session() as session:
            await session.execute(MikanCommand.__table__.delete())
            await session.commit()
        await set_up(world, choice.before)
        await lost_on_the_way(world, choice.older)
        (older,) = await world.open()
        world.steps, world.dies_after = 0, step
        died = False
        try:
            await choice.ask(world)
        except Crash:
            died = True
        world.start()
        (recorded,) = await world.open()
        newer = recorded["wanted"] != older["wanted"]
        recorded_deaths += died and newer

        if arrives == "while AutoBangumi is down":
            await world.arrive()
        await world.tick()
        if arrives == "between two ticks":
            await world.arrive()
        await world.tick()
        await world.later(minutes=6)

        assert await now(world) == (choice.after if newer else choice.before), f"died after step {step}"
        assert await world.open() == [], f"died after step {step}"
        if not died:
            break
    assert recorded_deaths >= 4


@pytest.mark.parametrize("arrivals", [
    (), ("older",), ("newer",), ("older", "newer"), ("newer", "older"),
], ids=lambda order: ", then ".join(order) or "neither arrives")
@pytest.mark.parametrize("a_tick_between", [False, True])
async def test_two_requests_under_way_in_any_order_end_with_the_newer_choice(
    world, choice, arrivals, a_tick_between
):
    await set_up(world, choice.before)
    await lost_on_the_way(world, choice.older)
    await lost_on_the_way(world, choice.ask)
    older, newer = world.in_transit
    (still_open,) = await world.open()
    assert (still_open["in_force_here"], still_open["asks_again"]) == (False, True)

    for which in arrivals:
        await world.arrive(world.in_transit.index(older if which == "older" else newer))
        if a_tick_between:
            await world.tick()
    world.start()
    await world.tick(2)
    await world.later(minutes=6)

    assert await now(world) == choice.after
    assert await world.open() == []


async def test_a_newer_choice_whose_answer_was_lost_survives_the_late_older_one(world, choice):
    await set_up(world, choice.before)
    await lost_on_the_way(world, choice.older)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await choice.ask(world)
    world.on_answer = None
    await world.arrive()

    await world.tick(2)
    assert len(await world.open()) == 1
    await world.later(minutes=6)

    assert await now(world) == choice.after
    assert await world.open() == []


async def test_a_tick_that_asks_again_may_die_at_any_step(world, choice):
    await set_up(world, choice.before)
    for step in range(1, 100):
        await lost_on_the_way(world, choice.older)
        await choice.ask(world)
        await world.arrive()
        world.steps, world.dies_after = 0, step
        died = False
        try:
            await world.later(minutes=6)
        except Crash:
            died = True
        world.start()
        await world.later(minutes=13)

        assert await now(world) == choice.after, f"died after step {step}"
        assert await world.open() == [], f"died after step {step}"
        if not died:
            break
        await set_up(world, choice.before)
        world.start()
        await world.later(minutes=30)
    assert step > 3


async def test_the_owners_next_login_still_waits_for_a_request_of_the_last_one(world):
    """The same account logs in again: the request it sent before may still
    arrive."""
    await set_up(world, BOTH_ON)
    await lost_on_the_way(world, lambda w: unsubscribe(w, keep=True))
    async with world.session() as session:
        await mikan_account.logout(session, world.account)
    await world.log_in()
    await subscribe(world)
    await world.arrive()
    await world.later(minutes=6)

    assert await now(world) == BOTH_ON
    assert await world.open() == []


async def test_a_request_of_a_finished_choice_may_still_arrive_after_the_next(world):
    """Mikan did not subscribe the show any more, so the unsubscribe was
    finished here before its request arrived. The owner subscribes again."""
    await set_up(world, ({(SHOW, KIRARA)}, {10: ON, 11: ON}))
    await lost_on_the_way(world, lambda w: unsubscribe_card(w, keep=True))
    await world.tick()
    assert (await world.cards())[10] == KEPT and await world.open() == []

    await subscribe(world)
    await world.arrive()
    await world.later(minutes=6)

    assert await now(world) == BOTH_ON
    assert await world.open() == []


async def test_a_request_for_the_whole_show_may_still_undo_one_for_a_subgroup(world):
    """The one for the other subgroup replaced none, and still waits."""
    await set_up(world, (set(), {10: KEPT, 11: KEPT}))
    await lost_on_the_way(world, lambda w: unsubscribe(w, None, keep=True))
    await subscribe(world, ANI)
    await subscribe(world, KIRARA)
    assert [(c["subgroup_id"], c["in_force_here"]) for c in await world.open()] == [(ANI, True), (KIRARA, True)]
    world.site.subscriptions = {OTHER_SHOW: 0}

    await world.later(minutes=6)

    assert await now(world) == BOTH_ON
    assert await world.open() == []


async def test_a_newer_choice_mikan_never_got_is_asked_again_when_it_did_the_older(world, choice):
    """Mikan answers the older request only after the owner chose again, so
    its local half never runs; the newer one gets lost on its way."""
    await set_up(world, choice.before)
    gate = Gate(world, *POSTS)
    older = asyncio.create_task(choice.older(world))
    await gate.reached.wait()
    newer = asyncio.create_task(choice.ask(world))
    await asyncio.sleep(0.05)
    world.on_answer, world.delays_posts = None, True
    gate.open.set()
    answers = await asyncio.gather(older, newer, return_exceptions=True)
    assert [a.error_code for a in answers] == ["superseded", "mikan_unreachable"]
    world.delays_posts = False

    await world.tick(2)
    assert len(await world.open()) == 1
    await world.later(minutes=6)

    assert await now(world) == choice.after
    assert await world.open() == []


async def test_a_refused_retry_keeps_open_what_mikan_already_did(world):
    """Mikan did the unsubscribe and the process died before the local half.
    The owner asks again, and Mikan refuses the saved password."""
    await set_up(world, BOTH_ON)
    with patch.object(subscription, "_do_here", side_effect=Crash), pytest.raises(Crash):
        await unsubscribe_card(world, keep=True)
    world.start()
    world.site.expire_sessions()
    password, world.site.password = world.site.password, "changed-on-mikan"

    with pytest.raises(ServiceError) as retry:
        await unsubscribe_card(world, keep=True)

    assert retry.value.data["remote_state"] == "unknown" and len(await world.open()) == 1
    world.site.password = password
    session = world.account._store.load()
    session.auth_failed = False
    world.account._store.save(session)
    await world.tick()
    assert await now(world) == ({(SHOW, KIRARA)}, {10: KEPT, 11: ON})
    assert await world.open() == []


@pytest.mark.parametrize("ask", [
    lambda w: subscribe(w, None), lambda w: unsubscribe(w, None, keep=True), lambda w: unsubscribe(w, None, keep=False),
], ids=["subscribe", "unsubscribe, keep", "unsubscribe, drop"])
async def test_a_choice_for_the_whole_show_ends_while_mikan_has_one_subgroup_of_it(world, ask):
    """The page says neither that the whole show is subscribed nor that it is
    not: Mikan never did either (Review2Gemini 4)."""
    before = ({(SHOW, ANI)}, {10: ON, 11: ON})
    await set_up(world, before)
    await lost_on_the_way(world, ask)

    await world.tick(2)
    assert [c["subgroup_id"] for c in await world.open()] == [None], "it may still arrive"
    await world.later(minutes=6)

    assert await world.open() == []
    assert await now(world) == before


async def test_a_retry_of_the_same_choice_waits_for_nothing(world):
    await set_up(world, BOTH_ON)
    await lost_on_the_way(world, lambda w: unsubscribe_card(w, keep=True))

    await unsubscribe_card(world, keep=True)

    assert await world.open() == [], "the first request asks for the same"


async def test_a_request_that_can_no_longer_arrive_holds_nothing(world):
    await set_up(world, BOTH_ON)
    await lost_on_the_way(world, lambda w: unsubscribe_card(w, keep=True))
    await world.later(minutes=6)
    assert await world.open() == []
    past = subscription._now() + timedelta(minutes=6)

    with patch.object(subscription, "_now", lambda: past):
        await unsubscribe_card(world, keep=True)
        await subscribe(world)

    assert await world.open() == [] and await now(world) == BOTH_ON


async def test_a_change_mikan_surely_never_got_is_not_kept_open_by_a_finished_one(world):
    """The unsubscribe is finished here; the subscribe after it was never
    sent. Nothing about Mikan is unknown."""
    await set_up(world, ({(SHOW, KIRARA)}, {10: ON, 11: ON}))
    await lost_on_the_way(world, lambda w: unsubscribe_card(w, keep=True))
    await world.tick()
    world.site.expire_sessions()
    world.site.password = "changed-on-mikan"

    with pytest.raises(ServiceError) as answer:
        await subscribe(world)

    assert answer.value.error_code == "mikan_auth_failed" and "remote_state" not in answer.value.data
    assert await world.open() == []


# ------------------------------------------------ another login, another card


async def _log_out(world: World) -> None:
    async with world.session() as session:
        await mikan_account.logout(session, world.account)


@pytest.mark.parametrize("login_changes", [_log_out, lambda w: w.log_in("second")], ids=["logout", "login"])
@pytest.mark.parametrize("step", ["_as_the_owner_saw", "revive"])
async def test_the_login_never_changes_inside_the_turn_that_relies_on_it(world, login_changes, step):
    """The local half checked the login and still reads and writes
    (Review2Gpt 6)."""
    unsubscribes = step == "_as_the_owner_saw"
    await set_up(world, BOTH_ON if unsubscribes else ({(SHOW, KIRARA)}, {10: KEPT, 11: ON}))
    asked_under = world.account.login_id
    real, changing, at_commit = getattr(subscription, step), [], []

    async def meanwhile(*args, **kwargs):
        found = await real(*args, **kwargs)
        changing.append(asyncio.create_task(login_changes(world)))
        await asyncio.sleep(0.1)
        at_commit.append(world.account.login_id)
        return found

    with patch.object(subscription, step, meanwhile):
        answer = await (unsubscribe_card(world, keep=False) if unsubscribes else subscribe(world))
    await asyncio.wait_for(changing[0], 5)

    assert at_commit == [asked_under], "the change is committed under the login it checked"
    assert answer["remote"] == ("unsubscribed" if unsubscribes else "subscribed")
    assert (await world.cards())[10] == (BURIED if unsubscribes else ON)
    assert world.account.login_id != asked_under


async def test_nothing_is_finished_under_another_login(world):
    await set_up(world, BOTH_ON)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, keep=False)
    world.on_answer = None
    await world.account.logout()
    await world.tick()
    await world.log_in()
    world.start()
    asked = len(world.site.calls)

    await world.tick(2)
    await world.later(minutes=6)

    assert len(world.site.calls) == asked and (await world.cards())[10] == ON
    (still_open,) = await world.open()
    assert (still_open["wanted"], still_open["finishes_itself"]) == ("unsubscribed", False)

    await unsubscribe_card(world, keep=False)
    assert await now(world) == ({(SHOW, KIRARA)}, {10: BURIED, 11: ON})
    assert await world.open() == [], "the owner's next choice ends it"


async def stop_following(world: World, command_id: int) -> list[dict]:
    async with world.session() as session:
        with checked_entry("api: stop following"):
            return (await mikan_account.stop_following(session, world.account, command_id))["open_commands"]


@pytest.mark.parametrize("then", [_log_out, lambda w: w.log_in("second")], ids=["logged out", "another login"])
async def test_the_owner_takes_a_choice_of_an_earlier_login_off_the_list(world, then):
    """Nothing here changes, and AutoBangumi asks Mikan nothing more about
    it (Review2Gemini 7)."""
    await set_up(world, BOTH_ON)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, keep=False)
    world.on_answer = None
    await then(world)
    await world.later(minutes=6)
    (still_open,) = await world.open()
    assert still_open["finishes_itself"] is False
    asked = len(world.site.calls)

    assert await stop_following(world, still_open["id"]) == []

    await world.later(minutes=7)
    assert await world.open() == [] and len(world.site.calls) == asked
    assert await now(world) == ({(SHOW, KIRARA)}, {10: ON, 11: ON})
    assert await stop_following(world, still_open["id"]) == [], "a second click finds it gone"


async def test_a_choice_that_finishes_itself_is_not_taken_off_the_list(world):
    await set_up(world, BOTH_ON)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, keep=False)
    (still_open,) = await world.open()

    with pytest.raises(ServiceError) as refused:
        await stop_following(world, still_open["id"])

    assert (refused.value.status_code, refused.value.error_code) == (409, "still_followed")
    await world.tick()
    assert await now(world) == ({(SHOW, KIRARA)}, {10: BURIED, 11: ON})


async def test_a_choice_whose_request_still_runs_is_not_taken_off_the_list(world):
    """The owner logs out while Mikan answers: the request says itself what
    became of it."""
    await set_up(world, BOTH_ON)
    gate = Gate(world, POSTS[1])
    asking = asyncio.create_task(unsubscribe_card(world, keep=True))
    await gate.reached.wait()
    await _log_out(world)
    (still_open,) = await world.open()
    assert still_open["finishes_itself"] is True
    with pytest.raises(ServiceError):
        await stop_following(world, still_open["id"])
    gate.open.set()

    with pytest.raises(ServiceError) as answer:
        await asking
    assert answer.value.error_code == "local_changed" and "login changed" in answer.value.msg_en
    assert await world.open() == []


async def test_a_request_of_a_choice_taken_off_the_list_may_still_arrive_after_the_next(world):
    await set_up(world, BOTH_ON)
    await lost_on_the_way(world, lambda w: unsubscribe(w, keep=True))
    await world.log_in()
    (still_open,) = await world.open()
    await stop_following(world, still_open["id"])

    await subscribe(world)
    await world.arrive()
    await world.later(minutes=6)

    assert await now(world) == BOTH_ON
    assert await world.open() == []


async def test_a_new_login_of_the_site_by_itself_still_finishes_it(world):
    """The cookie ran out while the change was open: logging in again with
    the saved password is the same login."""
    await set_up(world, BOTH_ON)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, keep=False)
    world.start()
    world.site.expire_sessions()

    await world.tick()

    assert await now(world) == ({(SHOW, KIRARA)}, {10: BURIED, 11: ON})


async def test_a_card_the_owner_changed_since_is_left_alone(world):
    await set_up(world, BOTH_ON)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, keep=False)
    async with world.session() as session:
        (await session.get_one(Bangumi, 10)).filter = "720"
        await session.commit()

    await world.tick()

    assert (await world.cards())[10] == ON
    assert await world.open() == []


async def test_a_card_added_since_stops_a_drop_of_the_show(world):
    """The refresh built a card of the show the page did not list."""
    await set_up(world, WHOLE_SHOW)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe(world, None, keep=False)
    async with world.session() as session:
        await _rule(session, 12, rss_id=1, subgroup=999, hashes=("c" * 40,), series_id=10)

    await world.tick()

    assert await world.cards() == {10: ON, 11: ON, 12: ON}


async def test_a_card_an_undo_brought_back_while_mikan_answers_is_not_turned_on(world):
    """The undo of a merge shows another disabled card of the show: not the
    one this subscribe was to bring back."""
    async with world.session() as session:
        history = await _merged_disabled_loser_and_buried_card(session)
        await session.commit()

    async def undo(_request) -> None:
        async with world.session() as session:
            await undo_and_commit(session, history_id=history, undone_by="user")

    world.on_answer = undo
    async with world.session() as session:
        with pytest.raises(ServiceError) as answer:
            await subscription.mikan_subscribe(
                session, world.account, mikan_bangumi_id=42, subgroup_id=371, language=0, trigger_refresh=False)
        assert answer.value.error_code == "local_changed"
        assert answer.value.data == {"remote": "subscribed"}
        listed = await _listed_of_identity(session)
        assert len(listed) == 1 and (await session.get_one(Bangumi, listed[0], populate_existing=True)).deleted


# ---------------------------------------------------- what Mikan does not say


async def test_a_page_without_the_subgroup_says_nothing(world):
    world.on_answer = _lost
    async with world.session() as session:
        await _rule(session, 12, rss_id=1, subgroup=999, hashes=("c" * 40,), series_id=10)
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, 12, keep=False)

    await world.tick()
    await world.later(minutes=60)

    assert (await world.cards())[12] == ON
    assert [c["bangumi_ids"] for c in await world.open()] == [[12]]


async def _asked_of_a_page_without_the_subgroup(world: World) -> dict:
    """An unsubscribe with no answer, of a subgroup Mikan's page does not
    name: no look at Mikan ever ends it."""
    world.on_answer = _lost
    async with world.session() as session:
        await _rule(session, 12, rss_id=1, subgroup=999, hashes=("c" * 40,), series_id=10)
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, 12, keep=True)
    world.on_answer = None
    (still_open,) = await world.open()
    return still_open


async def test_mikan_is_asked_ever_more_rarely_about_what_it_does_not_say(world):
    """Each look reads the page and may log in again: 1440 a day before."""
    await _asked_of_a_page_without_the_subgroup(world)

    async def looks(minutes: range) -> int:
        asked = len(world.site.calls)
        for minute in minutes:
            await world.later(minutes=minute)
        return len(world.site.calls) - asked

    assert await looks(range(1, 10)) == 9, "at first on every tick"
    assert await looks(range(10, 180)) <= 35
    assert await looks(range(1440, 1440 + 180)) == 3, "then once an hour"

    world.start()
    subscription._looked.clear()
    assert await looks(range(1700, 1703)) == 1, "a restart looks once"


async def test_what_mikan_says_at_last_is_still_done_here(world):
    await set_up(world, BOTH_ON)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, keep=False)
    world.on_answer = None
    world.site.fail = 503
    for minute in range(1, 300, 7):
        await world.later(minutes=minute)
    assert (await world.cards())[10] == ON and len(await world.open()) == 1

    world.site.fail = None
    for minute in range(300, 331):
        await world.later(minutes=minute)
    assert (await world.cards())[10] == BURIED and await world.open() == []


async def test_the_owner_ends_what_mikan_has_not_said_for_long(world):
    still_open = await _asked_of_a_page_without_the_subgroup(world)
    assert (still_open["finishes_itself"], still_open["takes_long"]) == (True, False)
    with pytest.raises(ServiceError) as refused:
        await stop_following(world, still_open["id"])
    assert refused.value.error_code == "still_followed"

    with world.at(minutes=31):
        (still_open,) = await world.open()
        assert (still_open["finishes_itself"], still_open["takes_long"]) == (True, True)
        assert await stop_following(world, still_open["id"]) == []
    asked = len(world.site.calls)
    await world.later(minutes=60)

    assert len(world.site.calls) == asked and await world.open() == []
    assert (await world.cards())[12] == ON, "the card stays as it is"


@pytest.mark.parametrize("header", [{"age": "30"}, {"cf-cache-status": "HIT"}])
async def test_a_page_a_cache_kept_says_nothing(world, header):
    await set_up(world, BOTH_ON)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, keep=False)
    world.headers = header

    await world.later(minutes=6)
    assert (await world.cards())[10] == ON and len(await world.open()) == 1

    world.headers = {}
    await world.tick()
    assert (await world.cards())[10] == BURIED


@pytest.mark.parametrize("trouble", ["timeout", "connect", 503, 403])
async def test_mikan_out_of_reach_says_nothing(world, trouble):
    await set_up(world, BOTH_ON)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, keep=False)
    world.site.fail = trouble

    await world.later(minutes=6)
    assert (await world.cards())[10] == ON and len(await world.open()) == 1

    world.site.fail = None
    await world.tick()
    assert (await world.cards())[10] == BURIED


# ------------------------------------------------------ the login and secrets


async def test_an_old_session_file_gets_a_login_id_once(world):
    store = MikanSessionStore(world.path, secret="test-secret")
    data = json.loads(store._fernet().decrypt(world.path.read_bytes()))
    del data["login_id"]
    world.path.write_bytes(store._fernet().encrypt(json.dumps(data).encode()))

    world.start()
    given = world.account.login_id
    assert given
    world.start()
    assert world.account.login_id == given

    world.site.expire_sessions()
    await world.account.verify()
    assert world.account.login_id == given, "a new cookie is the same login"
    await world.log_in()
    assert world.account.login_id not in (None, given)


async def test_the_login_id_is_in_no_answer_and_no_log_line(world, caplog):
    caplog.set_level("DEBUG")
    await set_up(world, BOTH_ON)
    login_id = world.account.login_id
    world.on_answer = _lost
    with pytest.raises(ServiceError) as answer:
        await unsubscribe_card(world, keep=False)
    async with world.session() as session:
        status = await mikan_account.account_status(session, world.account)
    await world.tick()

    ours = [r.getMessage() for r in caplog.records if r.name.startswith("module.")]
    assert any("finished here" in line for line in ours)
    for text in (json.dumps(answer.value.body()), json.dumps(status), *ours):
        assert login_id not in text
    # A failed statement, and the database driver at DEBUG, print its
    # parameters; the log handlers mask them (``conf/log.py``).
    assert login_id not in mask_secrets(f"INSERT INTO mikan_command ... ('{login_id}', 4031)")
