"""Webhook redirects (Wave 3B review P1 #6): requests.post followed them,
httpx.post stops at the first answer. A same-origin 307/308 is followed with
the same body; a redirect to another origin is never sent the token."""

from unittest.mock import patch

import httpx
import pytest

from module.services.notification import (
    MAX_REDIRECTS,
    BarkNotification,
    WecomNotification,
    post_notification,
)


class Hooks:
    """A local transport: records every request and answers by path."""

    def __init__(self, routes):
        self.routes = routes
        self.seen: list[tuple[str, bytes]] = []
        self.client = httpx.Client(transport=httpx.MockTransport(self.answer))

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((str(request.url), request.read()))
        status, location = self.routes.get(str(request.url), (404, None))
        headers = {"location": location} if location else {}
        return httpx.Response(status, headers=headers)

    def post(self, url, **kwargs):
        return self.client.post(url, **kwargs)


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize(
    "location", ["https://hook.example/v2/send", "/v2/send", "https://hook.example:443/v2/send"]
)
def test_a_same_origin_redirect_reaches_the_new_endpoint(status, location):
    hooks = Hooks({
        "https://hook.example/send": (status, location),
        "https://hook.example/v2/send": (200, None),
    })
    with patch("httpx.post", hooks.post):
        sent = WecomNotification(token="secret-key", chat_id="https://hook.example/send").send("T", "M")
    assert sent is True
    assert [url for url, _ in hooks.seen] == ["https://hook.example/send", "https://hook.example/v2/send"]
    assert hooks.seen[0][1] == hooks.seen[1][1]
    assert b"secret-key" in hooks.seen[1][1]


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/send",
        "http://hook.example/send2",
        "https://hook.example:8443/send",
        "//evil.example/send",
    ],
)
def test_a_redirect_to_another_origin_is_refused_and_sends_nothing(status, location):
    hooks = Hooks({"https://hook.example/send": (status, location)})
    with patch("httpx.post", hooks.post):
        sent = WecomNotification(token="secret-key", chat_id="https://hook.example/send").send("T", "M")
    assert sent is False
    assert [url for url, _ in hooks.seen] == ["https://hook.example/send"]


def test_redirects_stop_after_the_limit():
    routes = {f"https://hook.example/{n}": (307, f"/{n + 1}") for n in range(10)}
    hooks = Hooks(routes)
    with patch("httpx.post", hooks.post):
        resp = post_notification("https://hook.example/0", {"k": "v"})
    assert resp.status_code == 307
    assert len(hooks.seen) == MAX_REDIRECTS + 1


def test_other_redirects_are_not_followed():
    hooks = Hooks({"https://api.day.app/push": (302, "https://api.day.app/v2/push")})
    with patch("httpx.post", hooks.post):
        assert BarkNotification(token="device").send("T", "M") is False
    assert len(hooks.seen) == 1
