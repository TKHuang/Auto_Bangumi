"""What the Mikan account client must never do (Wave 3B review): take an
answer it cannot read for a success, send the saved password or cookies to
a site the owner did not log in to, follow a redirect off that site, let a
login that was in flight undo a logout, or lock the account on an answer
that is not a refusal."""
import asyncio

import httpx
import pytest

from module.mikan.account_client import (
    INSECURE_SITE,
    LOGIN_REQUIRED,
    SITE_CHANGED,
    UNEXPECTED,
    MikanAccountError,
)
from tests.fake_mikan import IDENTITY, FakeMikan

pytestmark = pytest.mark.asyncio


@pytest.fixture
def site():
    return FakeMikan()


@pytest.fixture
async def account(site, tmp_path):
    client = site.client(tmp_path / "mikan_session.enc")
    await client.login("owner", "s3cret")
    site.requests.clear()
    site.calls.clear()
    return client


def _sent_secret(site: FakeMikan) -> list[str]:
    """Requests that carried the password or a login cookie."""
    leaks = []
    for request in site.requests:
        body = request.content.decode(errors="ignore") if request.content else ""
        if "s3cret" in body or IDENTITY in request.headers.get("cookie", ""):
            leaks.append(str(request.url))
    return leaks


# ---------------------------------------------------------- remote answers


@pytest.mark.parametrize("answer", [
    httpx.Response(200, json={}),
    httpx.Response(200, json={"message": "ok"}),
    httpx.Response(200, json={"success": "true"}),
    httpx.Response(200, json=[True]),
    httpx.Response(200, text="not json"),
    httpx.Response(200, text="<html><body>maintenance</body></html>"),
])
async def test_an_unsubscribe_answer_without_an_explicit_success_is_unexpected(site, account, answer):
    site.subscriptions[(4031, 583)] = 2
    site.unsubscribe_answer = answer

    with pytest.raises(MikanAccountError) as err:
        await account.unsubscribe_bangumi(4031, 583)

    assert err.value.code == UNEXPECTED
    assert site.subscriptions == {(4031, 583): 2}


async def test_a_subscribe_answer_without_an_explicit_success_is_unexpected(site, account):
    site.subscribe_answer = httpx.Response(200, json={})

    with pytest.raises(MikanAccountError) as err:
        await account.subscribe_bangumi(4031, 583, 2)

    assert err.value.code == UNEXPECTED


# ------------------------------------------------------- the bound site


@pytest.mark.parametrize("new_base", [
    "https://evil.example",
    "https://mikanime.tv",
    "http://mikanani.me",
    "https://mikanani.me:8443",
])
async def test_a_changed_site_gets_neither_password_nor_cookies(site, tmp_path, new_base):
    path = tmp_path / "s.enc"
    await site.client(path).login("owner", "s3cret")
    site.requests.clear()
    moved = site.client(path, base_url=new_base)

    assert moved.snapshot().state == "site_changed"
    with pytest.raises(MikanAccountError) as err:
        await moved.verify()
    assert err.value.code == SITE_CHANGED
    with pytest.raises(MikanAccountError) as err:
        await moved.unsubscribe_bangumi(4031, 583)
    assert err.value.code == SITE_CHANGED
    await moved.fetch_page("/")

    assert _sent_secret(site) == []
    assert site.login_posts == 1


async def test_logging_in_again_binds_the_new_site(site, tmp_path):
    path = tmp_path / "s.enc"
    await site.client(path).login("owner", "s3cret")
    moved = site.client(path, base_url="https://mikanime.tv")

    snap = await moved.login("owner", "s3cret")

    assert snap.state == "logged_in"
    assert snap.base_url == "https://mikanime.tv"


async def test_login_refuses_a_plain_http_site(site, tmp_path):
    client = site.client(tmp_path / "s.enc", base_url="http://mikanani.me")

    with pytest.raises(MikanAccountError) as err:
        await client.login("owner", "s3cret")

    assert err.value.code == INSECURE_SITE
    assert site.requests == []


async def test_login_allows_plain_http_on_loopback(site, tmp_path):
    """The fake sets a Secure cookie, which httpx keeps off plain HTTP, so
    only the password POST is checked here."""
    client = site.client(tmp_path / "s.enc", base_url="http://127.0.0.1:9999")
    try:
        await client.login("owner", "s3cret")
    except MikanAccountError as exc:
        assert exc.code != INSECURE_SITE
    assert site.login_posts == 1


# ------------------------------------------------------------ redirects


@pytest.mark.parametrize("location", [
    "https://evil.example/collect",
    "//evil.example/collect",
    "https://mikanani.me:8443/x",
])
async def test_a_page_redirect_off_the_site_is_not_followed(site, account, location):
    site.responses["/Home/Bangumi/1"] = httpx.Response(302, headers={"location": location})

    with pytest.raises(MikanAccountError) as err:
        await account.fetch_page("/Home/Bangumi/1")

    assert err.value.code == UNEXPECTED
    assert {r.url.host for r in site.requests} == {"mikanani.me"}
    assert all(r.url.port in (None, 443) for r in site.requests)


async def test_a_redirect_to_plain_http_on_the_site_goes_on_over_https(site, account):
    site.responses["/Home/Bangumi/1"] = httpx.Response(
        302, headers={"location": "http://mikanani.me/Home/Bangumi/4031"}
    )

    await account.fetch_page("/Home/Bangumi/1")

    assert all(r.url.scheme == "https" for r in site.requests)


async def test_a_poster_redirect_is_never_followed(site, account):
    site.responses["/images/Bangumi/202607/a.jpg"] = httpx.Response(
        302, headers={"location": "https://mikanani.me/images/Bangumi/202607/b.jpg"}
    )

    with pytest.raises(MikanAccountError) as err:
        await account.fetch_bytes("/images/Bangumi/202607/a.jpg")

    assert err.value.code == UNEXPECTED
    assert [r.url.path for r in site.requests] == ["/images/Bangumi/202607/a.jpg"]


# --------------------------------------------------------- size limits


async def test_a_page_larger_than_the_limit_is_refused(site, account, monkeypatch):
    from module.mikan import account_client

    monkeypatch.setattr(account_client, "MAX_PAGE_BYTES", 1000)
    site.responses["/Home/Bangumi/1"] = httpx.Response(200, text="x" * 5000)

    with pytest.raises(MikanAccountError) as err:
        await account.fetch_page("/Home/Bangumi/1")
    assert err.value.code == UNEXPECTED


async def test_a_poster_larger_than_the_limit_is_refused(site, account):
    site.responses["/images/Bangumi/big.jpg"] = httpx.Response(
        200, content=b"\0" * 2000, headers={"content-type": "image/jpeg"}
    )

    with pytest.raises(MikanAccountError) as err:
        await account.fetch_bytes("/images/Bangumi/big.jpg", max_bytes=1000)
    assert err.value.code == UNEXPECTED


# ----------------------------------------------- logout and account switch


async def test_a_login_in_flight_cannot_undo_a_logout(site, account):
    site.expire_sessions()
    site.login_gate = asyncio.Event()
    verify = asyncio.create_task(account.verify())
    while site.login_posts < 2:
        await asyncio.sleep(0)

    await account.logout()
    site.login_gate.set()

    with pytest.raises(MikanAccountError) as err:
        await verify
    assert err.value.code == LOGIN_REQUIRED
    assert account.snapshot().state == "logged_out"
    assert not account._store.path.exists()


async def test_a_subscription_waiting_for_a_login_is_not_sent_after_a_logout(site, account):
    site.expire_sessions()
    site.login_gate = asyncio.Event()
    subscribe = asyncio.create_task(account.subscribe_bangumi(4031, 583, 2))
    while site.login_posts < 2:
        await asyncio.sleep(0)

    await account.logout()
    site.login_gate.set()

    with pytest.raises(MikanAccountError):
        await subscribe
    assert site.subscriptions == {}
    assert account.snapshot().state == "logged_out"


async def test_a_subscription_is_not_resent_with_the_login_made_meanwhile(site, account):
    """The request found its cookies dead; meanwhile the owner logged in
    again (as anyone). The request is not repeated with the new login."""
    site.expire_sessions()
    real_relogin = account._relogin

    async def relogin_after_a_new_login(*args):
        await account.login("owner", "s3cret")
        return await real_relogin(*args)

    account._relogin = relogin_after_a_new_login

    with pytest.raises(MikanAccountError) as err:
        await account.subscribe_bangumi(4031, 583, 2)
    assert err.value.code == LOGIN_REQUIRED
    assert site.subscriptions == {}


async def test_a_verify_that_ends_after_a_logout_saves_nothing(site, account):
    real_get = account._get

    async def logout_while_reading_my_bangumi(client, path, **kwargs):
        response = await real_get(client, path, **kwargs)
        if path == "/Home/MyBangumi":
            await account.logout()
        return response

    account._get = logout_while_reading_my_bangumi
    await account.verify()

    assert not account._store.path.exists()
    assert account.snapshot().state == "logged_out"


# ------------------------------------------------------ anti-lockout


async def test_a_login_answer_that_is_not_a_refusal_never_marks_auth_failed(site, account):
    site.expire_sessions()
    site.login_answer = httpx.Response(200, text="<html><body>维护中</body></html>")

    with pytest.raises(MikanAccountError) as err:
        await account.verify()

    assert err.value.code == UNEXPECTED
    assert account._store.load().auth_failed is False


async def test_a_public_page_that_asks_to_log_in_logs_in_again_then_reads_it(site, account):
    site.expire_sessions()
    original = site._page

    def page(request):
        if request.url.path == "/Home/Bangumi/4031" and not site._logged_in(request) \
                and IDENTITY in request.headers.get("cookie", ""):
            return httpx.Response(401)
        return original(request)

    site._page = page

    text = await account.fetch_page("/Home/Bangumi/4031")

    assert 'id="logoutForm"' in text
    assert site.login_posts == 2


async def test_a_public_page_that_asks_to_log_in_is_read_logged_out_when_the_login_fails(site, account):
    site.expire_sessions()
    site.password = "changed"
    original = site._page

    def page(request):
        if request.url.path == "/Home/Bangumi/4031" and IDENTITY in request.headers.get("cookie", ""):
            return httpx.Response(302, headers={"location": "/Account/Login?ReturnUrl=%2F"})
        return original(request)

    site._page = page

    text = await account.fetch_page("/Home/Bangumi/4031")

    assert 'data-target="#modal-login"' in text
    assert account._store.load().auth_failed is True


# ------------------------------------------------------ the page cache key


async def test_the_cache_generation_moves_after_mikan_answered(site, tmp_path):
    site.subscriptions[(1, 1)] = 0
    account = site.client(tmp_path / "s.enc")
    await account.login("owner", "s3cret")
    seen = []
    site.on_post = lambda: seen.append(account.generation)

    await account.subscribe_bangumi(4031, 583, 2)

    assert account.generation > seen[0]
