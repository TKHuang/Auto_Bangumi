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
  (``bury_rule``): a hidden tombstone, so items MyBangumi still holds never
  build it again. ``mikan_subscribe`` lifts the tombstones of the show it
  subscribes.
- Single feed: never calls Mikan. Keep: detach and disable the bangumi, then
  delete the feed row. Delete: delete the feed with its bangumi and files.
- Shared feed: as single, for every sibling, only with
  ``confirm_shared_rss`` and the list of cards the user confirmed.

Mikan is called outside the change queue (``mutation()``) with no SQLite
write pending. The login the card was checked against is the one Mikan is
called with and the one still logged in when Mikan answered (``_Ticket``:
the account's epoch and its MyBangumi URL, taken together); a login or
logout in between stops the request before it is sent, or leaves
everything local as it was after it (409 ``local_changed`` with what Mikan
did). Everything local is one change inside ``mutation()``: the card is
read again and must be the card the user acted on (``CardIdentity``: the
id, its creation time, show, subgroup and feed, not merged away) and its
feed still the account's; a feed's cards must be exactly the ones the user
confirmed, by ``CardIdentity.key`` (an id alone may name another card by
now: SQLite reuses ids). When anything changed, nothing local happens
(409 ``local_changed`` or a new confirmation).
"""
from __future__ import annotations

import asyncio
import itertools
import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.keyed_locks import KeyedLocks
from module.concurrency.mutation import changing, lane_if, serialized
from module.domain.models.rss import RSSItem
from module.domain.models.torrent import Torrent
from module.mikan.account_client import (
    AUTH_FAILED,
    LOGIN_REQUIRED,
    SITE_CHANGED,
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
from module.repositories.rss import RSSRepository
from module.repositories.series import SeriesRepository
from module.repositories.torrent import TorrentRepository
from module.services import shown as shown_check
from module.services.bangumi_rules import bury_rule, owned_hashes, revive_for_subscribe
from module.services.downloader.interface import DownloaderRefused
from module.services.mikan_errors import ServiceError, remote_error
from module.services.relocate import relocating_cards_of, relocating_refusal
from module.services.rss_feeds import delete_feed_of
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
    torrent_repo = TorrentRepository(session)
    bangumi = await bangumi_repo.get_by_id(bangumi_id)
    if bangumi is None:
        return None
    feed = await _feed_of(session, bangumi.rss_id, bangumi.rss_link)
    sibling_ids: list[int] = []
    if feed is not None and not feed.aggregate:
        sibling_ids = [i for i in await rss_repo.cascade_bangumi_ids(feed.id) if i != bangumi.id]
    kind = classify_feed(feed.aggregate if feed else None, feed.url if feed else None, len(sibling_ids))

    siblings = await bangumi_repo.get_by_ids(sibling_ids) if sibling_ids else {}
    shared = _shared_json(
        bangumi.id, {bangumi.id: bangumi, **siblings}
    ) if kind == SourceKind.SHARED_RSS else []

    if kind in (SourceKind.SINGLE_RSS, SourceKind.SHARED_RSS):
        owned = len(await rss_repo.collect_cascade_hashes(feed.id))
    else:
        owned = len(await owned_hashes(torrent_repo, bangumi))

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


def _local_changed(remote: str) -> ServiceError:
    return ServiceError(
        409, "local_changed",
        "The card changed while Mikan answered (deleted, merged, or moved to another feed). "
        "Nothing local was changed; reload and check it.",
        "等待 Mikan 回应期间这张卡片已变动（被删除、合并或改了来源），本地没有做任何改动，请重新加载后确认。",
        {"remote": remote},
    )


@dataclass(frozen=True)
class _Ticket:
    """The login a request was checked against: its epoch and its
    MyBangumi URL, read together (no await between them)."""

    epoch: int
    rss_url: Optional[str]

    @classmethod
    def now(cls, account: MikanAccountClient) -> "_Ticket":
        return cls(account.epoch, account.snapshot().my_bangumi_rss_url)

    def still_current(self, account: MikanAccountClient) -> bool:
        return account.epoch == self.epoch


def _login_changed(remote: str) -> ServiceError:
    return ServiceError(
        409, "local_changed",
        f"Mikan {remote} the show, but the Mikan login changed while it answered. "
        "Nothing local was changed; reload and check it.",
        "Mikan 已处理这部番，但等待回应期间 Mikan 登录已变更，本地没有做任何改动，请重新加载后确认。",
        {"remote": remote},
    )


_targets = KeyedLocks()
_intents: dict[int, int] = {}
_arrivals = itertools.count(1)


def _arrived() -> int:
    """The order a subscribe or unsubscribe request arrived in. Taken as
    its first step, before anything can wait, so a request that arrived
    later always has the larger number, however long the earlier one
    spends reading its card (Wave 3B H3)."""
    return next(_arrivals)


@dataclass(frozen=True)
class _Intent:
    """The owner's latest subscribe or unsubscribe of one Mikan show. Each
    request takes its number when it arrives (``_arrived``) and registers
    it for its show once it knows the show; the requests of one show run
    one after another (``_one_show``), and a request whose number is not
    the latest of its show, when it is registered, when it is sent or when
    its local step starts, leaves everything as it is: the owner asked
    again later, and the later request decides. An older number never
    replaces a newer one."""

    show: int
    version: int

    @classmethod
    def new(cls, show: int, arrived: int) -> "_Intent":
        _intents[show] = max(_intents.get(show, 0), arrived)
        return cls(show, arrived)

    def latest(self) -> bool:
        return _intents.get(self.show) == self.version


def _one_show(show: int):
    """The Mikan commands of one show, one at a time, each through its
    local step. Taken before the lane and the queue."""
    return _targets.hold([show])


def _superseded(remote: str) -> ServiceError:
    if remote == "skipped":
        return ServiceError(
            409, "superseded",
            "A newer subscribe or unsubscribe of this show came in before this one was sent "
            "to Mikan. Nothing was changed; the newer one decides.",
            "送出前已收到这部番较新的订阅或退订操作，未做任何改动，以较新的操作为准。",
            {"remote": remote},
        )
    return ServiceError(
        409, "superseded",
        f"Mikan {remote} the show, but a newer subscribe or unsubscribe of it came in "
        "meanwhile. Nothing local was changed; the newer one decides.",
        "Mikan 已处理这部番，但期间又收到这部番较新的订阅或退订操作，本地没有做任何改动，以较新的操作为准。",
        {"remote": remote},
    )


def _still_yours(account: MikanAccountClient, ticket: "_Ticket", intent: Optional[_Intent], remote: str) -> None:
    """Inside the queue turn of a local step: the login Mikan acted for is
    still the one logged in, and the owner did not ask again meanwhile."""
    if not ticket.still_current(account):
        raise _login_changed(remote)
    if intent is not None and not intent.latest():
        raise _superseded(remote)


def _account_gate(account: MikanAccountClient, feed_url: Optional[str]) -> _Ticket:
    """The login, unless it cannot act for the card's MyBangumi feed."""
    ticket = _Ticket.now(account)
    snap = account.snapshot()
    if snap.state == "logged_out":
        raise remote_error(MikanAccountError(LOGIN_REQUIRED, "Log in to Mikan first"))
    if snap.state == "site_changed":
        raise remote_error(MikanAccountError(SITE_CHANGED, "Log in to the new Mikan site"))
    if snap.state == "auth_failed":
        raise remote_error(MikanAccountError(AUTH_FAILED, "Mikan rejected the saved password"))
    if not same_my_bangumi_account(feed_url, snap.my_bangumi_rss_url):
        raise ServiceError(
            409, "mikan_account_mismatch",
            "This card's MyBangumi RSS is not the feed of the Mikan account logged in now "
            "(or that account's feed is not known yet). Nothing was changed. Log in to the "
            "account that owns it, or bind this account's MyBangumi RSS in Settings.",
            "这张卡片的「我的番组」RSS 不属于目前登录的 Mikan 账号（或还不知道这个账号的 RSS），"
            "未做任何改动。请登录拥有它的账号，或到设置绑定这个账号的「我的番组」RSS。",
        )
    return ticket


def _not_found(bangumi_id: int) -> ServiceError:
    return ServiceError(
        404, "bangumi_not_found",
        f"Bangumi {bangumi_id} not found.", f"找不到番剧 {bangumi_id}。",
    )


async def _local_bury_rule(
    session: AsyncSession, bangumi_id: int, remote: str, identity: Optional[CardIdentity] = None,
    progress: Optional[dict[str, Any]] = None,
) -> None:
    try:
        result = await bury_rule(session, bangumi_id, identity.matches if identity else None)
    except (DownloaderRefused, TimeoutError):
        await session.rollback()
        logger.warning("[Subscription] The downloader did not confirm deleting bangumi %s's files", bangumi_id)
        raise ServiceError(
            502, "downloader_failed",
            "Unsubscribed on Mikan, but the downloader did not confirm deleting the card's files. "
            "The card and its records were kept; reload to see what is left, then retry.",
            "已在 Mikan 退订，但下载器未确认删除卡片的文件。卡片及其记录已保留，请重新加载查看后重试。",
            {"remote": remote, "local_state": "unknown", **(progress or {})},
        ) from None
    except Exception as exc:
        await session.rollback()
        logger.exception("[Subscription] Deleting bangumi %s after unsubscribe failed", bangumi_id)
        raise ServiceError(
            500, "local_failed",
            f"Unsubscribed on Mikan, but deleting the card's files failed: {type(exc).__name__}. "
            "Some files may already be gone; reload to see what is left, then retry.",
            f"已在 Mikan 退订，但删除卡片的文件失败：{type(exc).__name__}。部分文件可能已删除，"
            "请重新加载查看剩下的内容后重试。",
            {"remote": remote, **(progress or {})},
        ) from None
    if result.error_type == "card_changed":
        raise _local_changed(remote)
    if result.error_type == "relocating":
        raise ServiceError(409, "relocating", result.msg_en, result.msg_zh, {"remote": remote, **(progress or {})})
    if not result.status and result.status_code != 404:
        raise ServiceError(
            500, "local_failed", result.msg_en, result.msg_zh, {"remote": remote, **(progress or {})}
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
    async with lane_if(not keep_bangumi), serialized(session):
        rss_repo = RSSRepository(session)
        feed = await rss_repo.get_by_id(rss_id)
        if feed is None or feed.url != source.feed_url:
            raise _local_changed("skipped")
        member_ids = await rss_repo.cascade_bangumi_ids(rss_id)
        members = await BangumiRepository(session).get_by_ids(member_ids)
        keys = {CardIdentity.of(row).key for row in members.values()}
        if not identity.matches(members.get(identity.bangumi_id)):
            raise _local_changed("skipped")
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
        if not keep_bangumi and (moving := await relocating_cards_of(session, member_ids)):
            refusal = relocating_refusal(moving)
            raise ServiceError(409, "relocating", refusal.msg_en, refusal.msg_zh)
        if keep_bangumi:
            kept = await rss_repo.delete_keeping_bangumi(rss_id)
            await BangumiRepository(session).stop_kept_many(kept)
            await session.commit()
            return {"rss_deleted": True, "kept_bangumi_ids": kept, "deleted_bangumi_ids": []}
        try:
            await delete_feed_of(session, rss_id, delete_files=True, only=set(member_ids))
        except (Exception, TimeoutError) as exc:
            await session.rollback()
            logger.exception("[Subscription] Deleting feed %s with its files failed", rss_id)
            raise ServiceError(
                502, "downloader_failed",
                f"Deleting the files failed: {type(exc).__name__}. The feed and its cards are still "
                "here, but some files may already be gone; reload to see what is left, then retry.",
                f"删除文件失败：{type(exc).__name__}。RSS 与卡片都还在，但部分文件可能已删除，"
                "请重新加载查看剩下的内容后重试。",
                {"local_state": "unknown"},
            ) from None
        return {"rss_deleted": True, "kept_bangumi_ids": [], "deleted_bangumi_ids": member_ids}


async def _act_for_account(
    session: AsyncSession,
    account: MikanAccountClient,
    identity: CardIdentity,
    ticket: _Ticket,
    keep_bangumi: bool,
    remote: str,
    progress: Optional[dict[str, Any]] = None,
    intent: Optional[_Intent] = None,
) -> None:
    """Keep or bury the card as one change, only while the login Mikan
    acted for is still logged in, the owner did not ask again meanwhile
    (``intent``) and the feed is still that login's MyBangumi feed; a bury
    deletes files, so it runs in the downloader lane."""
    rss_id = identity.rss_id
    async with changing(session, cards=[identity.bangumi_id], downloader=not keep_bangumi):
        _still_yours(account, ticket, intent, remote)
        feed = await RSSRepository(session).get_by_id(rss_id) if rss_id is not None else None
        if feed is None or not same_my_bangumi_account(feed.url, ticket.rss_url):
            await session.rollback()
            raise _local_changed(remote)
        if keep_bangumi:
            await _keep_card(session, identity, remote)
        else:
            await _local_bury_rule(session, identity.bangumi_id, remote, identity, progress)


async def _keep_card(session: AsyncSession, identity: CardIdentity, remote: str) -> None:
    """Detach and disable the card, if it is still the one the user meant.
    Inside ``mutation()``."""
    repo = BangumiRepository(session)
    row = await repo.get_by_id(identity.bangumi_id, fresh=True)
    if (
        not identity.matches(row)
        or await repo.is_merged_loser(identity.bangumi_id)
        or not await repo.stop_kept(identity.bangumi_id, row.version)
    ):
        await session.rollback()
        raise _local_changed(remote)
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
    arrived = _arrived()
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
    if not keep_bangumi and (moving := await relocating_cards_of(session, [bangumi_id])):
        # Dropping the card deletes its files: never while a RELOCATE moves
        # them, and nothing is sent to Mikan.
        refusal = relocating_refusal(moving)
        raise ServiceError(409, "relocating", refusal.msg_en, refusal.msg_zh)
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
    identity = CardIdentity.of(row)

    if source.kind == SourceKind.MIKAN_AGGREGATE:
        ticket = _account_gate(account, source.feed_url)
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
        # Nothing goes to Mikan unless the page shows the card as it is. A
        # feed source checks in its own turn (``_stop_feed``), after telling
        # the owner which cards share the feed.
        async with serialized(session):
            await shown_check.require(session, shown, cards=[bangumi_id])
        await session.commit()
        remote = "unsubscribed"
        intent = _Intent.new(mikan_bangumi_id, arrived)
        async with _one_show(mikan_bangumi_id):
            if not intent.latest():
                raise _superseded("skipped")
            try:
                await account.unsubscribe_bangumi(mikan_bangumi_id, subgroup_id, epoch=ticket.epoch)
            except MikanAccountError as exc:
                raise remote_error(exc, sent=True) from None
            if not ticket.still_current(account):
                raise _login_changed(remote)
            await _act_for_account(session, account, identity, ticket, keep_bangumi, remote, intent=intent)
        if keep_bangumi:
            local = {"kept_bangumi_ids": [bangumi_id], "deleted_bangumi_ids": []}
        else:
            local = {"kept_bangumi_ids": [], "deleted_bangumi_ids": [bangumi_id]}
        return {"kind": source.kind.value, "remote": remote, "rss_deleted": False, **local}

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
    arrived = _arrived()
    await session.commit()
    ticket = _Ticket.now(account)
    intent = _Intent.new(mikan_bangumi_id, arrived)
    remote = "subscribed"
    async with _one_show(mikan_bangumi_id):
        if not intent.latest():
            raise _superseded("skipped")
        try:
            await account.subscribe_bangumi(mikan_bangumi_id, subgroup_id, language, epoch=ticket.epoch)
        except MikanAccountError as exc:
            raise remote_error(exc, sent=True) from None
        if not ticket.still_current(account):
            raise _login_changed(remote)
        # Everything local is one change: the feed is chosen here, inside
        # it, never from a read before the wait (an edit may have moved it
        # to another account meanwhile).
        async with serialized(session):
            _still_yours(account, ticket, intent, remote)
            # The same login as the subscribe: it may have learned its
            # MyBangumi URL.
            rss_url = account.snapshot().my_bangumi_rss_url
            feed = bound_feed(await my_bangumi_feeds(session), rss_url)
            feed_id = feed.id if feed is not None else None
            skipped: list[int] = []
            series = await SeriesRepository(session).get_by_mikan_id(mikan_bangumi_id)
            if series is not None:
                revived = set(await revive_for_subscribe(
                    session, series.id, subgroup_id, rss_id=feed_id, group_name=subgroup_name,
                    rss_link_of=lambda sg: build_season_rss_url(mikan_bangumi_id, sg),
                ))
                feeds = {f.id: f for f in await RSSRepository(session).get_all()}
                for row in await BangumiRepository(session).list_by_series(series.id):
                    if subgroup_id not in (None, row.mikan_subgroup_id):
                        continue
                    own = feeds.get(row.rss_id)
                    foreign = (
                        own is not None and is_my_bangumi_url(own.url)
                        and not same_my_bangumi_account(own.url, rss_url)
                    )
                    if row.id in revived:
                        if foreign:
                            # Another account's MyBangumi feed must not
                            # download what this account subscribed.
                            row.rss_id = None
                    elif foreign and not row.deleted:
                        skipped.append(row.id)
                await session.commit()
            refresh_rss_id = feed_id if feed is not None and feed.enabled else None
    scheduled = bool(trigger_refresh and refresh_rss_id is not None)
    if scheduled:
        schedule_feed_refresh(refresh_rss_id)
    return {
        "remote": remote,
        "aggregate_rss_id": feed_id,
        "refresh_scheduled": scheduled,
        "skipped_bangumi_ids": skipped,
    }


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
    feed built for it, one card per change. Single-feed rules, and rules of
    another account's MyBangumi feed, are left alone
    (``skipped_bangumi_ids``). ``shown``: the show's cards as the Mikan
    page showed them (``mikan_unsubscribe_cards``); nothing is sent and
    nothing changes unless they are still those."""
    arrived = _arrived()
    async with serialized(session):
        await shown_check.require(
            session, shown, cards=await mikan_unsubscribe_cards(session, mikan_bangumi_id, subgroup_id),
        )
    await session.commit()
    ticket = _Ticket.now(account)
    account_rss_url = ticket.rss_url
    intent = _Intent.new(mikan_bangumi_id, arrived)
    remote = "unsubscribed"
    async with _one_show(mikan_bangumi_id):
        if not intent.latest():
            raise _superseded("skipped")
        try:
            await account.unsubscribe_bangumi(mikan_bangumi_id, subgroup_id, epoch=ticket.epoch)
        except MikanAccountError as exc:
            raise remote_error(exc, sent=True) from None
        if not ticket.still_current(account):
            raise _login_changed(remote)

        async with serialized(session):
            _still_yours(account, ticket, intent, remote)
            repo = BangumiRepository(session)
            rows = await _mikan_unsubscribe_rows(session, mikan_bangumi_id, subgroup_id)
            await shown_check.require(session, shown, cards=[row.bangumi_id for row in rows], remote=remote)
            targets = [row.bangumi_id for row in rows if same_my_bangumi_account(row.rss_url, account_rss_url)]
            skipped = [row.bangumi_id for row in rows if row.bangumi_id not in targets]
            identities = {
                bangumi_id: CardIdentity.of(row)
                for bangumi_id, row in (await repo.get_by_ids(targets)).items()
            }
            await session.commit()
        done: list[int] = []
        changed: list[int] = []
        for target in targets:
            progress = {"done_bangumi_ids": list(done), "pending_bangumi_ids": [t for t in targets if t not in done]}
            try:
                await _act_for_account(
                    session, account, identities[target], ticket, keep_bangumi, remote, progress, intent
                )
            except ServiceError as exc:
                if exc.error_code != "local_changed" or not ticket.still_current(account):
                    raise
                changed.append(target)
                continue
            done.append(target)
    result = {"remote": remote, "skipped_bangumi_ids": skipped, "changed_bangumi_ids": changed}
    if keep_bangumi:
        return {**result, "kept_bangumi_ids": done, "deleted_bangumi_ids": []}
    return {**result, "kept_bangumi_ids": [], "deleted_bangumi_ids": done}
