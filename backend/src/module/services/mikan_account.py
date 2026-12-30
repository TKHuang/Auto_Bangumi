"""The Mikan account panel: status, login, test, logout and binding the
account's MyBangumi feed (design §3 B, v3 D1).

No answer carries the password, a cookie or the whole MyBangumi token; the
token shows only as its last 4 characters."""
from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import serialized
from module.mikan.account_client import (
    LOGIN_REQUIRED,
    MikanAccountClient,
    MikanAccountError,
)
from module.mikan.session_store import mask_my_bangumi_url, token_tail
from module.repositories.rss import RSSRepository
from module.services import subscription
from module.services.mikan_errors import ServiceError, remote_error
from module.services.subscription import bound_feed, my_bangumi_feeds, open_commands

logger = logging.getLogger(__name__)

_BOUND_FEED_NAME = "Mikan 我的番组"


async def account_status(session: AsyncSession, account: MikanAccountClient) -> dict[str, Any]:
    snap = account.snapshot()
    feed = None
    if snap.state != "logged_out":
        feed = bound_feed(await my_bangumi_feeds(session), snap.my_bangumi_rss_url)
    return {
        "state": snap.state,
        "username": snap.username,
        "site": snap.base_url,
        "my_bangumi_rss_url_display": mask_my_bangumi_url(snap.my_bangumi_rss_url),
        "token_tail": token_tail(snap.my_bangumi_rss_url),
        "last_verified_at": snap.last_verified_at,
        "last_error": snap.last_error,
        "bound_rss": (
            {"rss_id": feed.id, "name": feed.name, "enabled": bool(feed.enabled)}
            if feed is not None
            else None
        ),
        "open_commands": await open_commands(session, account),
    }


def _credentials(body: Any) -> tuple[str, str]:
    if not isinstance(body, dict):
        body = {}
    username = body.get("username")
    password = body.get("password")
    if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
        raise ServiceError(
            422, "invalid_credentials_body",
            "Send a JSON body with a username and a password.",
            "请提供用户名与密码。",
        )
    return username.strip(), password


async def login(session: AsyncSession, account: MikanAccountClient, body: Any) -> dict[str, Any]:
    username, password = _credentials(body)
    try:
        await account.login(username, password)
    except MikanAccountError as exc:
        raise remote_error(exc) from None
    finally:
        del password
    return await account_status(session, account)


async def test(session: AsyncSession, account: MikanAccountClient) -> dict[str, Any]:
    try:
        await account.verify()
    except MikanAccountError as exc:
        raise remote_error(exc, account=await account_status(session, account)) from None
    return await account_status(session, account)


async def logout(session: AsyncSession, account: MikanAccountClient) -> dict[str, Any]:
    await account.logout()
    return await account_status(session, account)


async def stop_following(session: AsyncSession, account: MikanAccountClient, command_id: int) -> dict[str, Any]:
    await subscription.stop_following(session, account, command_id)
    return await account_status(session, account)


async def bind_rss(session: AsyncSession, account: MikanAccountClient) -> dict[str, Any]:
    """Add the account's MyBangumi feed as an aggregate feed, or enable the
    one already added. The token never leaves the backend. Only while the
    login the URL came from is still logged in when the change runs: a
    logout or another login meanwhile adds nothing."""
    login_id = account.login_id
    snap = account.snapshot()
    if login_id is None:
        raise remote_error(MikanAccountError(LOGIN_REQUIRED, ""))
    url: Optional[str] = snap.my_bangumi_rss_url
    if not url:
        try:
            url = (await account.verify()).my_bangumi_rss_url
        except MikanAccountError as exc:
            raise remote_error(exc) from None
    if not url:
        raise ServiceError(
            409, "mikan_rss_url_unknown",
            "Could not find the account's MyBangumi RSS on Mikan.",
            "在 Mikan 上找不到这个账号的「我的番组」RSS。",
        )
    rss_repo = RSSRepository(session)
    async with serialized(session):
        if account.login_id != login_id:
            raise ServiceError(
                409, "local_changed",
                "The Mikan login changed meanwhile; no feed was added. Reload and try again.",
                "期间 Mikan 登录已变更，未添加任何 RSS。请重新加载后重试。",
            )
        feed = bound_feed(await my_bangumi_feeds(session), url)
        created = False
        if feed is None:
            feed = await rss_repo.create({
                "url": url, "name": _BOUND_FEED_NAME, "aggregate": True,
                "parser": "mikan", "enabled": True,
            })
            created = True
        elif not feed.enabled:
            await rss_repo.enable(feed.id)
        rss_id = feed.id
        await session.commit()
    logger.info("[Mikan] Bound the MyBangumi feed as RSS %s (created=%s)", rss_id, created)
    status = await account_status(session, account)
    return {"rss_id": rss_id, "created": created, "enabled": True, "account": status}
