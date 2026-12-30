"""An in-memory Mikan site for the account client, catalog and API tests.

It answers like the real site did on 2026-12-01 for the pages AutoBangumi
reads (fixtures under ``fixtures/mikan/``) and like ASP.NET Core Identity
for the login: ``GET /Account/Login`` sets an anti-forgery cookie and the
form token, ``POST /Account/Login`` answers 302 with a login cookie for the
right password and 200 with the login form for a wrong one, and every
page that needs the login redirects to ``/Account/Login`` without a valid
login cookie.

Knobs: ``password`` (change it to simulate the owner changing it on the
site), ``expire_sessions()`` (every login cookie stops working), ``fail``
(``"timeout"``, ``"connect"`` or an HTTP status for every request),
``login_fail`` (the same, for the login POST only), ``login_delay``,
``login_gate`` (an event the login POST waits for), ``login_answer`` (a
response the login POST returns instead), ``responses`` (a response for a
GET path, checked first) and ``on_post`` (called while Mikan handles a
subscription POST). ``requests`` records every request, on any host.

The page of show 4031 marks what ``subscriptions`` holds as subscribed, for
a logged-in visitor only.

``/Home/ExpandEpisodeTable`` answers the table of the subgroup it is asked
for: the trimmed real table for 583, the table the bangumi page shows for
another subgroup of 4031, and an empty table for anything else.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import re
from pathlib import Path
from typing import Callable, Optional, Union
from urllib.parse import parse_qs

import httpx

from module.mikan.account_client import MikanAccountClient
from module.mikan.session_store import MikanSessionStore

FIXTURES = Path(__file__).parent / "fixtures" / "mikan"
TOKEN = "0123456789abcdef3f2a"
IDENTITY = ".AspNetCore.Identity.Application"
ANTIFORGERY = ".AspNetCore.Antiforgery.FAKE"
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"


class FakeMikan:
    def __init__(self, username: str = "owner", password: str = "s3cret") -> None:
        self.username = username
        self.password = password
        self.valid_sessions: set[str] = set()
        self._ids = itertools.count(1)
        self.fail: Optional[Union[str, int]] = None
        self.login_fail: Optional[Union[str, int]] = None
        self.login_delay = 0.0
        self.login_gate: Optional[asyncio.Event] = None
        self.login_answer: Optional[httpx.Response] = None
        self.login_posts = 0
        self.subscriptions: dict[tuple[int, Optional[int]], int] = {}
        self.calls: list[tuple[str, str]] = []
        self.requests: list[httpx.Request] = []
        self.unsubscribe_answer: Optional[dict] = None
        self.subscribe_answer: Optional[httpx.Response] = None
        self.page_overrides: dict[str, str] = {}
        self.responses: dict[str, httpx.Response] = {}
        self.on_post: Optional[Callable[[], None]] = None

    # ------------------------------------------------------------- knobs

    def expire_sessions(self) -> None:
        self.valid_sessions.clear()

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client(self, store_path: Path, *, base_url: str = "https://mikanani.me") -> MikanAccountClient:
        return MikanAccountClient(
            MikanSessionStore(store_path, secret="test-secret"),
            base_url=lambda: base_url,
            timeout=lambda: 5.0,
            proxy=lambda: None,
            transport=self.transport(),
        )

    # ----------------------------------------------------------- helpers

    @staticmethod
    def _fixture(name: str) -> str:
        return (FIXTURES / name).read_text()

    def _logged_in(self, request: httpx.Request) -> bool:
        cookie = request.headers.get("cookie", "")
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if name == IDENTITY and value in self.valid_sessions:
                return True
        return False

    @staticmethod
    def _to_login(path: str) -> httpx.Response:
        return httpx.Response(302, headers={"location": f"http://mikanani.me/Account/Login?ReturnUrl={path}"})

    def _maybe_fail(self, mode) -> None:
        if mode == "timeout":
            raise httpx.ReadTimeout("timed out")
        if mode == "connect":
            raise httpx.ConnectError("name resolution failed")

    # ----------------------------------------------------------- handler

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        self.requests.append(request)
        self._maybe_fail(self.fail)
        if isinstance(self.fail, int):
            return httpx.Response(self.fail, text="<html>cloudflare</html>")
        if request.method == "GET" and path in self.responses:
            return self.responses[path]

        if path == "/Account/Login" and request.method == "GET":
            return httpx.Response(
                200, text=self._fixture("login_page.html"),
                headers={"set-cookie": f"{ANTIFORGERY}=af; path=/; samesite=strict; httponly"},
            )
        if path == "/Account/Login" and request.method == "POST":
            return await self._login(request)
        if path == "/Account/Manage":
            if not self._logged_in(request):
                return self._to_login("%2FAccount%2FManage")
            return httpx.Response(200, text="<html><body><h2>账号设置</h2></body></html>")
        if path == "/Home/MyBangumi":
            if not self._logged_in(request):
                return httpx.Response(200, text=self._fixture("login_page.html"))
            return httpx.Response(200, text=self._my_bangumi_link())
        if path in ("/Home/SubscribeBangumi", "/Home/UnsubscribeBangumi"):
            if not self._logged_in(request):
                return self._to_login("%2FHome")
            body = json.loads(request.content)
            key = (body["BangumiID"], body["SubtitleGroupID"])
            if self.on_post is not None:
                self.on_post()
            if path == "/Home/SubscribeBangumi":
                if self.subscribe_answer is not None:
                    return self.subscribe_answer
                self.subscriptions[key] = body.get("Language", 0)
                return httpx.Response(200, json={"success": True})
            if self.unsubscribe_answer is not None:
                answer = self.unsubscribe_answer
                return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)
            self.subscriptions.pop(key, None)
            return httpx.Response(200, json={"success": True})
        return self._page(request)

    async def _login(self, request: httpx.Request) -> httpx.Response:
        self.login_posts += 1
        if self.login_delay:
            await asyncio.sleep(self.login_delay)
        if self.login_gate is not None:
            await self.login_gate.wait()
        self._maybe_fail(self.login_fail)
        if isinstance(self.login_fail, int):
            return httpx.Response(self.login_fail, text="<html>cloudflare</html>")
        if self.login_answer is not None:
            return self.login_answer
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if form.get("__RequestVerificationToken") != "FIXTURE-FORM-TOKEN" or ANTIFORGERY not in request.headers.get("cookie", ""):
            return httpx.Response(400, text="Bad Request")
        if form.get("UserName") != self.username or form.get("Password") != self.password:
            page = self._fixture("login_page.html").replace(
                "</body>", '<div class="validation-summary-errors"><ul><li>用户名或密码错误</li></ul></div></body>'
            )
            return httpx.Response(200, text=page)
        session = f"session-{next(self._ids)}"
        self.valid_sessions.add(session)
        return httpx.Response(
            302, headers={"location": "/", "set-cookie": f"{IDENTITY}={session}; path=/; secure; httponly"},
        )

    def _my_bangumi_link(self) -> str:
        """Mikan shows the MyBangumi RSS link only while the account
        subscribes something (real site, 2026-12-01)."""
        if not self.subscriptions:
            return '<div class="no-subscribe-bangumi"> >_< 您还没有订阅任何番组</div>'
        return f'RSS订阅 <a href="/RSS/MyBangumi?token={TOKEN}" class="mikan-rss">RSS</a>'

    @staticmethod
    def _layout(text: str, logged_in: bool) -> str:
        """The site header of a full page as Mikan renders it (2026-12-01):
        the logout form for a logged-in visitor, the login modal otherwise."""
        header = (
            '<form action="/Account/Logout" id="logoutForm" method="post"></form>'
            if logged_in else
            '<a href="#" data-toggle="modal" data-target="#modal-login">登录</a>'
        )
        return text.replace("<body>", "<body>" + header, 1)

    _SUBGROUP_CONTROL = re.compile(
        r'<span class="subscribed"(?: style="display:none;")?>(已订阅</span>\s*<a class="[^"]*'
        r'js-subscribe_bangumi_page)(?: active)?("[^>]*data-bangumiid="(\d+)" data-subtitlegroupid="(\d+)")'
    )
    _SHOW_CONTROL = re.compile(
        r'(js-subscribe_bangumi_page)(?: active)?(" data-bangumiid="(\d+)" data-subtitlegroupid="")'
    )

    def _marked(self, text: str, logged_in: bool) -> str:
        """The subscribe controls of a show's page as the account subscribes
        them now."""
        def on(show: str, subgroup: Optional[str]) -> bool:
            return logged_in and (int(show), int(subgroup) if subgroup else None) in self.subscriptions

        def subgroup(match: re.Match) -> str:
            active = on(match[3], match[4])
            hidden = "" if active else ' style="display:none;"'
            return f'<span class="subscribed"{hidden}>{match[1]}{" active" if active else ""}{match[2]}'

        text = self._SUBGROUP_CONTROL.sub(subgroup, text)
        return self._SHOW_CONTROL.sub(
            lambda match: f'{match[1]}{" active" if on(match[3], None) else ""}{match[2]}', text)

    def _page(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = request.url.params
        logged_in = self._logged_in(request)
        if path in self.page_overrides:
            return httpx.Response(200, text=self.page_overrides[path])
        if path == "/":
            text = self._fixture("catalog_home.html")
            if not logged_in:
                text = text.replace("js-subscribe_bangumi active", "js-subscribe_bangumi")
            else:
                text = text.replace("</body>", self._my_bangumi_link() + "</body>")
            return httpx.Response(200, text=self._layout(text, logged_in))
        if path == "/Home/BangumiCoverFlowByDayOfWeek":
            if params.get("year") == "2026" and params.get("seasonStr") == "春":
                return httpx.Response(200, text=self._fixture("catalog_coverflow_2026_spring.html"))
            return httpx.Response(200, text="")
        if path == "/Home/Search":
            return httpx.Response(200, text=self._fixture("search_page.html"))
        if path == "/Home/ExpandBangumi" and params.get("bangumiId") == "4031":
            text = self._fixture("expand_bangumi_4031.html")
            return httpx.Response(200, text=text if logged_in else text.replace(" js-subscribed", ""))
        if path == "/Home/Bangumi/4031":
            page = self._marked(self._fixture("bangumi_page_4031.html"), logged_in)
            return httpx.Response(200, text=self._layout(page, logged_in))
        if path == "/Home/ExpandEpisodeTable":
            return httpx.Response(200, text=self.episode_table(
                params.get("bangumiId"), params.get("subtitleGroupId")
            ))
        if path.startswith("/images/Bangumi/"):
            return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
        if path.startswith("/Home/ExpandBangumi") or path.startswith("/Home/Bangumi/"):
            return httpx.Response(200, text="<html><body></body></html>")
        return httpx.Response(404, text="not found")

    _EMPTY_TABLE = '<div class="episode-table"><table class="table"><tbody></tbody></table></div>'

    def episode_table(self, bangumi_id: Optional[str], subgroup_id: Optional[str]) -> str:
        """The full episode table of one subgroup, as Mikan answers
        ``ExpandEpisodeTable``: never another subgroup's table."""
        if bangumi_id != "4031" or not subgroup_id:
            return self._EMPTY_TABLE
        if subgroup_id == "583":
            return self._fixture("episode_table_4031_583.html")
        page = self._fixture("bangumi_page_4031.html")
        match = re.search(
            rf'<div class="subgroup-text" id="{re.escape(subgroup_id)}">[\s\S]*?'
            r'(<div class="episode-table">[\s\S]*?)<a class="episode-expand',
            page,
        )
        return match.group(1) if match else self._EMPTY_TABLE
