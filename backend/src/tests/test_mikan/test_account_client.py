"""Login, transparent re-login and the anti-lockout rule of the Mikan
account client, against the in-memory Mikan site."""
import asyncio

import pytest

from module.mikan.account_client import (
    AUTH_FAILED,
    LOGIN_REQUIRED,
    UNEXPECTED,
    UNREACHABLE,
    MikanAccountError,
    extract_my_bangumi_url,
    looks_like_login_page,
)
from tests.fake_mikan import IDENTITY, TOKEN, FakeMikan

pytestmark = pytest.mark.asyncio


@pytest.fixture
def site():
    return FakeMikan()


@pytest.fixture
def account(site, tmp_path):
    return site.client(tmp_path / "mikan_session.enc")


async def test_login_saves_session_and_finds_my_bangumi(site, account):
    site.subscriptions[(4031, 583)] = 2
    snap = await account.login("owner", "s3cret")

    assert snap.state == "logged_in"
    assert snap.username == "owner"
    assert snap.my_bangumi_rss_url == f"https://mikanani.me/RSS/MyBangumi?token={TOKEN}"
    saved = account._store.load()
    assert saved.password == "s3cret"
    assert IDENTITY in saved.cookies
    assert saved.auth_failed is False


async def test_wrong_password_on_login_raises_and_saves_nothing(site, account):
    with pytest.raises(MikanAccountError) as err:
        await account.login("owner", "wrong")

    assert err.value.code == AUTH_FAILED
    assert account._store.load() is None
    assert "wrong" not in err.value.message


@pytest.mark.parametrize("failure,code", [
    ("timeout", UNREACHABLE), ("connect", UNREACHABLE), (503, UNREACHABLE),
    (403, UNREACHABLE), (500, UNREACHABLE), (400, UNEXPECTED),
])
async def test_login_failures_other_than_credentials_never_mark_auth_failed(site, account, failure, code):
    await account.login("owner", "s3cret")
    site.expire_sessions()
    site.login_fail = failure

    with pytest.raises(MikanAccountError) as err:
        await account.verify()

    assert err.value.code == code
    assert account._store.load().auth_failed is False
    site.login_fail = None
    snap = await account.verify()
    assert snap.state == "logged_in"


async def test_expired_cookie_logs_in_again_transparently(site, account):
    await account.login("owner", "s3cret")
    old = account._store.load().cookies[IDENTITY]
    site.expire_sessions()

    await account.subscribe_bangumi(4031, 583, 2)

    assert site.subscriptions == {(4031, 583): 2}
    assert site.login_posts == 2
    assert account._store.load().cookies[IDENTITY] != old


async def test_concurrent_requests_with_expired_cookie_log_in_once(site, account):
    await account.login("owner", "s3cret")
    site.expire_sessions()
    site.login_delay = 0.05

    await asyncio.gather(*(account.subscribe_bangumi(4000 + i, 1) for i in range(6)))

    assert site.login_posts == 2
    assert len(site.subscriptions) == 6


async def test_a_public_page_read_logged_out_with_saved_cookies_logs_in_again(site, account):
    """Mikan still serves public pages to a dead cookie, only without the
    account's marks; the client notices the logged-out header and logs in."""
    site.subscriptions[(4031, 583)] = 2
    await account.login("owner", "s3cret")
    site.expire_sessions()

    page = await account.fetch_page("/")

    assert 'id="logoutForm"' in page
    assert "js-subscribe_bangumi active" in page
    assert site.login_posts == 2
    assert account.snapshot().state == "logged_in"


async def test_a_public_page_read_logged_out_with_a_changed_password_stays_readable(site, account):
    await account.login("owner", "s3cret")
    site.expire_sessions()
    site.password = "changed"

    page = await account.fetch_page("/")

    assert "#modal-login" in page
    assert account.snapshot().state == "auth_failed"
    await account.fetch_page("/")
    assert site.login_posts == 2


async def test_a_public_page_without_a_saved_login_never_logs_in(site, account):
    page = await account.fetch_page("/")

    assert "#modal-login" in page
    assert site.login_posts == 0


async def test_changed_password_marks_auth_failed_and_stops_logging_in(site, account):
    await account.login("owner", "s3cret")
    site.expire_sessions()
    site.password = "changed"

    with pytest.raises(MikanAccountError) as err:
        await account.unsubscribe_bangumi(4031, 583)
    assert err.value.code == AUTH_FAILED
    assert account.snapshot().state == "auth_failed"
    posts = site.login_posts

    for _ in range(3):
        with pytest.raises(MikanAccountError) as again:
            await account.subscribe_bangumi(4031, 583)
        assert again.value.code == AUTH_FAILED
    assert site.login_posts == posts

    snap = await account.login("owner", "changed")
    assert snap.state == "logged_in"
    await account.subscribe_bangumi(4031, 583)


async def test_concurrent_requests_with_changed_password_post_the_login_once(site, account):
    await account.login("owner", "s3cret")
    site.expire_sessions()
    site.password = "changed"
    site.login_delay = 0.02

    results = await asyncio.gather(
        *(account.subscribe_bangumi(4000 + i, 1) for i in range(5)), return_exceptions=True
    )

    assert {r.code for r in results} == {AUTH_FAILED}
    assert site.login_posts == 2


async def test_no_saved_login_needs_login(site, account):
    with pytest.raises(MikanAccountError) as err:
        await account.subscribe_bangumi(4031, 583)
    assert err.value.code == LOGIN_REQUIRED
    assert site.login_posts == 0


async def test_unreachable_subscription_keeps_login(site, account):
    await account.login("owner", "s3cret")
    site.fail = "timeout"
    with pytest.raises(MikanAccountError) as err:
        await account.unsubscribe_bangumi(4031, 583)
    assert err.value.code == UNREACHABLE
    site.fail = None
    assert account.snapshot().state == "logged_in"


async def test_my_bangumi_url_is_learned_after_the_first_subscribe(site, account):
    """Mikan shows the MyBangumi link only once the account subscribes
    something, so a fresh account learns it after its first subscribe."""
    assert (await account.login("owner", "s3cret")).my_bangumi_rss_url is None

    await account.subscribe_bangumi(4031, 583, 2)

    assert account.snapshot().my_bangumi_rss_url == f"https://mikanani.me/RSS/MyBangumi?token={TOKEN}"
    assert site.subscriptions == {(4031, 583): 2}


async def test_unsubscribing_a_show_not_subscribed_is_a_success(site, account):
    """Mikan answers {"success": true} either way."""
    await account.login("owner", "s3cret")
    await account.unsubscribe_bangumi(4031, 583)
    assert site.subscriptions == {}


async def test_an_explicit_refusal_is_unexpected(site, account):
    await account.login("owner", "s3cret")
    site.unsubscribe_answer = {"success": False, "message": "server busy"}
    with pytest.raises(MikanAccountError) as err:
        await account.unsubscribe_bangumi(4031, 583)
    assert err.value.code == UNEXPECTED


async def test_new_base_url_drops_cookies_but_keeps_credentials(site, tmp_path):
    path = tmp_path / "s.enc"
    await site.client(path).login("owner", "s3cret")
    moved = site.client(path, base_url="https://mikanime.tv")

    session = moved._load()
    assert session.cookies == {}
    assert session.password == "s3cret"


async def test_logout_forgets_everything(site, account):
    await account.login("owner", "s3cret")
    await account.logout()
    assert account.snapshot().state == "logged_out"
    assert not account._store.path.exists()


async def test_generation_changes_with_login_and_subscriptions(site, account):
    start = account.generation
    await account.login("owner", "s3cret")
    after_login = account.generation
    await account.subscribe_bangumi(1, 2)
    assert start < after_login < account.generation


async def test_login_page_and_my_bangumi_helpers():
    from tests.fake_mikan import FIXTURES

    page = (FIXTURES / "login_page.html").read_text()
    assert looks_like_login_page(page)
    assert not looks_like_login_page("<html><body>ok</body></html>")
    assert extract_my_bangumi_url(
        'x <a href="http://mikanani.me/RSS/MyBangumi?token=ab%2Bc&amp;x=1">', "https://mikanani.me/"
    ) == "https://mikanani.me/RSS/MyBangumi?token=ab%2Bc"
    assert extract_my_bangumi_url("nothing", "https://mikanani.me") is None
