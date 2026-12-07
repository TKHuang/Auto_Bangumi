"""tests/no_real_mikan.py refuses the real Mikan by every path out of the
process, and only the real Mikan."""

import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import requests

from tests import no_real_mikan
from tests.no_real_mikan import RealMikanRefused, is_real_mikan

SRC = Path(__file__).resolve().parents[1]


class _Proxy(BaseHTTPRequestHandler):
    """A forward proxy that answers every request itself, and a site that
    redirects /to-mikan to the real Mikan."""

    seen: list[str] = []

    def do_GET(self):
        self.seen.append(self.path)
        if self.path.endswith("/to-mikan"):
            self.send_response(302)
            self.send_header("Location", "https://mikanani.me/Home")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"answered by the proxy"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_CONNECT(self):
        self.seen.append(f"CONNECT {self.path}")
        self.send_response(502)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def proxy():
    _Proxy.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def refused():
    """Hands the attempts a test makes on purpose to the test, not to the guard."""
    yield no_real_mikan.attempts
    no_real_mikan.attempts.clear()


@pytest.mark.parametrize(
    ("host", "real"),
    [
        ("mikanani.me", True),
        ("MIKANANI.ME.", True),
        ("www.mikanani.me", True),
        ("mikanime.tv", True),
        ("api.mikanime.tv:443", True),
        (b"mikanani.me", True),
        ("notmikanani.me", False),
        ("mikanani.me.example.com", False),
        ("xmikanime.tv", False),
        ("127.0.0.1", False),
        (None, False),
    ],
)
def test_only_mikan_and_its_subdomains_are_real_mikan(host, real):
    assert is_real_mikan(host) is real


@pytest.mark.parametrize(
    "url", ["https://mikanani.me/RSS/Bangumi", "http://www.mikanani.me/", "https://mikanime.tv/"]
)
def test_a_direct_httpx_request_is_refused(url, refused):
    with httpx.Client() as client, pytest.raises(RealMikanRefused):
        client.get(url)
    assert refused


def test_a_proxied_httpx_request_is_refused_before_it_reaches_the_proxy(proxy, refused):
    with httpx.Client(proxy=proxy) as client:
        with pytest.raises(RealMikanRefused):
            client.get("https://mikanani.me/Home")
        with pytest.raises(RealMikanRefused):
            client.get("http://mikanime.tv/RSS/Bangumi")
    assert _Proxy.seen == []
    assert len(refused) == 2


async def test_a_proxied_async_httpx_request_is_refused(proxy, refused):
    async with httpx.AsyncClient(proxy=proxy) as client:
        with pytest.raises(RealMikanRefused):
            await client.get("https://www.mikanani.me/Home")
    assert _Proxy.seen == []


def test_an_ip_request_that_names_mikan_in_its_host_header_is_refused(refused):
    with httpx.Client() as client, pytest.raises(RealMikanRefused):
        client.get("http://127.0.0.1:9/", headers={"Host": "mikanani.me"})


def test_a_redirect_to_mikan_is_refused(proxy, refused):
    with httpx.Client(proxy=proxy, follow_redirects=True) as client:
        with pytest.raises(RealMikanRefused):
            client.get("http://feeds.example.invalid/to-mikan")
    assert _Proxy.seen == ["http://feeds.example.invalid/to-mikan"]


def test_a_proxied_requests_request_is_refused(proxy, refused):
    with pytest.raises(RealMikanRefused):
        requests.get("https://mikanani.me/Home", proxies={"https": proxy, "http": proxy}, timeout=5)
    assert _Proxy.seen == []


def test_a_dns_lookup_is_refused(refused):
    with pytest.raises(RealMikanRefused):
        socket.getaddrinfo("mikanani.me", 443)


def test_a_host_that_only_ends_like_mikan_goes_through(proxy):
    with httpx.Client(proxy=proxy) as client:
        assert client.get("http://notmikanani.me/").text == "answered by the proxy"
    assert _Proxy.seen == ["http://notmikanani.me/"]
    assert no_real_mikan.attempts == []


SWALLOWED = '''
import socket

import httpx
import pytest


@pytest.fixture(scope="module")
def swallowed_before_any_test():
    try:
        httpx.get("https://mikanani.me/Home")
    except OSError:
        pass


@pytest.fixture
def swallowed():
    try:
        socket.getaddrinfo("mikanime.tv", 443)
    except OSError:
        pass


def test_module_fixture(swallowed_before_any_test):
    pass


def test_fixture(swallowed):
    pass


def test_clean():
    pass
'''


def test_an_attempt_a_fixture_swallows_still_fails_its_test(tmp_path):
    (tmp_path / "conftest.py").write_text(
        "from tests.no_real_mikan import no_real_mikan, pytest_sessionfinish  # noqa: F401\n"
    )
    (tmp_path / "test_swallowed.py").write_text(SWALLOWED)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
        cwd=tmp_path, env=dict(os.environ, PYTHONPATH=str(SRC)),
        capture_output=True, text=True, timeout=120,
    )
    assert run.returncode == 1, run.stdout + run.stderr
    assert "3 passed, 2 errors" in run.stdout, run.stdout
    assert "ERROR at teardown of test_module_fixture" in run.stdout
    assert "ERROR at teardown of test_fixture" in run.stdout
    assert "tried the real Mikan" in run.stdout
