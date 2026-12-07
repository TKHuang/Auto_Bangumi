"""Tests never reach the real Mikan.

Importing this module refuses, at the call, a DNS lookup of a Mikan host and
every httpx or requests request whose URL or Host header names one, before it
leaves the process: through a proxy (where no lookup happens) and on each
redirect too. Code that swallows the error still fails the test: the fixture
fails the test that made or followed the attempt, fixture setup included, and
the session hook fails the run for attempts outside a test.
"""

from __future__ import annotations

import socket
from urllib.parse import urlsplit

import httpx
import pytest

REAL_MIKAN = ("mikanani.me", "mikanime.tv")
attempts: list[str] = []


class RealMikanRefused(OSError):
    pass


def is_real_mikan(host: str | bytes | None) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    name = (host or "").strip().lower()
    if name.count(":") == 1:
        name = name.split(":")[0]
    name = name.rstrip(".")
    return any(name == domain or name.endswith("." + domain) for domain in REAL_MIKAN)


def refuse(*hosts: str | bytes | None, via: str) -> None:
    for host in hosts:
        if is_real_mikan(host):
            attempts.append(f"{via} {host!r}")
            raise RealMikanRefused(
                f"tests never reach the real Mikan ({host!r} by {via}); "
                "use tests/fake_mikan.py or patch the client"
            )


_getaddrinfo = socket.getaddrinfo
_handle_request = httpx.HTTPTransport.handle_request
_handle_async_request = httpx.AsyncHTTPTransport.handle_async_request


def _guarded_getaddrinfo(host, *args, **kwargs):
    refuse(host, via="DNS")
    return _getaddrinfo(host, *args, **kwargs)


def _guarded_handle_request(self, request: httpx.Request) -> httpx.Response:
    refuse(request.url.host, request.headers.get("host"), via="httpx")
    return _handle_request(self, request)


async def _guarded_handle_async_request(self, request: httpx.Request) -> httpx.Response:
    refuse(request.url.host, request.headers.get("host"), via="httpx")
    return await _handle_async_request(self, request)


socket.getaddrinfo = _guarded_getaddrinfo
httpx.HTTPTransport.handle_request = _guarded_handle_request
httpx.AsyncHTTPTransport.handle_async_request = _guarded_handle_async_request

try:
    from requests.adapters import HTTPAdapter
except ImportError:
    pass
else:
    _send = HTTPAdapter.send

    def _guarded_send(self, request, *args, **kwargs):
        refuse(urlsplit(request.url).hostname, request.headers.get("Host"), via="requests")
        return _send(self, request, *args, **kwargs)

    HTTPAdapter.send = _guarded_send


def _taken() -> list[str]:
    taken = list(attempts)
    attempts.clear()
    return taken


@pytest.fixture(autouse=True)
def no_real_mikan():
    yield
    if taken := _taken():
        pytest.fail(
            f"The test, or a fixture it uses, tried the real Mikan ({', '.join(taken)}). "
            "Use tests/fake_mikan.py, or patch the client as tests/test_e2e/conftest.py does."
        )


def pytest_sessionfinish(session):
    if taken := _taken():
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        print(f"\nThe run tried the real Mikan outside any test: {', '.join(taken)}")
