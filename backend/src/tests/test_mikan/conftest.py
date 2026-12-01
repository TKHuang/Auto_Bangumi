"""A small ``httpx_mock`` fixture for the Mikan client tests.

Every ``httpx.AsyncClient`` request in a test is answered from the responses
the test registered, matched by URL in registration order; a request nothing
matches fails the test, and so does a registered response nobody asked for.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
import pytest


@dataclass
class _Registered:
    url: str | None
    response: httpx.Response | None = None
    exception: Exception | None = None
    used: bool = False


class HTTPXMock:
    def __init__(self) -> None:
        self._registered: list[_Registered] = []
        self._requests: list[httpx.Request] = []

    def add_response(
        self,
        url: str | None = None,
        *,
        status_code: int = 200,
        text: str | None = None,
        content: bytes | None = None,
    ) -> None:
        body = content if content is not None else (text or "").encode()
        self._registered.append(
            _Registered(url, response=httpx.Response(status_code, content=body))
        )

    def add_exception(self, exception: Exception, url: str | None = None) -> None:
        self._registered.append(_Registered(url, exception=exception))

    def get_requests(self) -> list[httpx.Request]:
        return list(self._requests)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self._requests.append(request)
        for entry in self._registered:
            if not entry.used and entry.url in (None, str(request.url)):
                entry.used = True
                if entry.exception is not None:
                    raise entry.exception
                return httpx.Response(
                    entry.response.status_code,
                    content=entry.response.content,
                    request=request,
                )
        raise httpx.ConnectError(f"No response registered for {request.url}", request=request)

    def unused(self) -> list[str | None]:
        return [entry.url for entry in self._registered if not entry.used]


@pytest.fixture
def httpx_mock(monkeypatch) -> HTTPXMock:
    mock = HTTPXMock()

    async def handle(_transport, request: httpx.Request) -> httpx.Response:
        return mock._answer(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    yield mock
    assert not mock.unused(), f"Registered responses never requested: {mock.unused()}"
