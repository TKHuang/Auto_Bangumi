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
        answer = await self.site.handle(request)
        answer.headers.update(self.headers)
        self._step()
        if self.on_answer is not None and request.url.path in POSTS:
            await self.on_answer(request)
        return answer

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

    async def later(self, **time) -> None:
        """A tick after that much time."""
        now = subscription._now
        with patch.object(subscription, "_now", lambda: now() + timedelta(**time)):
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


BOTH_ON = ({(SHOW, ANI), (SHOW, KIRARA)}, {10: ON, 11: ON})
WHOLE_SHOW = ({(SHOW, None)}, {10: ON, 11: ON})
CHOICES = {
    "subscribe a kept card's show": Choice(
        subscribe, ({(SHOW, KIRARA)}, {10: KEPT, 11: ON}), BOTH_ON),
    "subscribe a dropped card's show": Choice(
        subscribe, ({(SHOW, KIRARA)}, {10: (True, True, True, 0), 11: ON}),
        (BOTH_ON[0], {10: (False, False, True, 0), 11: ON})),
    "unsubscribe a card, keep it": Choice(
        lambda w: unsubscribe_card(w, keep=True), BOTH_ON, ({(SHOW, KIRARA)}, {10: KEPT, 11: ON})),
    "unsubscribe a card, drop it": Choice(
        lambda w: unsubscribe_card(w, keep=False), BOTH_ON, ({(SHOW, KIRARA)}, {10: BURIED, 11: ON})),
    "unsubscribe on the Mikan page, keep": Choice(
        lambda w: unsubscribe(w, keep=True), BOTH_ON, ({(SHOW, KIRARA)}, {10: KEPT, 11: ON})),
    "unsubscribe on the Mikan page, drop": Choice(
        lambda w: unsubscribe(w, keep=False), BOTH_ON, ({(SHOW, KIRARA)}, {10: BURIED, 11: ON})),
    "unsubscribe the whole show, keep": Choice(
        lambda w: unsubscribe(w, None, keep=True), WHOLE_SHOW, (set(), {10: KEPT, 11: KEPT})),
    "unsubscribe the whole show, drop": Choice(
        lambda w: unsubscribe(w, None, keep=False), WHOLE_SHOW, (set(), {10: BURIED, 11: BURIED})),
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

    def __init__(self, world: World, path: str) -> None:
        self.reached, self.open = asyncio.Event(), asyncio.Event()
        self.path = path
        world.on_answer = self

    async def __call__(self, request) -> None:
        if request.url.path == self.path and not self.reached.is_set():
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
    assert await world.open() == []


async def test_mikan_keeps_the_older_choice_when_it_never_got_the_newer_one(world):
    """``apart`` in the ``mikan-intent`` model: Mikan did the subscribe, whose
    answer was lost, and never got the unsubscribe that took its place. The
    older one never runs here; the newer one is listed until it is sure that
    Mikan never did it, and after that Mikan and the card differ."""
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
    assert [(c["subgroup_id"], c["wanted"]) for c in await world.open()] == [(ANI, "unsubscribed")]
    await world.later(minutes=7)

    assert await world.open() == []
    assert await now(world) == ({(SHOW, ANI), (SHOW, KIRARA)}, before[1])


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


# ------------------------------------------------ another login, another card


async def test_nothing_is_finished_under_another_login(world):
    await set_up(world, BOTH_ON)
    world.on_answer = _lost
    with pytest.raises(ServiceError):
        await unsubscribe_card(world, keep=False)
    world.on_answer = None
    world.account.logout()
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
