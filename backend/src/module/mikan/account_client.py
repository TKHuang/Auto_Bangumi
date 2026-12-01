"""The user's Mikan account: login, transparent re-login, subscribe and
unsubscribe (design §4.1 and v3 D1).

Every request that needs the login sends the saved cookies first. When Mikan
answers it with a redirect to ``/Account/Login`` or a 401, the client logs in
again once with the saved username and password, saves the new cookies and
repeats the request once. One ``asyncio.Lock`` serializes the re-login, so
many requests that find the cookies expired at once log in only once.

Only Mikan's explicit refusal of the username or password (the login POST
answers with the login form again, or sets no login cookie) marks the saved
login ``auth_failed``; after that no request logs in again until the user
logs in from the WebUI. A timeout, a DNS failure, a 5xx, a Cloudflare 403/503
or any other answer never sets it, so a flaky network cannot lock the
account out.

Nothing here logs or returns the password, a cookie or the MyBangumi token.
"""
from __future__ import annotations

import asyncio
import html as html_module
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlsplit

import httpx

from module.concurrency.rate_limiter import RateLimiter
from module.mikan.session_store import MikanSession, MikanSessionStore

logger = logging.getLogger(__name__)

LOGIN_REQUIRED = "mikan_login_required"
AUTH_FAILED = "mikan_auth_failed"
UNREACHABLE = "mikan_unreachable"
NOT_SUBSCRIBED = "mikan_not_subscribed"
UNEXPECTED = "mikan_unexpected"

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)
_LOGIN_PATH = "/Account/Login"
_VERIFY_PATH = "/Account/Manage"
_MAX_REDIRECTS = 4
_UNREACHABLE_STATUSES = {403, 408, 425, 429}

_FORM_TOKEN_RE = re.compile(
    r'<input[^>]*name="__RequestVerificationToken"[^>]*value="([^"]+)"', re.IGNORECASE
)
_LOGIN_FORM_RE = re.compile(r'<form[^>]*action="/Account/Login[^"]*"[\s\S]*?</form>', re.IGNORECASE)
_PASSWORD_INPUT_RE = re.compile(r'<input[^>]*type="password"[^>]*name="Password"', re.IGNORECASE)
_MY_BANGUMI_RE = re.compile(
    r'(?:https?://[^\s"\'<>/]+)?/RSS/MyBangumi\?token=([^\s"\'<>&#]+)', re.IGNORECASE
)
_NOT_SUBSCRIBED_HINTS = ("not subscribed", "未订阅", "未訂閱", "没有订阅", "沒有訂閱")


class MikanAccountError(Exception):
    """A Mikan account operation failed. ``code`` is one of the module's
    error codes; ``message`` never holds a secret."""

    def __init__(self, code: str, message: str, *, status: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True)
class AccountSnapshot:
    """What the WebUI may know about the saved login."""

    state: str  # logged_out | logged_in | auth_failed
    username: Optional[str]
    base_url: Optional[str]
    my_bangumi_rss_url: Optional[str]
    last_verified_at: Optional[str]
    last_error: Optional[str]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _is_login_location(location: Optional[str]) -> bool:
    return bool(location) and urlsplit(location).path.lower().startswith(_LOGIN_PATH.lower())


def looks_like_login_page(text: str) -> bool:
    """True for a page that offers Mikan's login form (a form posting to
    ``/Account/Login`` with a password input).

    Every page Mikan renders for a logged-out visitor has one (the header
    popover), and none rendered for a logged-in one does, so a 200 answer to
    the login POST that has it means Mikan refused the credentials."""
    for form in _LOGIN_FORM_RE.findall(text or ""):
        if _PASSWORD_INPUT_RE.search(form):
            return True
    return False


def extract_form_token(text: str) -> Optional[str]:
    """The ``__RequestVerificationToken`` of the login form on ``text``."""
    for form in _LOGIN_FORM_RE.findall(text or ""):
        m = _FORM_TOKEN_RE.search(form)
        if m:
            return html_module.unescape(m.group(1))
    m = _FORM_TOKEN_RE.search(text or "")
    return html_module.unescape(m.group(1)) if m else None


def extract_my_bangumi_url(text: str, base_url: str) -> Optional[str]:
    """The user's ``/RSS/MyBangumi?token=...`` URL on ``text``, on ``base_url``."""
    m = _MY_BANGUMI_RE.search(html_module.unescape(text or ""))
    if not m:
        return None
    return f"{base_url.rstrip('/')}/RSS/MyBangumi?token={m.group(1)}"


def _json_body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except (json.JSONDecodeError, ValueError):
        return None


def _explicit_failure(body: Any) -> Optional[str]:
    """The message of a JSON body that says the call failed, else None."""
    if not isinstance(body, dict):
        return None
    for key in ("success", "Success", "status", "Status", "ok"):
        if key in body and body[key] is False:
            for msg_key in ("message", "Message", "msg", "error", "Error"):
                if isinstance(body.get(msg_key), str):
                    return body[msg_key]
            return ""
    return None


class MikanAccountClient:
    """One per process (``get_mikan_account``); holds the re-login lock."""

    def __init__(
        self,
        store: MikanSessionStore,
        *,
        base_url: Callable[[], str],
        timeout: Callable[[], float],
        proxy: Callable[[], Optional[str]],
        limiter: Optional[Callable[[], RateLimiter]] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self._store = store
        self._base_url = base_url
        self._timeout = timeout
        self._proxy = proxy
        self._limiter = limiter
        self._transport = transport
        self._relogin_lock = asyncio.Lock()
        # Bumped on every change of the login or of a subscription, so a
        # cache of pages read with the old state is never used again.
        self.generation = 0

    # ------------------------------------------------------------------ state

    def base_url(self) -> str:
        return self._base_url().rstrip("/")

    def _load(self) -> Optional[MikanSession]:
        session = self._store.load()
        if session is not None and _host(session.base_url) != _host(self.base_url()):
            # Cookies are bound to the site they came from; a new base URL
            # needs a new login (the credentials still work there).
            session.cookies = {}
            session.base_url = self.base_url()
        return session

    def _save(self, session: MikanSession) -> None:
        self._store.save(session)
        self.generation += 1

    def snapshot(self) -> AccountSnapshot:
        session = self._load()
        if session is None:
            return AccountSnapshot("logged_out", None, None, None, None, None)
        return AccountSnapshot(
            state="auth_failed" if session.auth_failed else "logged_in",
            username=session.username,
            base_url=session.base_url or self.base_url(),
            my_bangumi_rss_url=session.my_bangumi_rss_url,
            last_verified_at=session.last_verified_at,
            last_error=session.last_error,
        )

    def logout(self) -> None:
        self._store.clear()
        self.generation += 1

    # ---------------------------------------------------------------- network

    def _client(self, cookies: Optional[dict[str, str]] = None) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            timeout=self._timeout(),
            proxy=None if self._transport is not None else self._proxy(),
            transport=self._transport,
            follow_redirects=False,
            headers={"User-Agent": _USER_AGENT},
        )
        host = _host(self.base_url())
        for name, value in (cookies or {}).items():
            client.cookies.set(name, value, domain=host)
        return client

    @staticmethod
    def _jar(client: httpx.AsyncClient) -> dict[str, str]:
        return {cookie.name: cookie.value for cookie in client.cookies.jar}

    async def _send(
        self, client: httpx.AsyncClient, method: str, url: str, **kwargs: Any
    ) -> httpx.Response:
        """One request through the Mikan limiter. Network errors become
        ``mikan_unreachable``."""
        limiter = self._limiter() if self._limiter else None
        try:
            if limiter is None:
                response = await client.request(method, url, **kwargs)
            else:
                async with limiter:
                    response = await client.request(method, url, **kwargs)
                    limiter.record_result(response.status_code)
        except httpx.HTTPError as exc:
            raise MikanAccountError(
                UNREACHABLE, f"Cannot reach Mikan: {type(exc).__name__}"
            ) from None
        return response

    async def _get(self, client: httpx.AsyncClient, path_or_url: str, **kwargs: Any) -> httpx.Response:
        """GET that follows redirects by hand, stopping at the login page."""
        url = urljoin(self.base_url() + "/", path_or_url)
        for _ in range(_MAX_REDIRECTS):
            response = await self._send(client, "GET", url, **kwargs)
            kwargs.pop("params", None)
            location = response.headers.get("location")
            if response.status_code not in (301, 302, 303, 307, 308) or not location:
                return response
            if _is_login_location(location):
                return response
            nxt = urljoin(url, location)
            # Mikan redirects to http:// on its own host; stay on https.
            if urlsplit(nxt).scheme == "http" and _host(nxt) == _host(self.base_url()):
                nxt = "https" + nxt[4:] if self.base_url().startswith("https") else nxt
            url = nxt
        return response

    @staticmethod
    def _needs_login(response: httpx.Response) -> bool:
        if response.status_code == 401:
            return True
        return response.status_code in (301, 302, 303, 307, 308) and _is_login_location(
            response.headers.get("location")
        )

    @staticmethod
    def _raise_for_status(response: httpx.Response, what: str) -> None:
        status = response.status_code
        if status >= 500 or status in _UNREACHABLE_STATUSES:
            raise MikanAccountError(UNREACHABLE, f"Mikan answered HTTP {status} to {what}", status=status)
        if status >= 400 or 300 <= status < 400:
            raise MikanAccountError(UNEXPECTED, f"Mikan answered HTTP {status} to {what}", status=status)

    # ------------------------------------------------------------------ login

    async def _do_login(self, username: str, password: str) -> tuple[dict[str, str], Optional[str]]:
        """Log in with a fresh cookie jar. Returns (cookies, MyBangumi URL)."""
        base = self.base_url()
        async with self._client() as client:
            page = await self._get(client, _LOGIN_PATH)
            self._raise_for_status(page, "the login page")
            token = extract_form_token(page.text)
            if not token:
                raise MikanAccountError(UNEXPECTED, "Mikan's login page has no anti-forgery token")
            form = {
                "UserName": username,
                "Password": password,
                "RememberMe": "true",
                "__RequestVerificationToken": token,
            }
            before = set(self._jar(client))
            response = await self._send(
                client, "POST", f"{base}{_LOGIN_PATH}", data=form,
                headers={"Referer": f"{base}{_LOGIN_PATH}"},
            )
            del form
            status = response.status_code
            location = response.headers.get("location")
            new_cookies = set(self._jar(client)) - before
            if status == 200 and looks_like_login_page(response.text):
                raise MikanAccountError(AUTH_FAILED, "Mikan rejected the username or password")
            if status in (301, 302, 303, 307, 308) and _is_login_location(location) and not new_cookies:
                raise MikanAccountError(AUTH_FAILED, "Mikan rejected the username or password")
            if status not in (301, 302, 303, 307, 308):
                self._raise_for_status(response, "the login")
                if not new_cookies:
                    raise MikanAccountError(AUTH_FAILED, "Mikan set no login cookie")

            manage = await self._get(client, _VERIFY_PATH)
            if self._needs_login(manage):
                raise MikanAccountError(
                    UNEXPECTED, "Mikan accepted the login but the account page still asks to log in"
                )
            self._raise_for_status(manage, "the account page")

            rss_url = extract_my_bangumi_url(manage.text, base)
            for path in ("/Home/MyBangumi", "/"):
                if rss_url:
                    break
                try:
                    page = await self._get(client, path)
                except MikanAccountError:
                    break
                if page.status_code == 200:
                    rss_url = extract_my_bangumi_url(page.text, base)
            return self._jar(client), rss_url

    async def login(self, username: str, password: str) -> AccountSnapshot:
        """The user logs in from the WebUI. A failure leaves the saved login
        as it was."""
        async with self._relogin_lock:
            cookies, rss_url = await self._do_login(username, password)
            previous = self._load()
            if rss_url is None and previous and previous.username == username:
                rss_url = previous.my_bangumi_rss_url
            self._save(MikanSession(
                username=username,
                password=password,
                base_url=self.base_url(),
                cookies=cookies,
                my_bangumi_rss_url=rss_url,
                last_verified_at=_now(),
                auth_failed=False,
                last_error=None,
            ))
        logger.info("[Mikan] Logged in to Mikan")
        return self.snapshot()

    def _require_session(self) -> MikanSession:
        session = self._load()
        if session is None:
            raise MikanAccountError(LOGIN_REQUIRED, "Log in to Mikan first")
        if session.auth_failed:
            raise MikanAccountError(
                AUTH_FAILED, "Mikan rejected the saved password; log in again"
            )
        return session

    async def _relogin(self, stale_cookies: dict[str, str]) -> MikanSession:
        """Log in again with the saved credentials, once for every request
        that found ``stale_cookies`` expired."""
        async with self._relogin_lock:
            session = self._require_session()
            if session.cookies and session.cookies != stale_cookies:
                return session
            try:
                cookies, rss_url = await self._do_login(session.username, session.password)
            except MikanAccountError as exc:
                if exc.code == AUTH_FAILED:
                    session.auth_failed = True
                    session.cookies = {}
                    session.last_error = exc.message
                    self._save(session)
                    logger.warning("[Mikan] Mikan rejected the saved password; automatic login stopped")
                raise
            session.cookies = cookies
            session.my_bangumi_rss_url = rss_url or session.my_bangumi_rss_url
            session.last_verified_at = _now()
            session.last_error = None
            self._save(session)
            logger.info("[Mikan] Logged in to Mikan again with the saved credentials")
            return session

    def _remember_cookies(self, session: MikanSession, client: httpx.AsyncClient) -> None:
        jar = self._jar(client)
        if jar and jar != session.cookies:
            current = self._load()
            if current is not None and current.cookies == session.cookies:
                current.cookies = jar
                self._save(current)

    async def _authed(
        self, method: str, path: str, *, json_body: Optional[dict] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> httpx.Response:
        """A request that needs the login, with one transparent re-login."""
        session = self._require_session()
        if not session.cookies:
            session = await self._relogin(session.cookies)
        for attempt in range(2):
            async with self._client(session.cookies) as client:
                if method == "GET":
                    response = await self._get(client, path, headers=headers)
                else:
                    response = await self._send(
                        client, method, f"{self.base_url()}{path}", json=json_body,
                        headers={**(headers or {}), "X-Requested-With": "XMLHttpRequest"},
                    )
                if not self._needs_login(response):
                    self._remember_cookies(session, client)
                    return response
            if attempt == 0:
                session = await self._relogin(session.cookies)
        raise MikanAccountError(LOGIN_REQUIRED, "Mikan still asks to log in after a fresh login")

    async def verify(self) -> AccountSnapshot:
        """Check the saved login against ``/Account/Manage`` (logging in again
        when the cookies expired) and refresh the MyBangumi URL."""
        try:
            response = await self._authed("GET", _VERIFY_PATH)
            self._raise_for_status(response, "the account page")
        except MikanAccountError as exc:
            if exc.code in (UNREACHABLE, UNEXPECTED):
                session = self._load()
                if session is not None:
                    session.last_error = exc.message
                    self._save(session)
            raise
        session = self._load()
        if session is not None:
            rss_url = extract_my_bangumi_url(response.text, self.base_url())
            if rss_url is None and not session.my_bangumi_rss_url:
                try:
                    page = await self._authed("GET", "/Home/MyBangumi")
                    if page.status_code == 200:
                        rss_url = extract_my_bangumi_url(page.text, self.base_url())
                except MikanAccountError:
                    pass
                session = self._load() or session
            session.my_bangumi_rss_url = rss_url or session.my_bangumi_rss_url
            session.last_verified_at = _now()
            session.last_error = None
            self._save(session)
        return self.snapshot()

    # ----------------------------------------------------------- browsing

    async def fetch_page(self, path: str, params: Optional[dict[str, Any]] = None) -> str:
        """A public Mikan page, with the saved cookies when there are any so
        the page marks what the account subscribed. Never logs in."""
        session = self._load()
        cookies = session.cookies if session and not session.auth_failed else {}
        async with self._client(cookies) as client:
            response = await self._get(client, path, params=params)
            if self._needs_login(response):
                raise MikanAccountError(UNEXPECTED, f"Mikan asked to log in for {path}")
            self._raise_for_status(response, path)
            return response.text

    async def fetch_bytes(self, path: str) -> tuple[bytes, Optional[str]]:
        """A public file (a poster) with no cookies. Returns (body, content type)."""
        async with self._client() as client:
            response = await self._get(client, path)
            self._raise_for_status(response, "the poster")
            return response.content, response.headers.get("content-type")

    # ------------------------------------------------------- subscriptions

    async def _post_subscription(self, path: str, body: dict) -> Any:
        self.generation += 1
        response = await self._authed("POST", path, json_body=body)
        if response.status_code == 400:
            # ASP.NET answers 400 when it wants an anti-forgery token: read
            # one from a page and send it as the header its forms use.
            page = await self._authed("GET", "/")
            token = extract_form_token(page.text)
            if token:
                response = await self._authed(
                    "POST", path, json_body=body, headers={"RequestVerificationToken": token}
                )
        self._raise_for_status(response, path)
        return _json_body(response)

    async def subscribe_bangumi(
        self, bangumi_id: int, subgroup_id: Optional[int], language: int = 0
    ) -> None:
        body = await self._post_subscription(
            "/Home/SubscribeBangumi",
            {"BangumiID": bangumi_id, "SubtitleGroupID": subgroup_id, "Language": language},
        )
        failure = _explicit_failure(body)
        if failure is not None:
            raise MikanAccountError(UNEXPECTED, f"Mikan refused the subscription: {failure}"[:200])

    async def unsubscribe_bangumi(self, bangumi_id: int, subgroup_id: Optional[int]) -> None:
        body = await self._post_subscription(
            "/Home/UnsubscribeBangumi",
            {"BangumiID": bangumi_id, "SubtitleGroupID": subgroup_id},
        )
        failure = _explicit_failure(body)
        if failure is not None:
            if any(hint in failure.lower() for hint in _NOT_SUBSCRIBED_HINTS):
                raise MikanAccountError(NOT_SUBSCRIBED, "Mikan has no such subscription")
            raise MikanAccountError(UNEXPECTED, f"Mikan refused the unsubscription: {failure}"[:200])


_ACCOUNT: Optional[MikanAccountClient] = None


def get_mikan_account() -> MikanAccountClient:
    """The process-wide account client, on the current settings."""
    global _ACCOUNT
    if _ACCOUNT is None:
        from module.concurrency.registry import build_mikan_limiter_from_settings
        from module.conf import settings
        from module.network.proxy import proxy_url

        _ACCOUNT = MikanAccountClient(
            MikanSessionStore(),
            base_url=lambda: settings.mikan.base_url,
            timeout=lambda: float(settings.mikan.timeout_seconds),
            proxy=lambda: proxy_url(settings.proxy),
            limiter=build_mikan_limiter_from_settings,
        )
    return _ACCOUNT


def set_mikan_account(client: Optional[MikanAccountClient]) -> None:
    """Replace the process-wide client (tests)."""
    global _ACCOUNT
    _ACCOUNT = client
