"""The user's Mikan account: login, transparent re-login, subscribe and
unsubscribe (design §4.1 and v3 D1).

Every request that needs the login sends the saved cookies first. When Mikan
answers it with a redirect to ``/Account/Login`` or a 401, the client logs in
again once with the saved username and password, saves the new cookies and
repeats the request once. One ``asyncio.Lock`` serializes the re-login, so
many requests that find the cookies expired at once log in only once.

Only Mikan's explicit refusal of the username or password (the login POST
answers 200 with the login form again) marks the saved login
``auth_failed``; after that no request logs in again until the user logs in
from the WebUI. A timeout, a DNS failure, a 5xx, a Cloudflare 403/503 or any
other answer never sets it, so a flaky network cannot lock the account out.

The saved login belongs to the site (scheme, host and port) the user logged
in to. When ``settings.mikan.base_url`` names another site, the login is
``site_changed``: no password, cookie or request that needs the login goes
there until the user logs in to it from the WebUI. Logging in needs HTTPS
(plain HTTP only on a loopback address, for a local test site). A redirect is
followed only on the same site (``http://`` on its host goes on over
HTTPS); a poster is never redirected. Every answer is read up to a size
limit.

A login the user makes and a logout are saved in a turn of the change queue
(``concurrency/mutation.py``), so the login a queue turn read is the saved one
until that turn ends.

A login, a logout and a re-login race: ``_epoch`` changes with every login
the user makes and every logout, and nothing read under an older epoch is
saved or sent again, so a logout always wins over a re-login in flight and
a request that waited for a re-login is never repeated with another
account's login. Callers name a login by its ``login_id``, which is in the
session file and so holds across a restart: a subscribe, an unsubscribe and
``subscription_of`` run only while that login is the saved one.

Every request, with its automatic re-login and its one repeat, belongs to
the site the settings named when it began: its HTTP client is bound to that
base, every URL is built from it, and each send checks the settings still
name it (``mikan_site_changed`` otherwise), so a cookie from one site never
goes to another, and a re-login that ends after the site changed saves
nothing.

A subscribe or unsubscribe counts only when Mikan answers
``{"success": true}``; any other answer is ``mikan_unexpected``. It is sent
within ``SEND_LIMIT`` or not at all. After ``mikan_unreachable`` or
``mikan_unexpected`` Mikan may still have made the change;
``subscription_of`` reads whether it did. Any other error says Mikan did
nothing.

Nothing here logs or returns the password, a cookie or the MyBangumi token.
"""
from __future__ import annotations

import asyncio
import html as html_module
import ipaddress
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from module.concurrency.mutation import mutation
from module.concurrency.rate_limiter import RateLimiter
from module.mikan.catalog_parser import Subscription, subscription_on_page
from module.mikan.session_store import MikanSession, MikanSessionStore

logger = logging.getLogger(__name__)

LOGIN_REQUIRED = "mikan_login_required"
AUTH_FAILED = "mikan_auth_failed"
UNREACHABLE = "mikan_unreachable"
UNEXPECTED = "mikan_unexpected"
SITE_CHANGED = "mikan_site_changed"
INSECURE_SITE = "mikan_insecure_site"

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)
MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_POSTER_BYTES = 5 * 1024 * 1024
#: Seconds a subscribe or unsubscribe may take, the wait for the limiter and
#: a re-login included.
SEND_LIMIT = 60.0
_LOGIN_PATH = "/Account/Login"
_VERIFY_PATH = "/Account/Manage"
_MAX_REDIRECTS = 4
_UNREACHABLE_STATUSES = {403, 408, 425, 429}
_CACHED = {"HIT", "STALE", "UPDATING", "REVALIDATED"}

_FORM_TOKEN_RE = re.compile(
    r'<input[^>]*name="__RequestVerificationToken"[^>]*value="([^"]+)"', re.IGNORECASE
)
_LOGIN_FORM_RE = re.compile(r'<form[^>]*action="/Account/Login[^"]*"[\s\S]*?</form>', re.IGNORECASE)
_PASSWORD_INPUT_RE = re.compile(r'<input[^>]*type="password"[^>]*name="Password"', re.IGNORECASE)
_MY_BANGUMI_RE = re.compile(
    r'(?:https?://[^\s"\'<>/]+)?/RSS/MyBangumi\?token=([^\s"\'<>&#]+)', re.IGNORECASE
)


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


_DEFAULT_PORTS = {"http": 80, "https": 443}


def site_origin(url: Optional[str]) -> Optional[tuple[str, str, int]]:
    """(scheme, host, port) of ``url``; None for anything but http(s)."""
    try:
        parts = urlsplit(url or "")
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    return scheme, host, port or _DEFAULT_PORTS[scheme]


def _is_loopback(host: str) -> bool:
    """``localhost`` or a loopback IP address; never a DNS name that only
    starts like one (``127.evil.example``)."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def is_secure_site(url: str) -> bool:
    """HTTPS, or plain HTTP on a loopback address (a local test site)."""
    origin = site_origin(url)
    return origin is not None and (origin[0] == "https" or _is_loopback(origin[1]))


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


def rendered_logged_out(text: str) -> bool:
    """True for a full Mikan page rendered for a logged-out visitor: its
    header offers the login (``#modal-login`` or the login form) and has no
    logout form. A partial page (``ExpandBangumi``, the cover flow) has no
    header and is never taken for one."""
    text = text or ""
    if rendered_logged_in(text):
        return False
    return 'data-target="#modal-login"' in text or looks_like_login_page(text)


def rendered_logged_in(text: str) -> bool:
    """True for a full Mikan page rendered for a logged-in visitor."""
    return 'id="logoutForm"' in (text or "")


def from_a_cache(response: httpx.Response) -> bool:
    """A proxy answered with a page it kept, not Mikan."""
    return (
        response.headers.get("age", "0").strip() != "0"
        or response.headers.get("cf-cache-status", "").strip().upper() in _CACHED
    )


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


def _confirmed(body: Any) -> bool:
    """True only for the answer Mikan gives a subscription change it made:
    ``{"success": true}`` (real site, 2026-12-01). An empty object, a page,
    a string ``"true"``, another spelling of the key or anything else is not
    a confirmation."""
    return isinstance(body, dict) and body.get("success") is True


def _refusal_message(body: Any) -> str:
    if isinstance(body, dict):
        for key in ("message", "Message", "msg", "error", "Error"):
            if isinstance(body.get(key), str):
                return body[key]
    return "no confirmation"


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
        # Which login the user made: changes with every login and logout.
        self._epoch = 0
        # Bumped on every change of the login or of a subscription, so a
        # cache of pages read with the old state is never used again.
        self.generation = 0

    # ------------------------------------------------------------------ state

    def base_url(self) -> str:
        return self._base_url().rstrip("/")

    @property
    def login_id(self) -> Optional[str]:
        """Which login the owner made is the saved one; None when logged
        out. A caller that checked the account takes it at the same time,
        hands it to ``subscribe_bangumi`` / ``unsubscribe_bangumi``, and
        compares it again before it acts on Mikan's answer."""
        session = self._store.load()
        return session.login_id if session is not None else None

    def _epoch_of(self, login_id: Optional[str]) -> int:
        """The epoch of the caller's login (the saved one when None). Raises
        when that login is not the saved one or cannot be used."""
        if login_id is not None and self._require_session().login_id != login_id:
            raise self._changed_login()
        return self._epoch

    def _on_bound_site(self, session: MikanSession) -> bool:
        """The saved login belongs to the site the settings name now."""
        origin = site_origin(session.base_url)
        return origin is not None and origin == site_origin(self.base_url())

    def _load(self) -> Optional[MikanSession]:
        session = self._store.load()
        if session is not None and not self._on_bound_site(session):
            # Cookies are bound to the site they came from; the password was
            # given for that site only and is not sent anywhere else.
            session.cookies = {}
        return session

    def _save(self, session: MikanSession, epoch: Optional[int] = None) -> bool:
        """Save ``session``, unless it was read under an older login
        (``epoch``): a logout or a new login since then wins."""
        if epoch is not None and epoch != self._epoch:
            return False
        self._store.save(session)
        self.generation += 1
        return True

    def _state(self, session: MikanSession) -> str:
        if not self._on_bound_site(session):
            return "site_changed"
        return "auth_failed" if session.auth_failed else "logged_in"

    def snapshot(self) -> AccountSnapshot:
        session = self._load()
        if session is None:
            return AccountSnapshot("logged_out", None, None, None, None, None)
        state = self._state(session)
        return AccountSnapshot(
            state=state,
            username=session.username,
            base_url=session.base_url or self.base_url(),
            my_bangumi_rss_url=session.my_bangumi_rss_url if state != "site_changed" else None,
            last_verified_at=session.last_verified_at,
            last_error=session.last_error,
        )

    async def logout(self) -> None:
        async with mutation():
            self._store.clear()
            self._epoch += 1
            self.generation += 1

    # ---------------------------------------------------------------- network

    def _client(
        self, cookies: Optional[dict[str, str]] = None, base: Optional[str] = None
    ) -> httpx.AsyncClient:
        """A client bound to ``base`` (the site the settings name now when
        None): its cookies are for that host and ``_send`` refuses to use it
        once the settings name another site."""
        base = base or self.base_url()
        client = httpx.AsyncClient(
            base_url=base,
            timeout=self._timeout(),
            proxy=None if self._transport is not None else self._proxy(),
            transport=self._transport,
            follow_redirects=False,
            headers={"User-Agent": _USER_AGENT},
        )
        host = _host(base)
        for name, value in (cookies or {}).items():
            client.cookies.set(name, value, domain=host)
        return client

    @staticmethod
    def _base_of(client: httpx.AsyncClient) -> str:
        return str(client.base_url).rstrip("/")

    def _require_site(self, base: str) -> None:
        """The settings still name ``base``'s site."""
        if site_origin(self.base_url()) != site_origin(base):
            raise MikanAccountError(
                SITE_CHANGED, "The Mikan site in Settings changed meanwhile; nothing more was sent"
            )

    @staticmethod
    def _jar(client: httpx.AsyncClient) -> dict[str, str]:
        return {cookie.name: cookie.value for cookie in client.cookies.jar}

    async def _send(
        self, client: httpx.AsyncClient, method: str, url: str, *,
        max_bytes: Optional[int] = None, **kwargs: Any,
    ) -> httpx.Response:
        """One request through the Mikan limiter, its body read up to
        ``max_bytes`` (``MAX_PAGE_BYTES``). Network errors become
        ``mikan_unreachable``, a longer body ``mikan_unexpected``. Never
        sent once the settings name another site than the client's."""
        base = self._base_of(client)
        self._require_site(base)
        if site_origin(url) != site_origin(base):
            raise MikanAccountError(UNEXPECTED, "A Mikan request named another site")
        limit = MAX_PAGE_BYTES if max_bytes is None else max_bytes
        limiter = self._limiter() if self._limiter else None
        try:
            if limiter is None:
                return await self._read(client, method, url, limit, **kwargs)
            async with limiter:
                response = await self._read(client, method, url, limit, **kwargs)
                limiter.record_result(response.status_code)
                return response
        except httpx.HTTPError as exc:
            raise MikanAccountError(
                UNREACHABLE, f"Cannot reach Mikan: {type(exc).__name__}"
            ) from None

    @staticmethod
    async def _read(
        client: httpx.AsyncClient, method: str, url: str, limit: int, **kwargs: Any
    ) -> httpx.Response:
        response = await client.send(client.build_request(method, url, **kwargs), stream=True)
        try:
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    raise MikanAccountError(
                        UNEXPECTED, f"Mikan answered more than {limit} bytes", status=response.status_code
                    )
                chunks.append(chunk)
            response._content = b"".join(chunks)
        finally:
            await response.aclose()
        return response

    @staticmethod
    def _same_site(url: str, base_url: str) -> Optional[str]:
        """``url`` when it is on ``base_url``'s site (``http://`` on its host
        and default port goes on over HTTPS), else None."""
        base = site_origin(base_url)
        parts = urlsplit(url)
        origin = site_origin(url)
        if base is None or origin is None:
            return None
        if base[0] == "https" and origin == ("http", base[1], 80):
            url = urlunsplit(("https", parts.netloc.rsplit(":", 1)[0] if parts.port else parts.netloc,
                              parts.path, parts.query, parts.fragment))
            origin = site_origin(url)
        return url if origin == base else None

    async def _get(self, client: httpx.AsyncClient, path_or_url: str, **kwargs: Any) -> httpx.Response:
        """GET that follows redirects by hand, only on the Mikan site, and
        stops at the login page. A redirect elsewhere comes back as it is
        (callers take a 3xx for ``mikan_unexpected``)."""
        base = self._base_of(client)
        url = urljoin(base + "/", path_or_url)
        for _ in range(_MAX_REDIRECTS):
            response = await self._send(client, "GET", url, **kwargs)
            kwargs.pop("params", None)
            location = response.headers.get("location")
            if response.status_code not in (301, 302, 303, 307, 308) or not location:
                return response
            if _is_login_location(location):
                return response
            nxt = self._same_site(urljoin(url, location), base)
            if nxt is None:
                logger.warning("[Mikan] Not following a redirect off the Mikan site")
                return response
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

    async def _do_login(
        self, username: str, password: str, base: Optional[str] = None
    ) -> tuple[dict[str, str], Optional[str]]:
        """Log in to ``base`` (the site the settings name now) with a fresh
        cookie jar. Returns (cookies, MyBangumi URL)."""
        base = base or self.base_url()
        if not is_secure_site(base):
            raise MikanAccountError(
                INSECURE_SITE, "Mikan's site must use HTTPS before the password is sent to it"
            )
        async with self._client(base=base) as client:
            page = await self._get(client, f"{base}{_LOGIN_PATH}")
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
            # The one refusal Mikan gives (measured 2026-12-01): 200 with the
            # login form again. Anything else may be a maintenance page or a
            # proxy and never stops the automatic login.
            if status == 200 and looks_like_login_page(response.text):
                raise MikanAccountError(AUTH_FAILED, "Mikan rejected the username or password")
            if status in (301, 302, 303, 307, 308) and _is_login_location(location) and not new_cookies:
                raise MikanAccountError(UNEXPECTED, "Mikan sent the login back to the login page")
            if status not in (301, 302, 303, 307, 308):
                self._raise_for_status(response, "the login")
                if not new_cookies:
                    raise MikanAccountError(UNEXPECTED, "Mikan answered the login without a login cookie")

            manage = await self._get(client, f"{base}{_VERIFY_PATH}")
            if self._needs_login(manage):
                raise MikanAccountError(
                    UNEXPECTED, "Mikan accepted the login but the account page still asks to log in"
                )
            self._raise_for_status(manage, "the account page")

            # The link is on /Home/MyBangumi (and /) only while the account
            # subscribes something; subscribe_bangumi learns it later.
            rss_url = None
            try:
                page = await self._get(client, f"{base}/Home/MyBangumi")
            except MikanAccountError:
                page = None
            if page is not None and page.status_code == 200:
                rss_url = extract_my_bangumi_url(page.text, base)
            return self._jar(client), rss_url

    async def login(self, username: str, password: str) -> AccountSnapshot:
        """The user logs in from the WebUI, to the site the settings name.
        A failure leaves the saved login as it was.

        The whole login is for one site and one moment: it is saved bound to
        the site it talked to, and only while the settings still name that
        site (else ``mikan_site_changed``) and the user did not log out or in
        meanwhile (else ``mikan_login_required``; the later action wins)."""
        epoch = self._epoch
        base = self.base_url()
        async with self._relogin_lock:
            if epoch != self._epoch:
                raise self._changed_login()
            cookies, rss_url = await self._do_login(username, password, base)
            async with mutation():
                if epoch != self._epoch:
                    raise MikanAccountError(
                        LOGIN_REQUIRED, "You logged out or in while this login ran; it was not saved"
                    )
                if site_origin(self.base_url()) != site_origin(base):
                    raise MikanAccountError(
                        SITE_CHANGED, "The Mikan site in Settings changed while logging in; nothing was saved"
                    )
                previous = self._load()
                if (
                    rss_url is None and previous and previous.username == username
                    and self._on_bound_site(previous)
                ):
                    rss_url = previous.my_bangumi_rss_url
                self._epoch += 1
                self._save(MikanSession(
                    username=username,
                    password=password,
                    base_url=base,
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
        if not self._on_bound_site(session):
            raise MikanAccountError(
                SITE_CHANGED, "The Mikan site changed since the login; log in to the new site"
            )
        if session.auth_failed:
            raise MikanAccountError(
                AUTH_FAILED, "Mikan rejected the saved password; log in again"
            )
        return session

    def _changed_login(self) -> MikanAccountError:
        return MikanAccountError(LOGIN_REQUIRED, "The Mikan login changed meanwhile; nothing was sent")

    async def _relogin(self, stale_cookies: dict[str, str], epoch: int, base: str) -> MikanSession:
        """Log in again with the saved credentials, once for every request
        that found ``stale_cookies`` expired. Fails when the user logged in
        or out since ``epoch`` (the request belongs to that older login), or
        when the settings no longer name ``base`` (the request's site)."""
        async with self._relogin_lock:
            if epoch != self._epoch:
                raise self._changed_login()
            self._require_site(base)
            session = self._require_session()
            if session.cookies and session.cookies != stale_cookies:
                return session
            try:
                cookies, rss_url = await self._do_login(session.username, session.password, base)
            except MikanAccountError as exc:
                if exc.code == AUTH_FAILED and site_origin(self.base_url()) == site_origin(base):
                    session.auth_failed = True
                    session.cookies = {}
                    session.last_error = exc.message
                    if self._save(session, epoch):
                        logger.warning("[Mikan] Mikan rejected the saved password; automatic login stopped")
                if epoch != self._epoch:
                    raise self._changed_login() from None
                raise
            if epoch != self._epoch:
                raise self._changed_login()
            self._require_site(base)
            session.cookies = cookies
            session.my_bangumi_rss_url = rss_url or session.my_bangumi_rss_url
            session.last_verified_at = _now()
            session.last_error = None
            self._save(session, epoch)
            logger.info("[Mikan] Logged in to Mikan again with the saved credentials")
            return session

    def _remember_cookies(self, session: MikanSession, client: httpx.AsyncClient, epoch: int) -> None:
        jar = self._jar(client)
        if jar and jar != session.cookies:
            current = self._load()
            if current is not None and current.cookies == session.cookies:
                current.cookies = jar
                self._save(current, epoch)

    async def _authed(
        self, method: str, path: str, *, json_body: Optional[dict] = None,
        headers: Optional[dict[str, str]] = None, epoch: Optional[int] = None,
        base: Optional[str] = None,
    ) -> httpx.Response:
        """A request that needs the login, with one transparent re-login.
        Never sent with a login made after ``epoch`` (the caller's), nor to
        another site than ``base`` (the one the settings name now)."""
        epoch = self._epoch if epoch is None else epoch
        if epoch != self._epoch:
            raise self._changed_login()
        base = base or self.base_url()
        self._require_site(base)
        session = self._require_session()
        if not session.cookies:
            session = await self._relogin(session.cookies, epoch, base)
        for attempt in range(2):
            async with self._client(session.cookies, base) as client:
                if method == "GET":
                    response = await self._get(client, path, headers=headers)
                else:
                    response = await self._send(
                        client, method, f"{base}{path}", json=json_body,
                        headers={**(headers or {}), "X-Requested-With": "XMLHttpRequest"},
                    )
                if not self._needs_login(response):
                    self._remember_cookies(session, client, epoch)
                    return response
            if attempt == 0:
                session = await self._relogin(session.cookies, epoch, base)
        raise MikanAccountError(LOGIN_REQUIRED, "Mikan still asks to log in after a fresh login")

    async def verify(self) -> AccountSnapshot:
        """Check the saved login against ``/Account/Manage`` (logging in again
        when the cookies expired) and refresh the MyBangumi URL."""
        epoch = self._epoch
        base = self.base_url()
        try:
            response = await self._authed("GET", _VERIFY_PATH, epoch=epoch, base=base)
            self._raise_for_status(response, "the account page")
        except MikanAccountError as exc:
            if exc.code in (UNREACHABLE, UNEXPECTED):
                session = self._load()
                if session is not None:
                    session.last_error = exc.message
                    self._save(session, epoch)
            raise
        rss_url = extract_my_bangumi_url(response.text, base)
        session = self._load()
        if rss_url is None and session is not None and not session.my_bangumi_rss_url:
            try:
                page = await self._authed("GET", "/Home/MyBangumi", epoch=epoch, base=base)
                if page.status_code == 200:
                    rss_url = extract_my_bangumi_url(page.text, base)
            except MikanAccountError:
                pass
            session = self._load()
        if session is not None:
            session.my_bangumi_rss_url = rss_url or session.my_bangumi_rss_url
            session.last_verified_at = _now()
            session.last_error = None
            self._save(session, epoch)
        return self.snapshot()

    # ----------------------------------------------------------- browsing

    async def fetch_page(self, path: str, params: Optional[dict[str, Any]] = None) -> str:
        """A public Mikan page, with the saved cookies when there are any so
        the page marks what the account subscribed.

        Mikan serves public pages to a dead cookie too, only rendered logged
        out (no subscription marks), and may answer one with a redirect to
        the login or a 401. Then the client logs in again once with the
        saved credentials and reads the page again; when that login fails,
        the page is read logged out (with no cookie), so browsing keeps
        working (a refused password marks ``auth_failed`` as everywhere
        else). A login for another site (``site_changed``) sends no cookie,
        and the saved cookies only ever go to the site the read began on."""
        epoch = self._epoch
        base = self.base_url()
        session = self._load()
        usable = session is not None and not session.auth_failed and self._on_bound_site(session)
        cookies = session.cookies if usable else {}
        text = await self._public_get(cookies, path, params, base)
        if text is not None and (not cookies or not rendered_logged_out(text)):
            return text
        try:
            session = await self._relogin(cookies, epoch, base)
            renewed = await self._public_get(session.cookies, path, params, base)
        except MikanAccountError as exc:
            logger.info(f"[Mikan] Saved login could not be renewed for a public page: {exc.code}")
        else:
            if renewed is not None:
                return renewed
        if text is not None:
            return text
        return await self._public_get({}, path, params)

    async def _public_get(
        self, cookies: dict[str, str], path: str, params: Optional[dict[str, Any]],
        base: Optional[str] = None,
    ) -> Optional[str]:
        """The page's text; None when Mikan asks the saved cookies to log in."""
        async with self._client(cookies, base) as client:
            response = await self._get(client, path, params=params)
            if self._needs_login(response):
                if cookies:
                    return None
                raise MikanAccountError(UNEXPECTED, f"Mikan asked to log in for {path}")
            self._raise_for_status(response, path)
            return response.text

    async def fetch_bytes(self, path: str, *, max_bytes: Optional[int] = None) -> tuple[bytes, Optional[str]]:
        """A public file (a poster) with no cookies and no redirect, at most
        ``max_bytes`` (``MAX_POSTER_BYTES``). Returns (body, content type)."""
        limit = MAX_POSTER_BYTES if max_bytes is None else max_bytes
        async with self._client() as client:
            response = await self._send(
                client, "GET", urljoin(self.base_url() + "/", path), max_bytes=limit
            )
            self._raise_for_status(response, "the poster")
            return response.content, response.headers.get("content-type")

    # ------------------------------------------------------- subscriptions

    async def _post_subscription(self, path: str, body: dict, epoch: int) -> Any:
        """Mikan answers ``{"success": true}`` (tested on the real site,
        2026-12-01) and needs no anti-forgery token. The page cache moves to
        a new generation once Mikan answered (or failed to), so a page read
        while the change was in flight is not kept."""
        try:
            async with asyncio.timeout(SEND_LIMIT):
                response = await self._authed("POST", path, json_body=body, epoch=epoch)
            self._raise_for_status(response, path)
            return _json_body(response)
        except TimeoutError:
            raise MikanAccountError(UNREACHABLE, "Mikan did not answer the change in time") from None
        finally:
            self.generation += 1

    async def subscription_of(
        self, bangumi_id: int, subgroup_id: Optional[int], *, login_id: str
    ) -> Optional[Subscription]:
        """What the login ``login_id`` subscribes of the subgroup (None: the
        whole show) on Mikan now, read from the show's page rendered for that
        login. None when the page does not say: it has no control for the
        subgroup, was kept by a cache, or was not rendered logged in even
        after a fresh login."""
        epoch = self._epoch_of(login_id)
        base = self.base_url()
        path = f"/Home/Bangumi/{bangumi_id}"
        for logged_in_again in (False, True):
            response = await self._authed(
                "GET", path, headers={"Cache-Control": "no-cache"}, epoch=epoch, base=base
            )
            self._raise_for_status(response, "the show's page")
            if from_a_cache(response):
                return None
            if rendered_logged_in(response.text):
                break
            if logged_in_again or not rendered_logged_out(response.text):
                return None
            # Mikan serves the page to a dead cookie too, only logged out.
            await self._relogin(self._require_session().cookies, epoch, base)
        if epoch != self._epoch:
            raise self._changed_login()
        # A page the Mikan page kept from before this look may be older.
        self.generation += 1
        subscribed = subscription_on_page(response.text, bangumi_id, subgroup_id)
        if subscribed in (Subscription.SUBSCRIBED, Subscription.PARTLY):
            await self._learn_my_bangumi_url(epoch)
        return subscribed

    async def _learn_my_bangumi_url(self, epoch: int) -> None:
        """Mikan shows the MyBangumi link (on ``/Home/MyBangumi`` and ``/``)
        only once the account subscribes something, so a login with no
        subscription cannot find it: read it after a subscribe."""
        session = self._load()
        if session is None or session.my_bangumi_rss_url:
            return
        base = self.base_url()
        try:
            page = await self._authed("GET", "/Home/MyBangumi", epoch=epoch, base=base)
        except MikanAccountError:
            return
        rss_url = extract_my_bangumi_url(page.text, base) if page.status_code == 200 else None
        session = self._load()
        if rss_url and session is not None:
            session.my_bangumi_rss_url = rss_url
            self._save(session, epoch)

    async def subscribe_bangumi(
        self, bangumi_id: int, subgroup_id: Optional[int], language: int = 0,
        *, login_id: Optional[str] = None,
    ) -> None:
        """Sent only under the login ``login_id`` (the saved one when None)."""
        epoch = self._epoch_of(login_id)
        body = await self._post_subscription(
            "/Home/SubscribeBangumi",
            {"BangumiID": bangumi_id, "SubtitleGroupID": subgroup_id, "Language": language},
            epoch,
        )
        if not _confirmed(body):
            raise MikanAccountError(
                UNEXPECTED, f"Mikan did not confirm the subscription: {_refusal_message(body)}"[:200]
            )
        await self._learn_my_bangumi_url(epoch)

    async def unsubscribe_bangumi(
        self, bangumi_id: int, subgroup_id: Optional[int], *, login_id: Optional[str] = None
    ) -> None:
        """Mikan answers success for a show the account does not subscribe
        too. Only ``{"success": true}`` counts: nothing local may change on
        an answer that does not say Mikan made the change. Sent only under
        the login ``login_id`` (the saved one when None)."""
        body = await self._post_subscription(
            "/Home/UnsubscribeBangumi",
            {"BangumiID": bangumi_id, "SubtitleGroupID": subgroup_id},
            self._epoch_of(login_id),
        )
        if not _confirmed(body):
            raise MikanAccountError(
                UNEXPECTED, f"Mikan did not confirm the unsubscription: {_refusal_message(body)}"[:200]
            )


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
