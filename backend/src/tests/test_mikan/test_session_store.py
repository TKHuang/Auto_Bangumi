"""The encrypted Mikan login file: 0600, atomic, unreadable without the key."""
import os
import stat

from module.mikan.session_store import (
    MikanSession,
    MikanSessionStore,
    derive_fernet_key,
    mask_my_bangumi_url,
    token_tail,
)


def _session() -> MikanSession:
    return MikanSession(
        username="owner",
        password="s3cret-pass",
        base_url="https://mikanani.me",
        login_id="mikan-login-1",
        cookies={".AspNetCore.Identity.Application": "cookie-value-123"},
        my_bangumi_rss_url="https://mikanani.me/RSS/MyBangumi?token=abcdef123456",
        last_verified_at="2026-12-01T00:00:00+00:00",
    )


def test_round_trip_and_mode_0600(tmp_path):
    store = MikanSessionStore(tmp_path / "data" / "mikan_session.enc", secret="k1")
    store.save(_session())

    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert store.load() == _session()
    assert not list(store.path.parent.glob(".*.tmp"))


def test_file_holds_no_plain_secret(tmp_path):
    store = MikanSessionStore(tmp_path / "s.enc", secret="k1")
    store.save(_session())

    raw = store.path.read_bytes()
    for secret in (b"s3cret-pass", b"cookie-value-123", b"abcdef123456", b"owner"):
        assert secret not in raw


def test_other_key_reads_as_logged_out(tmp_path):
    MikanSessionStore(tmp_path / "s.enc", secret="k1").save(_session())

    assert MikanSessionStore(tmp_path / "s.enc", secret="k2").load() is None


def test_garbage_and_missing_read_as_logged_out(tmp_path):
    store = MikanSessionStore(tmp_path / "s.enc", secret="k1")
    assert store.load() is None
    store.path.write_bytes(b"not a fernet token")
    assert store.load() is None


def test_overwrite_keeps_0600_and_clear_removes(tmp_path):
    store = MikanSessionStore(tmp_path / "s.enc", secret="k1")
    store.save(_session())
    os.chmod(store.path, 0o644)
    changed = _session()
    changed.auth_failed = True
    store.save(changed)

    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert store.load().auth_failed is True
    store.clear()
    assert not store.path.exists()
    store.clear()


def test_key_is_hkdf_of_the_secret():
    assert derive_fernet_key("a") == derive_fernet_key("a")
    assert derive_fernet_key("a") != derive_fernet_key("b")
    assert len(derive_fernet_key("a")) == 44


def test_repr_hides_secrets():
    text = repr(_session())
    assert "s3cret-pass" not in text and "cookie-value-123" not in text


def test_cookie_list_form_is_accepted():
    session = MikanSession.from_dict({
        "username": "u", "password": "p", "base_url": "https://mikanani.me",
        "cookies": [{"name": "a", "value": "1", "domain": "mikanani.me"}],
    })
    assert session.cookies == {"a": "1"}


def test_mask_my_bangumi_url():
    url = "https://mikanani.me/RSS/MyBangumi?token=abcdef0123456789%2b3f2a"
    assert mask_my_bangumi_url(url) == "https://mikanani.me/RSS/MyBangumi?token=••••3f2a"
    assert mask_my_bangumi_url("https://x/RSS/MyBangumi?token=abc") == "https://x/RSS/MyBangumi?token=••••"
    assert mask_my_bangumi_url("https://mikanani.me/RSS/Bangumi?bangumiId=1") == (
        "https://mikanani.me/RSS/Bangumi?bangumiId=1"
    )
    assert mask_my_bangumi_url(None) is None
    assert token_tail(url) == "3f2a"
    assert token_tail("https://x/?token=abc") is None
