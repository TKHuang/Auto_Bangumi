"""Every outgoing client takes the configured proxy as its own argument.

The fake proxies below answer requests themselves, so nothing leaves the
machine: a response that names the proxy proves the request went through it.
"""

import socket
import socketserver
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from module.conf import settings
from module.conf.models import Proxy
from module.mikan.client import MikanClient
from module.network import RequestContent
from module.network.proxy import proxy_url

ORIGINAL_SOCKET = socket.socket


class _HTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind looks up the host's FQDN, which can stall on DNS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def _serve(server):
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return server


class _Answer(BaseHTTPRequestHandler):
    """Answers every GET with ``<label>:<request target>``."""

    label = "origin"

    def do_GET(self):
        body = f"{self.label}:{self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _HttpProxy(_Answer):
    label = "http-proxy"


class _Socks5(socketserver.StreamRequestHandler):
    """A SOCKS5 server that wants user/pass, records the CONNECT target and
    answers the tunnelled HTTP request itself."""

    targets: list[tuple[str, int]] = []
    logins: list[tuple[str, str]] = []

    def handle(self):
        r, w = self.rfile, self.wfile
        _ver, n = r.read(2)
        methods = r.read(n)
        assert 2 in methods
        w.write(b"\x05\x02")
        _ver, ulen = r.read(2)
        user = r.read(ulen).decode()
        (plen,) = r.read(1)
        self.logins.append((user, r.read(plen).decode()))
        w.write(b"\x01\x00")
        _ver, _cmd, _rsv, atyp = r.read(4)
        assert atyp == 3, "the client resolved the name itself"
        (hlen,) = r.read(1)
        host = r.read(hlen).decode()
        (port,) = struct.unpack("!H", r.read(2))
        self.targets.append((host, port))
        w.write(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", port))
        request_line = r.readline().decode()
        while r.readline() not in (b"\r\n", b""):
            pass
        body = f"socks:{request_line.split()[1]}".encode()
        w.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        w.flush()


@pytest.fixture
def servers():
    started = [
        _serve(_HTTPServer(("127.0.0.1", 0), _Answer)),
        _serve(_HTTPServer(("127.0.0.1", 0), _HttpProxy)),
        _serve(socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Socks5)),
    ]
    _Socks5.targets, _Socks5.logins = [], []
    yield [s.server_address[1] for s in started]
    for server in started:
        server.shutdown()
        server.server_close()


def _use_proxy(monkeypatch, **fields):
    monkeypatch.setattr(settings, "proxy", Proxy(**fields))


def _fetch(url: str) -> str:
    with RequestContent() as req:
        return req.get_url(url, retry=1).text


@pytest.mark.unit
class TestProxyUrl:
    def test_off(self):
        assert proxy_url(Proxy(enable=False, type="http", host="h", port=1)) is None

    def test_http_and_https_types_use_an_http_proxy(self):
        assert proxy_url(Proxy(enable=True, type="http", host="h", port=8080)) == "http://h:8080"
        assert proxy_url(Proxy(enable=True, type="https", host="h", port=8080)) == "http://h:8080"

    def test_socks5_resolves_names_at_the_proxy(self):
        assert proxy_url(Proxy(enable=True, type="socks5", host="h", port=1080)) == "socks5h://h:1080"

    def test_credentials_are_escaped(self):
        url = proxy_url(
            Proxy(enable=True, type="http", host="h", port=1, username="a@b", password="p:w/d")
        )
        assert url == "http://a%40b:p%3Aw%2Fd@h:1"

    @pytest.mark.parametrize(
        "kind, host, url",
        [
            ("socks5", "::1", "socks5h://[::1]:1080"),
            ("socks5", "2001:db8::1", "socks5h://[2001:db8::1]:1080"),
            ("http", "2001:db8::1", "http://[2001:db8::1]:1080"),
            ("socks5", "[2001:db8::1]", "socks5h://[2001:db8::1]:1080"),
            ("socks5", " ::1 ", "socks5h://[::1]:1080"),
            ("socks5", "fe80::1%eth0", "socks5h://[fe80::1%25eth0]:1080"),
            ("socks5", "127.0.0.1", "socks5h://127.0.0.1:1080"),
            ("http", "proxy.lan", "http://proxy.lan:1080"),
        ],
    )
    def test_an_ipv6_host_is_bracketed_and_the_client_builds(self, kind, host, url):
        built = proxy_url(Proxy(enable=True, type=kind, host=host, port=1080))
        assert built == url
        httpx.Client(proxy=built).close()

    def test_an_ipv6_host_keeps_its_escaped_credentials(self):
        url = proxy_url(
            Proxy(enable=True, type="socks5", host="2001:db8::1", port=1080,
                  username="u@x", password="p:w/d")
        )
        assert url == "socks5h://u%40x:p%3Aw%2Fd@[2001:db8::1]:1080"
        httpx.Client(proxy=url).close()

    def test_unsupported_type_means_no_proxy(self):
        assert proxy_url(Proxy(enable=True, type="socks4", host="h", port=1)) is None


@pytest.mark.unit
class TestRequestContentProxy:
    def test_without_proxy_connects_directly(self, servers, monkeypatch):
        origin, _http, _socks = servers
        _use_proxy(monkeypatch, enable=False)
        assert _fetch(f"http://127.0.0.1:{origin}/rss") == "origin:/rss"

    def test_http_proxy_carries_the_request(self, servers, monkeypatch):
        _origin, http_proxy, _socks = servers
        _use_proxy(monkeypatch, enable=True, type="http", host="127.0.0.1", port=http_proxy)
        body = _fetch("http://feeds.example.invalid/RSS/Bangumi")
        assert body == "http-proxy:http://feeds.example.invalid/RSS/Bangumi"

    def test_socks5_proxy_carries_the_request_without_patching_socket(self, servers, monkeypatch):
        origin, _http, socks = servers
        _use_proxy(
            monkeypatch, enable=True, type="socks5", host="127.0.0.1", port=socks,
            username="ab", password="secret",
        )
        assert _fetch("http://feeds.example.invalid:8080/rss") == "socks:/rss"
        assert _Socks5.targets == [("feeds.example.invalid", 8080)]
        assert _Socks5.logins == [("ab", "secret")]
        assert socket.socket is ORIGINAL_SOCKET

        _use_proxy(monkeypatch, enable=False)
        assert _fetch(f"http://127.0.0.1:{origin}/after") == "origin:/after"
        assert _Socks5.targets == [("feeds.example.invalid", 8080)]
        assert socket.socket is ORIGINAL_SOCKET

    def test_a_socks5_request_in_flight_leaves_other_connections_direct(self, servers, monkeypatch):
        origin, _http, socks = servers
        _use_proxy(monkeypatch, enable=True, type="socks5", host="127.0.0.1", port=socks)
        with RequestContent():
            with socket.create_connection(("127.0.0.1", origin)) as direct:
                direct.sendall(b"GET /direct HTTP/1.0\r\n\r\n")
                assert direct.makefile("rb").read().endswith(b"origin:/direct")
        assert _Socks5.targets == []


@pytest.mark.unit
class TestMikanClientProxy:
    async def test_mikan_requests_go_through_the_proxy(self, servers):
        _origin, http_proxy, _socks = servers
        async with MikanClient(
            "http://mikan.example.invalid", 5, proxy=f"http://127.0.0.1:{http_proxy}"
        ) as client:
            html, status = await client.fetch_episode_page("abc")
        assert status == 200
        assert html == "http-proxy:http://mikan.example.invalid/Home/Episode/abc"

    async def test_mikan_without_proxy_connects_directly(self, servers):
        origin, _http, _socks = servers
        async with MikanClient(f"http://127.0.0.1:{origin}", 5) as client:
            html, _status = await client.fetch_episode_page("abc")
        assert html == "origin:/Home/Episode/abc"
