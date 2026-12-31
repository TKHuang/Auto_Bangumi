"""Where a bangumi's episodes come from, and how to stop them (design §2
shape 2, §6 v2).

``describe_source`` is the one owner of "which feed feeds this bangumi":

- ``mikan_aggregate``: an aggregate feed on a Mikan ``/RSS/MyBangumi`` URL.
- ``other_aggregate``: any other aggregate feed.
- ``single_rss``: a non-aggregate feed that feeds this bangumi only.
- ``shared_rss``: a non-aggregate feed that feeds other bangumi too.
- ``none``: no feed (``rss_id`` is NULL and no feed has its ``rss_link``).

A bangumi's feed is its ``rss_id``; with none, a feed whose URL is one of
its ``rss_link`` URLs, the same fallback ``RSSRepository.cascade_delete``
uses. Siblings are exactly what ``cascade_delete`` would remove with it.

``unsubscribe_card`` stops one bangumi's source with one switch,
``keep_bangumi``:

- Mikan aggregate: only a card fed by the MyBangumi feed of the account
  logged in now (same token; ``mikan_account_mismatch`` otherwise, also
  while the account's feed is not known). Unsubscribe on Mikan first; only
  ``{"success": true}`` counts, and on anything else nothing local changes.
  Then keep the card (no feed, disabled, files kept: a tombstone the refresh
  respects) or delete its files and torrents and bury the rule
  (``bury_cards``): a hidden tombstone, so items MyBangumi still holds never
  build it again. ``mikan_subscribe`` lifts the tombstones of the show it
  subscribes.
- Single feed: never calls Mikan. Keep: detach and disable the bangumi, then
  delete the feed row. Delete: delete the feed with its bangumi and files.
- Shared feed: as single, for every sibling, only with
  ``confirm_shared_rss`` and the list of cards the user confirmed.

A delete decides in its turn what has to go outside, and the files follow
(``services/download_removal.py``); ``left`` in the answer says what is
still on its way out.

What the owner asks of Mikan is a ``mikan_command``, written before Mikan
hears of it, so a crash or a lost answer never loses it:

1. **Decide.** One queue turn makes every check that can refuse and writes
   the command: the login it is asked under (``login_id``), the show, the
   subgroup (none: the whole show), what is wanted, and the cards the owner
   saw with their identity and version. It takes the place of the older
   commands it overlaps; those of other subgroups stay beside it.
2. **Send.** Outside the queue, the commands of one show one after another
   (``_one_show``). One a newer command replaced is not sent. ``sent_at`` is
   written before the request and cleared once Mikan answered it.
3. **The local half**, one turn for all its cards, which also ends the
   command. It runs only while the command is still there, its login is the
   saved one and the cards are still what the owner saw; otherwise the
   command goes and nothing local changes. A card an unfinished file
   operation holds by then is waited for: the command stays. The login
   changes only in a queue turn of its own (``mikan/account_client.py``), so
   the one a turn checked is the saved one until that turn commits.

A request nobody saw answered may still arrive at Mikan for
``NEVER_DONE_AFTER``, whatever became of its command, also when the owner
logged in again. Its row stays that long (``OVER``), and a newer opposite
command reckons with it: done here, that one stays (``IN_FORCE``) until Mikan
was read after the older request can no longer arrive. An older command that
Mikan did but whose local half never ran stays as a row too, as long as the
newer one is open: Mikan and the cards are apart until that one is done.

``finish_commands``, on a tick, finishes what a crash, a lost answer, a held
card or an older request left: it reads what the login subscribes on Mikan
now.

- The wanted state: the local half, or, when that is done and no older
  opposite request can arrive any more, the end of the command.
- Another one, while a request of the command or of an older one may still
  arrive: nothing is known, and the command waits.
- Another one after that: with an older opposite request Mikan may have done
  that one last, so the command is sent again. Without one Mikan never did
  it, and the command goes.

Anything else says nothing, and the command waits. The older it is, the less
often Mikan is asked about it (``_due``), and after ``TAKES_LONG`` the owner
may take it off the list (``stop_following``) while AutoBangumi goes on
looking. A command of another login waits too: no login ever gets its id
again, so the owner ends it, with a newer one or off the list.
``open_commands`` lists for the WebUI what is not finished.

A feed's cards must be exactly the ones the user confirmed, by
``CardIdentity.key`` (409 with a new confirmation otherwise).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, NoReturn, Optional
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.keyed_locks import KeyedLocks
from module.concurrency.mutation import serialized
from module.domain.models.bangumi import Bangumi
from module.domain.models.owed import MikanCommandState, MikanWanted
from module.domain.models.rss import RSSItem
from module.domain.models.torrent import Torrent
from module.domain.value_objects import ResponseModel
from module.mikan.account_client import (
    AUTH_FAILED,
    LOGIN_REQUIRED,
    SEND_LIMIT,
    SITE_CHANGED,
    UNEXPECTED,
    UNREACHABLE,
    MikanAccountClient,
    MikanAccountError,
)
from module.mikan.parser import (
    build_season_rss_url,
    extract_mikan_ids_from_rss,
    is_my_bangumi_url,
    parse_canonical_bangumi_url,
)
from module.mikan.session_store import mask_my_bangumi_url
from module.repositories.bangumi import BangumiRepository
from module.repositories.mikan_command import MikanCommandRepository, OpenCommand
from module.repositories.rss import RSSRepository
from module.repositories.series import SeriesRepository
from module.services import shown as shown_check
from module.services.bangumi_rules import bury_cards, revivable, revive
from module.services.download_removal import (
    NOTHING,
    CardsHeld,
    Owed,
    count_cards_downloads,
    count_removal,
    held_answer,
    removing,
)
from module.services.mikan_errors import ServiceError, remote_error
from module.services.rss_feeds import delete_feeds_of, finish_feeds_of
from module.services.shown import Shown

logger = logging.getLogger(__name__)


class SourceKind(StrEnum):
    MIKAN_AGGREGATE = "mikan_aggregate"
    OTHER_AGGREGATE = "other_aggregate"
    SINGLE_RSS = "single_rss"
    SHARED_RSS = "shared_rss"
    NONE = "none"


def classify_feed(aggregate: Optional[bool], url: Optional[str], others: int) -> SourceKind:
    """The source kind of a bangumi fed by a feed with ``others`` other bangumi."""
    if url is None:
        return SourceKind.NONE
    if aggregate:
        return SourceKind.MIKAN_AGGREGATE if is_my_bangumi_url(url) else SourceKind.OTHER_AGGREGATE
    return SourceKind.SHARED_RSS if others > 0 else SourceKind.SINGLE_RSS


@dataclass
class SubscriptionSource:
    bangumi_id: int
    official_title: str
    kind: SourceKind
    rss_id: Optional[int]
    rss_name: Optional[str]
    rss_url_display: Optional[str]
    rss_enabled: Optional[bool]
    mikan_bangumi_id: Optional[int]
    mikan_subgroup_id: Optional[int]
    ids_from: Optional[str]
    shared_bangumis: list[dict[str, Any]] = field(default_factory=list)
    owned_torrent_count: int = 0
    deleted: bool = False
    pending_review: bool = False
    feed_url: Optional[str] = field(default=None, repr=False)

    def to_json(self, account_state: str, account_rss_url: Optional[str] = None) -> dict[str, Any]:
        return {
            "bangumi_id": self.bangumi_id,
            "official_title": self.official_title,
            "kind": self.kind.value,
            "rss_id": self.rss_id,
            "rss_name": self.rss_name,
            "rss_url_display": self.rss_url_display,
            "rss_enabled": self.rss_enabled,
            "mikan_bangumi_id": self.mikan_bangumi_id,
            "mikan_subgroup_id": self.mikan_subgroup_id,
            "mikan_ids_from": self.ids_from,
            "mikan_account_state": account_state,
            "mikan_account_matches": (
                same_my_bangumi_account(self.feed_url, account_rss_url)
                if self.kind == SourceKind.MIKAN_AGGREGATE else None
            ),
            "shared_bangumis": self.shared_bangumis,
            "owned_torrent_count": self.owned_torrent_count,
            "deleted": self.deleted,
            "pending_review": self.pending_review,
        }


async def _feed_of(session: AsyncSession, rss_id: Optional[int], rss_link: Optional[str]) -> Optional[RSSItem]:
    rss_repo = RSSRepository(session)
    if rss_id is not None:
        return await rss_repo.get_by_id(rss_id)
    links = [link.strip() for link in (rss_link or "").split(",") if link.strip()]
    if rss_link and rss_link.strip():
        links.append(rss_link.strip())
    feeds = await rss_repo.get_by_urls(sorted(set(links)))
    return min(feeds, key=lambda feed: feed.id) if feeds else None


async def _mikan_ids(session: AsyncSession, bangumi) -> tuple[Optional[int], Optional[int], Optional[str]]:
    bangumi_id = bangumi.series.mikan_bangumi_id
    subgroup_id = bangumi.mikan_subgroup_id
    source = "db" if bangumi_id and subgroup_id else None
    for found_from, ids in (
        ("rss_link", extract_mikan_ids_from_rss(bangumi.rss_link)),
        ("mikan_url", parse_canonical_bangumi_url(bangumi.mikan_bangumi_url) or (None, None)),
    ):
        if bangumi_id and subgroup_id:
            break
        bangumi_id = bangumi_id or ids[0]
        subgroup_id = subgroup_id or ids[1]
        source = found_from
    if not (bangumi_id and subgroup_id):
        row = (
            await session.execute(
                select(Torrent.mikan_bangumi_id, Torrent.mikan_subgroup_id)
                .where(
                    Torrent.bangumi_id == bangumi.id,
                    Torrent.mikan_bangumi_id.is_not(None),
                    Torrent.mikan_subgroup_id.is_not(None),
                )
                .limit(1)
            )
        ).first()
        if row:
            bangumi_id = bangumi_id or row[0]
            subgroup_id = subgroup_id or row[1]
            source = "torrent"
    if not (bangumi_id and subgroup_id):
        source = None
    return bangumi_id, subgroup_id, source


async def describe_source(session: AsyncSession, bangumi_id: int) -> Optional[SubscriptionSource]:
    """The source of one bangumi, or None when it does not exist."""
    bangumi_repo = BangumiRepository(session)
    rss_repo = RSSRepository(session)
    bangumi = await bangumi_repo.get_by_id(bangumi_id)
    if bangumi is None:
        return None
    feed = await _feed_of(session, bangumi.rss_id, bangumi.rss_link)
    fed_ids = [] if feed is None or feed.aggregate else await rss_repo.cascade_bangumi_ids(feed.id)
    sibling_ids = [i for i in fed_ids if i != bangumi.id]
    kind = classify_feed(feed.aggregate if feed else None, feed.url if feed else None, len(sibling_ids))

    siblings = await bangumi_repo.get_by_ids(sibling_ids) if sibling_ids else {}
    shared = _shared_json(
        bangumi.id, {bangumi.id: bangumi, **siblings}
    ) if kind == SourceKind.SHARED_RSS else []

    if kind in (SourceKind.SINGLE_RSS, SourceKind.SHARED_RSS):
        owned = await count_removal(session, await rss_repo.cascade_torrents([feed.id], fed_ids), fed_ids)
    else:
        owned = await count_cards_downloads(session, [bangumi.id])

    mikan_bangumi_id, mikan_subgroup_id, ids_from = await _mikan_ids(session, bangumi)
    return SubscriptionSource(
        bangumi_id=bangumi.id,
        official_title=bangumi.title,
        kind=kind,
        rss_id=feed.id if feed else None,
        rss_name=feed.name if feed else None,
        rss_url_display=mask_my_bangumi_url(feed.url) if feed else None,
        rss_enabled=feed.enabled if feed else None,
        mikan_bangumi_id=mikan_bangumi_id,
        mikan_subgroup_id=mikan_subgroup_id,
        ids_from=ids_from,
        shared_bangumis=shared,
        owned_torrent_count=owned,
        deleted=bool(bangumi.deleted),
        pending_review=bool(bangumi.pending_review),
        feed_url=feed.url if feed else None,
    )


def _token(url: Optional[str]) -> Optional[str]:
    try:
        values = parse_qs(urlsplit(url or "").query).get("token") or []
    except ValueError:
        return None
    return values[0] if len(values) == 1 and values[0] else None


def same_my_bangumi_account(feed_url: Optional[str], account_rss_url: Optional[str]) -> bool:
    """True when ``feed_url`` is the MyBangumi feed of the account whose
    feed is ``account_rss_url`` (the same token). False when either is
    unknown: a card of another account, or of an account whose feed nobody
    read yet, is never unsubscribed with this login."""
    if not (is_my_bangumi_url(feed_url) and is_my_bangumi_url(account_rss_url)):
        return False
    token = _token(feed_url)
    return token is not None and token == _token(account_rss_url)


@dataclass(frozen=True)
class CardIdentity:
    """What makes a bangumi row the card the user acted on. A row with the
    same id but another creation time, show, subgroup or feed is another
    card (SQLite reuses the id of a deleted row)."""

    bangumi_id: int
    created_at: datetime
    series_id: int
    subgroup_id: Optional[int]
    rss_id: Optional[int]

    @classmethod
    def of(cls, row) -> "CardIdentity":
        return cls(row.id, row.created_at, row.series_id, row.mikan_subgroup_id, row.rss_id)

    def matches(self, row) -> bool:
        return row is not None and CardIdentity.of(row).key == self.key and row.rss_id == self.rss_id

    @property
    def key(self) -> str:
        """The card in one string no other row can share (the WebUI sends it
        back to confirm a shared feed): the id with its creation time to the
        microsecond, show and subgroup."""
        created = self.created_at.replace(tzinfo=None).isoformat(timespec="microseconds")
        return f"{self.bangumi_id}:{created}:{self.series_id}:{self.subgroup_id}"


NEVER_DONE_AFTER = timedelta(minutes=5, seconds=SEND_LIMIT)
"""How long after ``sent_at`` a request may still arrive at Mikan: until 5
minutes after the last moment it can have left."""

TAKES_LONG = timedelta(minutes=30)
"""How old a command is when the owner may end it although its login works.
Any page of Mikan that says something ends it long before."""

EVERY_TICK_FOR = timedelta(minutes=10)
"""How old a command is when Mikan is no longer asked about it on every tick."""

LONGEST_PAUSE = timedelta(hours=1)
"""The most time between two looks at Mikan about one command."""

_shows = KeyedLocks()
_running: set[int] = set()
"""The commands whose request still runs in this process: it does their
local half, and ``finish_commands`` leaves them to it."""

_looked: dict[int, datetime] = {}
"""When ``finish_commands`` last asked Mikan about a command. A restart
forgets it and looks once more."""


def _one_show(mikan_bangumi_id: int):
    """The sends of one show, one at a time, so Mikan gets them in the order
    the owner asked. Taken before the lane and the queue."""
    return _shows.hold([mikan_bangumi_id])


def _now() -> datetime:
    """UTC, naive as SQLite gives it back."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _may_arrive(sent_at: Optional[datetime], at: datetime) -> bool:
    """A request sent at ``sent_at`` and never answered may arrive at Mikan
    at ``at`` or later."""
    return sent_at is not None and sent_at > at - NEVER_DONE_AFTER


def _due(command: OpenCommand, at: datetime) -> bool:
    """Mikan is to be asked about it at ``at``: on every tick at first, then
    once a tenth of its age passed since the last look. A look may log in
    again, so a command Mikan never says anything about must not cost one a
    minute for ever."""
    last, age = _looked.get(command.id), at - command.created_at
    if last is None or age < EVERY_TICK_FOR:
        return True
    # abs: the clock may have been set back since.
    return abs(at - last) >= min(age / 10, LONGEST_PAUSE)


_DID_ZH = {MikanWanted.SUBSCRIBED: "订阅", MikanWanted.UNSUBSCRIBED: "退订"}


def _did(command: OpenCommand, code: str, status: int, en: str, zh: str, **data: Any) -> ServiceError:
    """Mikan did it and nothing changed here: ``remote`` says what Mikan
    did, ``pending_bangumi_ids`` which cards the command still waits for."""
    return ServiceError(
        status, code,
        f"Mikan has {command.wanted.value} the show, but {en}",
        f"Mikan 已{_DID_ZH[command.wanted]}这部番，但{zh}",
        {"remote": command.wanted.value, **data},
    )


def _local_changed(command: OpenCommand) -> ServiceError:
    return _did(
        command, "local_changed", 409,
        "the card changed meanwhile (edited, deleted, merged, or moved to another feed), "
        "so nothing was changed here. Reload and check it.",
        "期间这张卡片已变动（被编辑、删除、合并或改了来源），所以这里没有做任何改动，请重新加载后确认。",
    )


def _login_changed(command: OpenCommand) -> ServiceError:
    return _did(
        command, "local_changed", 409,
        "the Mikan login changed meanwhile, so nothing was changed here. Reload and check it.",
        "期间 Mikan 登录已变更，所以这里没有做任何改动，请重新加载后确认。",
    )


def _superseded(command: OpenCommand) -> ServiceError:
    return _did(
        command, "superseded", 409,
        "you subscribed or unsubscribed it again meanwhile, so nothing was changed here for this one; "
        "the newer one decides.",
        "期间你又对它做了较新的订阅或退订，所以这次没有在这里做任何改动，以较新的操作为准。",
    )


def _superseded_unsent() -> ServiceError:
    return ServiceError(
        409, "superseded",
        "You subscribed or unsubscribed this show again before this one was sent to Mikan. "
        "Nothing was changed for this one; the newer one decides.",
        "送出前你又对这部番做了较新的订阅或退订，这次未做任何改动，以较新的操作为准。",
        {"remote": "skipped"},
    )


def _login_of(account: MikanAccountClient) -> tuple[str, Optional[str]]:
    """The usable login: its id and its MyBangumi URL, read together (no
    await between them)."""
    login_id, snap = account.login_id, account.snapshot()
    if login_id is None or snap.state == "logged_out":
        raise remote_error(MikanAccountError(LOGIN_REQUIRED, "Log in to Mikan first"))
    if snap.state == "site_changed":
        raise remote_error(MikanAccountError(SITE_CHANGED, "Log in to the new Mikan site"))
    if snap.state == "auth_failed":
        raise remote_error(MikanAccountError(AUTH_FAILED, "Mikan rejected the saved password"))
    return login_id, snap.my_bangumi_rss_url


def _login_for(account: MikanAccountClient, feed_url: Optional[str]) -> str:
    """The id of the login, unless it cannot act for the card's MyBangumi
    feed."""
    login_id, rss_url = _login_of(account)
    if not same_my_bangumi_account(feed_url, rss_url):
        raise ServiceError(
            409, "mikan_account_mismatch",
            "This card's MyBangumi RSS is not the feed of the Mikan account logged in now "
            "(or that account's feed is not known yet). Nothing was changed. Log in to the "
            "account that owns it, or bind this account's MyBangumi RSS in Settings.",
            "这张卡片的「我的番组」RSS 不属于目前登录的 Mikan 账号（或还不知道这个账号的 RSS），"
            "未做任何改动。请登录拥有它的账号，或到设置绑定这个账号的「我的番组」RSS。",
        )
    return login_id


def _not_found(bangumi_id: int) -> ServiceError:
    return ServiceError(
        404, "bangumi_not_found",
        f"Bangumi {bangumi_id} not found.", f"找不到番剧 {bangumi_id}。",
    )


def _held(answer: ResponseModel) -> ServiceError:
    """The 409 of cards whose files an unfinished operation still moves."""
    return ServiceError(answer.status_code, answer.error_type or "op_in_flight", answer.msg_en, answer.msg_zh)


def _feed_changed() -> ServiceError:
    return ServiceError(
        409, "local_changed",
        "The card or its RSS changed meanwhile; nothing was changed. Reload and check it.",
        "期间这张卡片或它的 RSS 已变动，未做任何改动，请重新加载后确认。",
        {"remote": "skipped"},
    )


def _shared_json(bangumi_id: int, members: dict[int, Any]) -> list[dict[str, Any]]:
    order = [bangumi_id] + sorted(i for i in members if i != bangumi_id)
    return [
        {
            "id": i,
            "key": CardIdentity.of(members[i]).key,
            "official_title": members[i].title,
            "deleted": bool(members[i].deleted),
        }
        for i in order if i in members
    ]


async def _stop_feed(
    session: AsyncSession,
    source: SubscriptionSource,
    identity: CardIdentity,
    keep_bangumi: bool,
    confirmed_bangumi_keys: Optional[list[str]],
    shown: Optional[Shown],
) -> dict[str, Any]:
    """Delete the feed, keeping its bangumi (disabled, with their files) or
    deleting them with their files, as one change: the feed and its cards
    are read again inside ``mutation()`` and must be the feed the user saw,
    the card it acted on and, for a shared feed, exactly the cards it
    confirmed (``CardIdentity.key``)."""
    rss_id = source.rss_id
    async with removing(session, shown.cards if shown is not None else (), takes=not keep_bangumi):
        rss_repo = RSSRepository(session)
        feed = await rss_repo.get_by_id(rss_id)
        if feed is None or feed.url != source.feed_url:
            raise _feed_changed()
        member_ids = await rss_repo.cascade_bangumi_ids(rss_id)
        members = await BangumiRepository(session).get_by_ids(member_ids)
        keys = {CardIdentity.of(row).key for row in members.values()}
        if not identity.matches(members.get(identity.bangumi_id)):
            raise _feed_changed()
        # A confirmation names exactly the cards the owner saw, the card it
        # acted on among them: it holds only while the feed has exactly
        # those cards, however many there are now.
        if confirmed_bangumi_keys or keys != {identity.key}:
            confirmed = set(confirmed_bangumi_keys or [])
            if keys != confirmed or identity.key not in confirmed:
                raise ServiceError(
                    409, "shared_rss_confirm_required",
                    "This RSS feeds other bangumi too (the list may have changed). "
                    "Confirm the cards below to remove the whole feed.",
                    "这个 RSS 还供应其他番剧（名单可能已变动），确认下列卡片后才会移除整条 RSS。",
                    {"shared_bangumis": _shared_json(identity.bangumi_id, members), "rss_id": rss_id},
                )
        await shown_check.require(session, shown, feeds=[rss_id], cards=[identity.bangumi_id])
        if keep_bangumi:
            kept = await rss_repo.delete_keeping_bangumi(rss_id)
            await BangumiRepository(session).stop_kept_many(kept)
            await session.commit()
            return {"rss_deleted": True, "kept_bangumi_ids": kept, "deleted_bangumi_ids": []}
        try:
            owed = await delete_feeds_of(session, [rss_id], delete_files=True)
        except CardsHeld as held:
            raise _held(held.answer) from None
    left = await finish_feeds_of(session, owed)
    return {"rss_deleted": True, "kept_bangumi_ids": [], "deleted_bangumi_ids": member_ids, **left.data()}


def _seen(rows: Iterable[Bangumi]) -> list[dict[str, Any]]:
    """The cards of a command as the owner saw them. The versions are the
    ones ``shown`` was checked against in the same turn."""
    return [
        {"id": row.id, "key": CardIdentity.of(row).key, "version": row.version}
        for row in sorted(rows, key=lambda row: row.id)
    ]


def _card_ids(command: OpenCommand) -> list[int]:
    return [card["id"] for card in command.local["cards"]]


async def _fresh(session: AsyncSession, ids: Iterable[int]) -> list[Bangumi]:
    repo = BangumiRepository(session)
    found = [await repo.get_by_id(bangumi_id, fresh=True) for bangumi_id in ids]
    return [row for row in found if row is not None]


async def _ask(
    session: AsyncSession, *, login_id: str, mikan_bangumi_id: int, mikan_subgroup_id: Optional[int],
    wanted: MikanWanted, local: dict[str, Any],
) -> OpenCommand:
    """Ends the turn that decides, inside it: write the command and commit.
    The caller sends it and takes it out of ``_running``."""
    command = await MikanCommandRepository(session).open(
        login_id=login_id, mikan_bangumi_id=mikan_bangumi_id, mikan_subgroup_id=mikan_subgroup_id,
        wanted=wanted, local=local)
    await session.commit()
    _running.add(command.id)
    return command


async def _ask_unsubscribe(
    session: AsyncSession, *, login_id: str, mikan_bangumi_id: int, subgroup_id: Optional[int],
    keep_bangumi: bool, targets: list[int],
) -> OpenCommand:
    """``_ask`` for an unsubscribe that acts on the cards ``targets``. The
    other cards of the subgroup the owner saw stay as they are."""
    others = {row.bangumi_id for row in await _mikan_unsubscribe_rows(session, mikan_bangumi_id, subgroup_id)}
    return await _ask(
        session, login_id=login_id, mikan_bangumi_id=mikan_bangumi_id, mikan_subgroup_id=subgroup_id,
        wanted=MikanWanted.UNSUBSCRIBED,
        local={
            "keep": keep_bangumi,
            "cards": _seen(await _fresh(session, targets)),
            "others": sorted(others.difference(targets)),
        })


async def _send_and_finish(
    session: AsyncSession, account: MikanAccountClient, command: OpenCommand
) -> dict[str, Any]:
    """Mikan, then the local half."""
    _running.add(command.id)
    try:
        sent_at = await _send(session, account, command)
        return await _do_here(session, account, command, sent_at)
    finally:
        _running.discard(command.id)


async def _send(session: AsyncSession, account: MikanAccountClient, command: OpenCommand) -> datetime:
    """Ask Mikan. Returns once Mikan said it did it, with the time from
    which it may have: an older request that could still arrive then may have
    come after it."""
    commands = MikanCommandRepository(session)
    show, subgroup = command.mikan_bangumi_id, command.mikan_subgroup_id
    async with _one_show(show):
        async with serialized(session):
            sent_at = _now()
            wanted_still = await commands.mark_sent(command.id, sent_at)
            await session.commit()
        if not wanted_still:
            raise _superseded_unsent()
        failure = None
        try:
            if command.wanted is MikanWanted.SUBSCRIBED:
                await account.subscribe_bangumi(show, subgroup, command.local["language"], login_id=command.login_id)
            else:
                await account.unsubscribe_bangumi(show, subgroup, login_id=command.login_id)
        except MikanAccountError as exc:
            failure = exc
            if exc.code in (UNREACHABLE, UNEXPECTED):
                raise remote_error(exc, unknown=True) from None
        # Before the next request of the show leaves: this one no longer
        # arrives. With a failure Mikan surely did nothing.
        async with serialized(session):
            wanted_still = await commands.answered(command.id, done=failure is None)
            if failure is not None and command.first:
                await commands.end(command.id)
            await session.commit()
    if failure is not None:
        raise remote_error(failure, unknown=not command.first)
    if not wanted_still:
        raise _superseded(command)
    return sent_at


async def _do_here(
    session: AsyncSession, account: MikanAccountClient, command: OpenCommand, as_of: datetime
) -> dict[str, Any]:
    """The local half of a command Mikan had done at ``as_of`` or later, as
    one turn that also ends the command, or leaves it ``IN_FORCE`` while an
    older opposite request may still come after it. The files of buried cards
    follow after it."""
    commands = MikanCommandRepository(session)
    act = _subscribe_here if command.wanted is MikanWanted.SUBSCRIBED else _unsubscribe_here
    try:
        async with removing(session, _card_ids(command), takes=_drops_files(command)):
            try:
                result, owed = {}, NOTHING
                if command.owes_local_half:
                    await _still_asked(session, account, command)
                    result, owed = await act(session, account, command)
                if any(_may_arrive(older.sent_at, as_of) for older in await commands.older_requests(command)
                       if older.wanted is not command.wanted):
                    await commands.in_force(command.id)
                else:
                    await commands.end(command.id)
                await session.commit()
            except SQLAlchemyError:
                await session.rollback()
                raise
    except SQLAlchemyError as exc:
        logger.exception("[Subscription] The local half of Mikan command %s failed", command.id)
        raise _did(
            command, "local_failed", 500,
            f"saving it here failed ({type(exc).__name__}). AutoBangumi tries again by itself.",
            f"在这里保存失败（{type(exc).__name__}）。AutoBangumi 会自动重试。",
            pending_bangumi_ids=_card_ids(command),
        ) from None
    return {**result, **(await finish_feeds_of(session, owed)).data()}


def _drops_files(command: OpenCommand) -> bool:
    """Its local half, still owed, takes files away."""
    return (
        command.owes_local_half
        and command.wanted is MikanWanted.UNSUBSCRIBED and not command.local["keep"]
    )


async def _still_asked(session: AsyncSession, account: MikanAccountClient, command: OpenCommand) -> None:
    """No newer command took its place and its login is still the saved
    one."""
    if not await MikanCommandRepository(session).is_open(command.id):
        raise _superseded(command)
    if account.login_id != command.login_id:
        await _give_up(session, command, _login_changed(command))


async def _give_up(session: AsyncSession, command: OpenCommand, why: ServiceError) -> NoReturn:
    """The command goes, nothing else changes."""
    await MikanCommandRepository(session).end(command.id)
    await session.commit()
    raise why


async def _subscribe_here(
    session: AsyncSession, account: MikanAccountClient, command: OpenCommand
) -> tuple[dict[str, Any], Owed]:
    """Bring the show's tombstones back on, fed by the account's feed. The
    feed is chosen here, never before the wait for Mikan: an edit may have
    moved it to another account meanwhile."""
    show, subgroup = command.mikan_bangumi_id, command.mikan_subgroup_id
    # The subscribe itself may have learned the login's MyBangumi URL.
    rss_url = account.snapshot().my_bangumi_rss_url
    feed = bound_feed(await my_bangumi_feeds(session), rss_url)
    feed_id = feed.id if feed is not None else None
    skipped: list[int] = []
    series = await SeriesRepository(session).get_by_mikan_id(show)
    if series is not None:
        tombstones = await revivable(session, series.id, subgroup)
        if _seen(tombstones.values()) != command.local["cards"]:
            if any(row.mikan_subgroup_id == sg for sg, row in tombstones.items()):
                await _give_up(session, command, _local_changed(command))
            # No card of the subgroup itself is off, so the refresh builds
            # one; another subgroup's card the owner did not see stays off.
            tombstones = {}
        revived = set(await revive(
            session, tombstones, rss_id=feed_id, group_name=command.local["group_name"],
            rss_link_of=lambda sg: build_season_rss_url(show, sg),
        ))
        feeds = {f.id: f for f in await RSSRepository(session).get_all()}
        for row in await BangumiRepository(session).list_by_series(series.id):
            if subgroup not in (None, row.mikan_subgroup_id):
                continue
            own = feeds.get(row.rss_id)
            foreign = (
                own is not None and is_my_bangumi_url(own.url)
                and not same_my_bangumi_account(own.url, rss_url)
            )
            if row.id in revived:
                if foreign:
                    # Another account's MyBangumi feed must not download what
                    # this account subscribed.
                    row.rss_id = None
            elif foreign and not row.deleted:
                skipped.append(row.id)
    refreshed = feed_id if feed is not None and feed.enabled else None
    return {"aggregate_rss_id": feed_id, "refresh_rss_id": refreshed, "skipped_bangumi_ids": skipped}, NOTHING


async def _unsubscribe_here(
    session: AsyncSession, account: MikanAccountClient, command: OpenCommand
) -> tuple[dict[str, Any], Owed]:
    """Keep or bury the command's cards, all of them or none."""
    ids = _card_ids(command)
    if not await _as_the_owner_saw(session, account, command):
        await _give_up(session, command, _local_changed(command))
    if not _drops_files(command):
        await BangumiRepository(session).stop_kept_many(ids)
        return {"kept_bangumi_ids": ids, "deleted_bangumi_ids": []}, NOTHING
    try:
        owed = await bury_cards(session, ids)
    except CardsHeld as held:
        if held.answer.error_type == "relocating":
            # None ran when the owner asked: they edited the card since.
            await _give_up(session, command, _local_changed(command))
        raise _did(
            command, "op_in_flight", 409,
            "its files are still being moved or removed, so its card stays for now. AutoBangumi "
            "finishes this by itself once that is done; if it waits for you, answer it under "
            "Needs you first.",
            "它的文件还在搬移或删除中，所以卡片暂时保留。等那边完成后 AutoBangumi 会自动处理完；"
            "如果它在「需要处理」中等你决定，请先处理。",
            pending_bangumi_ids=ids,
        ) from None
    return {"kept_bangumi_ids": [], "deleted_bangumi_ids": ids}, owed


async def _as_the_owner_saw(session: AsyncSession, account: MikanAccountClient, command: OpenCommand) -> bool:
    """The command's cards are the ones the owner saw, at the same versions,
    not merged away and still fed by the account, and the subgroup has no
    other card of the account the owner did not see."""
    ids = _card_ids(command)
    rows = await _fresh(session, ids)
    if _seen(rows) != command.local["cards"]:
        return False
    account_rss_url = account.snapshot().my_bangumi_rss_url
    for row in rows:
        feed = await _feed_of(session, row.rss_id, row.rss_link)
        if feed is None or not same_my_bangumi_account(feed.url, account_rss_url):
            return False
        if await BangumiRepository(session).is_merged_loser(row.id):
            return False
    seen = {*ids, *command.local["others"]}
    return all(
        row.bangumi_id in seen
        for row in await _mikan_unsubscribe_rows(session, command.mikan_bangumi_id, command.mikan_subgroup_id)
    )


# ------------------------------------------------------- finishing what is open


async def finish_commands(session: AsyncSession, account: MikanAccountClient) -> None:
    """Finish the commands no request is working on any more, by what Mikan
    shows this login now (module docstring). What Mikan does not say waits
    until it is ``_due`` again, and what a file operation still holds for the
    next call."""
    async with serialized(session):
        at, login_id = _now(), account.login_id
        commands = MikanCommandRepository(session)
        await commands.forget_requests(at - NEVER_DONE_AFTER)
        waiting = [
            command for command in await commands.list()
            if command.login_id == login_id and command.id not in _running and _due(command, at)
            and not (_drops_files(command) and await held_answer(session, _card_ids(command)))
        ]
        await session.commit()
    for command in waiting:
        _looked[command.id] = at
        try:
            await _finish(session, account, command)
        except (MikanAccountError, ServiceError) as exc:
            code = exc.code if isinstance(exc, MikanAccountError) else exc.error_code
            logger.info("[Subscription] Mikan command %s of show %s: %s", command.id, command.mikan_bangumi_id, code)


async def _finish(session: AsyncSession, account: MikanAccountClient, command: OpenCommand) -> None:
    """Compare what the owner wanted with what Mikan shows now, and do the
    difference."""
    asked_at = _now()
    on_mikan = await account.subscription_of(
        command.mikan_bangumi_id, command.mikan_subgroup_id, login_id=command.login_id)
    if on_mikan is None:
        return
    if on_mikan == command.wanted.value:
        await _do_here(session, account, command, asked_at)
        if command.owes_local_half:
            logger.info(
                "[Subscription] Mikan had %s show %s; finished here", command.wanted.value, command.mikan_bangumi_id)
        return
    async with serialized(session):
        commands = MikanCommandRepository(session)
        older = await commands.older_requests(command)
        if any(_may_arrive(request.sent_at, asked_at) for request in (command, *older)):
            return
        undone = any(request.wanted is not command.wanted for request in older)
        if not undone:
            await commands.end(command.id)
        await session.commit()
    if undone:
        logger.info(
            "[Subscription] Mikan does not have show %s %s after an older request; asking again",
            command.mikan_bangumi_id, command.wanted.value)
        await _send_and_finish(session, account, command)
    else:
        logger.info("[Subscription] Mikan never %s show %s; given up", command.wanted.value, command.mikan_bangumi_id)


async def open_commands(session: AsyncSession, account: MikanAccountClient) -> list[dict[str, Any]]:
    """What the owner asked of Mikan and is not finished, for the WebUI.

    - ``finishes_itself``: AutoBangumi goes on without the owner; False: the
      login it was asked under is gone or does not work, so the owner ends
      it: with their next choice for the show, or with ``stop_following``.
    - ``takes_long``: it is still open after ``TAKES_LONG``, so the owner may
      end it too.
    - ``in_force_here``: the local half is done, and Mikan is only checked
      once more.
    - ``asks_again``: Mikan did an older opposite request or may still do
      it; Mikan is asked again when it does not have this choice after
      that."""
    commands = MikanCommandRepository(session)
    found = []
    for command in await commands.list():
        older = await commands.older_requests(command)
        series = await SeriesRepository(session).get_by_mikan_id(command.mikan_bangumi_id)
        found.append({
            "id": command.id,
            "mikan_bangumi_id": command.mikan_bangumi_id,
            "subgroup_id": command.mikan_subgroup_id,
            "title": series.canonical_title if series is not None else None,
            "wanted": command.wanted.value,
            "bangumi_ids": _card_ids(command),
            "finishes_itself": _finishes_itself(account, command),
            "takes_long": _takes_long(command),
            "in_force_here": command.state is MikanCommandState.IN_FORCE,
            "asks_again": any(request.wanted is not command.wanted for request in older),
        })
    return found


def _finishes_itself(account: MikanAccountClient, command: OpenCommand) -> bool:
    return command.id in _running or (
        account.snapshot().state == "logged_in" and account.login_id == command.login_id)


def _takes_long(command: OpenCommand) -> bool:
    return command.id not in _running and _now() - command.created_at >= TAKES_LONG


async def stop_following(session: AsyncSession, account: MikanAccountClient, command_id: int) -> None:
    """The owner takes a command that no longer finishes by itself, or takes
    long, off the list: it ends, and nothing else changes here or on Mikan.
    One that is over already stays so (an id is never used again)."""
    async with serialized(session):
        commands = MikanCommandRepository(session)
        if any(
            c.id == command_id and _finishes_itself(account, c) and not _takes_long(c)
            for c in await commands.list()
        ):
            raise ServiceError(
                409, "still_followed",
                "AutoBangumi still finishes this change by itself, so it stays on the list. Nothing was changed.",
                "AutoBangumi 仍会自动处理完这次变更，所以它保留在列表中。未做任何改动。",
            )
        await commands.end(command_id)
        await session.commit()


async def unsubscribe_shown(session: AsyncSession, bangumi_id: int) -> Optional[Shown]:
    """What the unsubscribe dialog of ``bangumi_id`` shows: the card, and
    its feed with the feed's cards when the card has a feed of its own or
    a shared one. None when the card is gone."""
    source = await describe_source(session, bangumi_id)
    if source is None:
        return None
    feed_source = source.kind in (SourceKind.SINGLE_RSS, SourceKind.SHARED_RSS)
    return await shown_check.shown_now(
        session, cards=[bangumi_id], feeds=[source.rss_id] if feed_source else [],
    )


async def unsubscribe_card(
    session: AsyncSession,
    account: MikanAccountClient,
    bangumi_id: int,
    *,
    keep_bangumi: bool = True,
    confirm_shared_rss: bool = False,
    confirmed_bangumi_keys: Optional[list[str]] = None,
    manual_mikan_url: Optional[str] = None,
    shown: Optional[Shown],
) -> dict[str, Any]:
    """Stop where ``bangumi_id``'s episodes come from (Mikan, its own feed
    or a shared feed). ``shown``: the card (and its feed, for a feed
    source) as the owner's page showed it; nothing is sent to Mikan and
    nothing changes unless it is still that (``services/shown.py``)."""
    async with serialized(session):
        source, identity = await _card_to_unsubscribe(session, bangumi_id, keep_bangumi)
        command = None
        if source.kind == SourceKind.MIKAN_AGGREGATE:
            login_id = _login_for(account, source.feed_url)
            mikan_bangumi_id, subgroup_id = _mikan_target(source, manual_mikan_url)
            await shown_check.require(session, shown, cards=[bangumi_id])
            command = await _ask_unsubscribe(
                session, login_id=login_id, mikan_bangumi_id=mikan_bangumi_id, subgroup_id=subgroup_id,
                keep_bangumi=keep_bangumi, targets=[bangumi_id])

    # A feed source checks what the page showed in its own turn
    # (``_stop_feed``), after telling the owner which cards share the feed.
    if command is not None:
        done = await _send_and_finish(session, account, command)
        return {"kind": source.kind.value, "remote": command.wanted.value, "rss_deleted": False, **done}

    if source.kind in (SourceKind.SINGLE_RSS, SourceKind.SHARED_RSS):
        if source.kind == SourceKind.SHARED_RSS and not (confirm_shared_rss and confirmed_bangumi_keys):
            raise ServiceError(
                409, "shared_rss_confirm_required",
                "This RSS feeds other bangumi too. Confirm to remove the whole feed.",
                "这个 RSS 还供应其他番剧，确认后才会移除整条 RSS。",
                {"shared_bangumis": source.shared_bangumis, "rss_id": source.rss_id},
            )
        result = await _stop_feed(session, source, identity, keep_bangumi, confirmed_bangumi_keys, shown)
        return {"kind": source.kind.value, "remote": "skipped", **result}

    if source.kind == SourceKind.OTHER_AGGREGATE:
        raise ServiceError(
            400, "unsupported_source",
            "This bangumi comes from an aggregate feed that is not Mikan's; AutoBangumi cannot unsubscribe it there.",
            "这部番来自非 Mikan 的聚合 RSS，AutoBangumi 无法替你退订。",
            {"kind": source.kind.value},
        )
    raise ServiceError(
        400, "no_source",
        "This bangumi has no RSS feed; there is nothing to unsubscribe.",
        "这部番没有对应的 RSS，没有可取消的订阅。",
        {"kind": source.kind.value},
    )


async def _card_to_unsubscribe(
    session: AsyncSession, bangumi_id: int, keep_bangumi: bool
) -> tuple[SubscriptionSource, CardIdentity]:
    """The card and its source, unless this card cannot be unsubscribed
    now, whatever feeds it."""
    source = await describe_source(session, bangumi_id)
    if source is None:
        raise _not_found(bangumi_id)
    bangumi_repo = BangumiRepository(session)
    if await bangumi_repo.is_merged_loser(bangumi_id):
        raise ServiceError(
            409, "merged_loser",
            "This bangumi was merged into another one; unsubscribe that one, or undo the merge first.",
            "这部番已合并到其他番剧，请对合并后的番剧取消订阅，或先撤销合并。",
        )
    if not keep_bangumi and (held := await held_answer(session, [bangumi_id])):
        # Dropping the card deletes its files: never while an operation
        # still moves them, and nothing is sent to Mikan.
        raise _held(held)
    row = await bangumi_repo.get_by_id(bangumi_id)
    if row.deleted and row.mikan_subgroup_id is not None:
        enabled = await bangumi_repo.get_by_series_and_subgroup(row.series_id, row.mikan_subgroup_id)
        if enabled is not None:
            raise ServiceError(
                409, "enabled_duplicate",
                "Another, enabled card downloads this show; unsubscribe on that card.",
                "另一张启用中的卡片在追这部番，请在那张卡片上取消订阅。",
                {"bangumi_id": enabled.id},
            )
    return source, CardIdentity.of(row)


def _mikan_target(source: SubscriptionSource, manual_mikan_url: Optional[str]) -> tuple[int, int]:
    """The show and subgroup to unsubscribe on Mikan."""
    mikan_bangumi_id, subgroup_id = source.mikan_bangumi_id, source.mikan_subgroup_id
    if not (mikan_bangumi_id and subgroup_id) and manual_mikan_url:
        parsed = parse_canonical_bangumi_url(manual_mikan_url)
        if parsed is None:
            raise ServiceError(
                422, "invalid_mikan_url",
                "Paste a Mikan URL of the form https://mikanani.me/Home/Bangumi/<id>#<subgroup>.",
                "请贴上 https://mikanani.me/Home/Bangumi/<id>#<字幕组> 格式的 Mikan 链接。",
            )
        mikan_bangumi_id = mikan_bangumi_id or parsed[0]
        subgroup_id = subgroup_id or parsed[1]
    if not (mikan_bangumi_id and subgroup_id):
        raise ServiceError(
            422, "mikan_ids_missing",
            "Cannot tell which Mikan bangumi and subgroup this is; paste its Mikan URL.",
            "无法确定对应的 Mikan 番剧与字幕组，请贴上它的 Mikan 链接。",
        )
    return mikan_bangumi_id, subgroup_id


# ------------------------------------------------------------ Mikan page side


async def my_bangumi_feeds(session: AsyncSession) -> list[RSSItem]:
    return [feed for feed in await RSSRepository(session).get_all_aggregate() if is_my_bangumi_url(feed.url)]


def bound_feed(feeds: list[RSSItem], my_bangumi_rss_url: Optional[str]) -> Optional[RSSItem]:
    """The account's aggregate feed: the one with its token. None while the
    account's feed is not known: the only MyBangumi feed may be another
    account's."""
    for feed in feeds:
        if same_my_bangumi_account(feed.url, my_bangumi_rss_url):
            return feed
    return None


_background: set[asyncio.Task] = set()


def schedule_feed_refresh(rss_id: int) -> None:
    """Refresh one feed in the background, like ``POST /rss/refresh/{id}``."""

    async def _run() -> None:
        from module.scheduler.jobs.rss_refresh import (
            run_refresh_once,
            try_acquire_refresh_lock,
        )

        lock = await try_acquire_refresh_lock()
        if lock is None:
            logger.info("[Subscription] A refresh is running; feed %s refreshes on its next tick", rss_id)
            return
        try:
            await run_refresh_once(rss_id=rss_id)
        except Exception:
            logger.exception("[Subscription] Background refresh of feed %s failed", rss_id)
        finally:
            lock.release()

    task = asyncio.create_task(_run())
    _background.add(task)
    task.add_done_callback(_background.discard)


async def mikan_subscribe(
    session: AsyncSession,
    account: MikanAccountClient,
    *,
    mikan_bangumi_id: int,
    subgroup_id: Optional[int],
    language: int,
    trigger_refresh: bool,
    subgroup_name: Optional[str] = None,
) -> dict[str, Any]:
    """Subscribe on Mikan, then bring the show's tombstones back on, fed by
    this account's MyBangumi feed (the owner changed their mind). Only the
    cards it revives change: an enabled card of the show another feed
    downloads stays as it is (``skipped_bangumi_ids``)."""
    async with serialized(session):
        login_id, _ = _login_of(account)
        series = await SeriesRepository(session).get_by_mikan_id(mikan_bangumi_id)
        tombstones = await revivable(session, series.id, subgroup_id) if series is not None else {}
        command = await _ask(
            session, login_id=login_id, mikan_bangumi_id=mikan_bangumi_id, mikan_subgroup_id=subgroup_id,
            wanted=MikanWanted.SUBSCRIBED,
            local={"group_name": subgroup_name, "language": language, "cards": _seen(tombstones.values())})
    done = await _send_and_finish(session, account, command)
    refresh_rss_id = done.pop("refresh_rss_id")
    scheduled = bool(trigger_refresh and refresh_rss_id is not None)
    if scheduled:
        schedule_feed_refresh(refresh_rss_id)
    return {"remote": command.wanted.value, "refresh_scheduled": scheduled, **done}


async def _mikan_unsubscribe_rows(
    session: AsyncSession, mikan_bangumi_id: int, subgroup_id: Optional[int]
) -> list:
    return [
        row for row in await BangumiRepository(session).mikan_rules([mikan_bangumi_id])
        if (subgroup_id is None or row.mikan_subgroup_id == subgroup_id)
        and not row.unsubscribed
        and classify_feed(row.rss_aggregate, row.rss_url, 0) == SourceKind.MIKAN_AGGREGATE
    ]


async def mikan_unsubscribe_cards(
    session: AsyncSession, mikan_bangumi_id: int, subgroup_id: Optional[int]
) -> list[int]:
    """The cards ``mikan_unsubscribe`` of this show and subgroup looks at:
    the Mikan page shows them, with their versions, as its ``Shown``."""
    return [row.bangumi_id for row in await _mikan_unsubscribe_rows(session, mikan_bangumi_id, subgroup_id)]


def _cards_of_account(rows: Iterable, account_rss_url: Optional[str]) -> list[int]:
    """Of ``_mikan_unsubscribe_rows``, the cards an unsubscribe by the
    account with this MyBangumi feed acts on."""
    return [row.bangumi_id for row in rows if same_my_bangumi_account(row.rss_url, account_rss_url)]


async def mikan_unsubscribe_downloads(
    session: AsyncSession, account: MikanAccountClient, mikan_bangumi_id: int, subgroup_id: Optional[int]
) -> int:
    """How many downloads ``mikan_unsubscribe`` of this show and subgroup by
    the saved login takes away when it keeps no card."""
    rows = await _mikan_unsubscribe_rows(session, mikan_bangumi_id, subgroup_id)
    return await count_cards_downloads(session, _cards_of_account(rows, account.snapshot().my_bangumi_rss_url))


async def mikan_unsubscribe(
    session: AsyncSession,
    account: MikanAccountClient,
    *,
    mikan_bangumi_id: int,
    subgroup_id: Optional[int],
    keep_bangumi: bool,
    shown: Optional[Shown],
) -> dict[str, Any]:
    """Unsubscribe on Mikan, then handle the rules this account's MyBangumi
    feed built for it, all in one change. Single-feed rules, and rules of
    another account's MyBangumi feed, are left alone
    (``skipped_bangumi_ids``). ``shown``: the show's cards as the Mikan
    page showed them (``mikan_unsubscribe_cards``); nothing is sent and
    nothing changes unless they are still those."""
    async with serialized(session):
        rows = await _mikan_unsubscribe_rows(session, mikan_bangumi_id, subgroup_id)
        await shown_check.require(session, shown, cards=[row.bangumi_id for row in rows])
        login_id, rss_url = _login_of(account)
        targets = _cards_of_account(rows, rss_url)
        if not keep_bangumi and (held := await held_answer(session, targets)):
            raise _held(held)
        command = await _ask_unsubscribe(
            session, login_id=login_id, mikan_bangumi_id=mikan_bangumi_id, subgroup_id=subgroup_id,
            keep_bangumi=keep_bangumi, targets=targets)
    done = await _send_and_finish(session, account, command)
    skipped = [row.bangumi_id for row in rows if row.bangumi_id not in targets]
    return {"remote": command.wanted.value, "skipped_bangumi_ids": skipped, **done}
