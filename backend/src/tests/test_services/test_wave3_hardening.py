"""The Wave 3B review's remaining P2s: no full MyBangumi token in logs or
error fields, a private JWT key file, no non-web link from a Mikan page, no
lock left behind by a failed poster or page load, no 500 on a poster path
with a trailing newline, the pending-resolution resolve reviving the show's
tombstone, and a merge undo that would show a second card of one show."""
import logging
import os
import stat
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from module.domain.models.bangumi import Bangumi
from module.domain.models.pending_enrichment import PendingTorrentEnrichment
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.mikan.account_client import MikanAccountError
from module.services.mikan_errors import ServiceError
from tests.pending_helpers import resolve_as_seen

pytestmark = pytest.mark.asyncio

SECRET = "0123456789abcdefSECRET"


# ---------------------------------------------------------------- logs


def _log_through_masking(record_fn) -> str:
    import io

    from module.conf.log import SecretMaskFilter, secret_formatter

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretMaskFilter())
    handler.setFormatter(secret_formatter("%(levelname)s %(message)s"))
    log = logging.getLogger(f"test.mask.{id(stream)}")
    log.propagate = False
    log.addHandler(handler)
    try:
        record_fn(log)
    finally:
        log.removeHandler(handler)
    return stream.getvalue()


async def test_a_traceback_is_masked_too():
    def record(log):
        try:
            raise RuntimeError(f"GET https://mikanani.me/RSS/MyBangumi?token={SECRET} failed")
        except RuntimeError:
            log.exception("refresh failed")

    out = _log_through_masking(record)
    assert "refresh failed" in out and "RuntimeError" in out
    assert SECRET not in out


@pytest.mark.parametrize("text", [
    f"{{'password': 'pa ss {SECRET}'}}",
    f'{{"Password": "pa ss {SECRET}"}}',
    f"password={SECRET}&x=1",
])
async def test_password_values_with_spaces_or_python_quotes_are_masked(text):
    from module.conf.log import mask_secrets

    assert SECRET not in mask_secrets(text)


async def test_a_feed_error_saved_for_the_webui_is_masked():
    from module.scheduler.jobs.rss_refresh import feed_error_text

    text = feed_error_text(RuntimeError(f"Client error for url https://mikanani.me/RSS/MyBangumi?token={SECRET}"))
    assert SECRET not in text and text.startswith("Client error for url https://mikanani.me/RSS/MyBangumi?token=")


# ------------------------------------------------------------- JWT key


@pytest.fixture
def jwt_dir(tmp_path, monkeypatch):
    from module.security import jwt as jwt_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    jwt_module._get_secret_key.cache_clear()
    yield tmp_path
    jwt_module._get_secret_key.cache_clear()


async def test_a_new_jwt_key_file_is_private(jwt_dir):
    from module.security.jwt import _get_secret_key

    old = os.umask(0o022)
    try:
        _get_secret_key()
    finally:
        os.umask(old)
    mode = stat.S_IMODE(os.stat(jwt_dir / "data" / ".jwt_secret_key").st_mode)
    assert mode == 0o600


async def test_an_existing_readable_jwt_key_file_is_made_private(jwt_dir):
    from module.security.jwt import _get_secret_key

    (jwt_dir / "data").mkdir()
    key = jwt_dir / "data" / ".jwt_secret_key"
    key.write_text("kept-secret")
    os.chmod(key, 0o644)

    assert _get_secret_key() == "kept-secret"
    assert stat.S_IMODE(os.stat(key).st_mode) == 0o600


# ---------------------------------------------------------- page links


async def test_a_bangumi_page_link_that_is_not_a_web_link_is_dropped():
    from module.mikan.catalog_parser import parse_bangumi_page
    from tests.fake_mikan import FIXTURES

    page = (FIXTURES / "bangumi_page_4031.html").read_text()
    good = parse_bangumi_page(page)
    assert good.official_url.startswith("https://") and good.bgm_url == "https://bgm.tv/subject/627648"

    bad = parse_bangumi_page(
        page.replace("https://www.vap.co.jp/sorahaakaikawanohotori/", "javascript:alert(1)", 1)
        .replace('href="https://bgm.tv/subject/627648"', 'href="https://evil.example/subject/1"', 1)
    )
    assert bad.official_url is None
    assert bad.bgm_url is None


# ------------------------------------------------------ poster and cache


async def test_a_poster_path_with_a_trailing_newline_is_refused():
    from module.services.mikan_poster import poster_file

    with pytest.raises(ServiceError) as err:
        await poster_file(AsyncMock(), "/images/Bangumi/202607/a.jpg\n")
    assert (err.value.status_code, err.value.error_code) == (400, "invalid_poster_path")


async def test_a_failed_poster_fetch_leaves_no_lock(tmp_path):
    from module.services import mikan_poster

    account = AsyncMock()
    account.fetch_bytes.side_effect = MikanAccountError("mikan_unreachable", "down")
    with pytest.raises(ServiceError):
        await mikan_poster.poster_file(account, "/images/Bangumi/202607/a.jpg", tmp_path)
    assert len(mikan_poster._locks) == 0


async def test_a_failed_page_load_leaves_no_lock():
    from module.services.mikan_catalog import _TTLCache

    cache = _TTLCache()

    async def fail():
        raise ServiceError(502, "mikan_unreachable", "", "")

    for n in range(3):
        with pytest.raises(ServiceError):
            await cache.get_or_load(("detail", n), 60, fail)
    assert cache._locks == {}


async def test_the_page_cache_holds_a_bounded_number_of_pages():
    from module.services.mikan_catalog import MAX_CACHED_PAGES, _TTLCache

    cache = _TTLCache()
    for n in range(MAX_CACHED_PAGES + 20):
        await cache.get_or_load(("search", n), 600, AsyncMock(return_value=n))
    assert len(cache._items) <= MAX_CACHED_PAGES


async def test_full_episode_tables_are_read_for_a_bounded_number_of_subgroups(monkeypatch):
    from module.services import mikan_catalog

    fetched = []

    async def fetch(account, path, params=None):
        if path == "/Home/ExpandEpisodeTable":
            fetched.append(params["subtitleGroupId"])
            return ""
        if path == "/Home/ExpandBangumi":
            return ""
        groups = "".join(
            f'<div class="subgroup-text" id="{n}"><a>g{n}</a></div>'
            f'<div class="episode-table"><table><tr><td><a href="/Home/Episode/{n:040d}">ep {n}</a></td></tr>'
            f'</table></div>'
            f'<a class="episode-expand js-expand-episode" data-subtitlegroupid="{n}">more</a>'
            for n in range(1, 60)
        )
        return f'<p class="bangumi-title">T<a class="mikan-rss" href="/RSS/Bangumi?bangumiId=1"></a></p>{groups}'

    monkeypatch.setattr(mikan_catalog, "_fetch", fetch)
    await mikan_catalog._detail_pages(AsyncMock(), 1, True)
    assert 0 < len(fetched) <= mikan_catalog.MAX_FULL_TABLES


# --------------------------------------------------- pending resolution


async def _pending(db_session, info_hash="h" * 40, rss_id=1):
    from module.domain.models.rss import RSSItem

    db_session.add(RSSItem(id=rss_id, name="my", url="https://mikanani.me/RSS/MyBangumi?token=t", aggregate=True))
    await db_session.flush()
    db_session.add(PendingTorrentEnrichment(
        info_hash=info_hash, raw_name="[ANi] x - 01", homepage="https://mikanani.me/Home/Episode/x",
        url="magnet:?xt=urn:btih:x", rss_id=rss_id, first_seen_at=datetime.now(timezone.utc),
    ))
    await db_session.commit()


async def test_resolving_a_pending_torrent_brings_back_the_shows_tombstone(db_session):
    from module.services.pending_enrichment import resolve_with_mikan_url

    db_session.add(Series(id=1, mikan_bangumi_id=3901, canonical_title="Show", normalized_title="show",
                          season=1, root_path="/b/Show"))
    await db_session.flush()
    db_session.add(Bangumi(id=5, series_id=1, mikan_subgroup_id=1243, rss_link="", group_name="ANi",
                           filter="720,custom", deleted=True, active=False))
    await _pending(db_session)

    result = await resolve_as_seen(
        db_session, "h" * 40, "https://mikanani.me/Home/Bangumi/3901#1243", "Show", 1
    )

    assert result.bangumi_id == 5
    db_session.expire_all()
    rows = (await db_session.execute(select(Bangumi.id, Bangumi.deleted, Bangumi.active, Bangumi.filter))).all()
    assert rows == [(5, False, True, "720,custom")]
    series = (await db_session.execute(select(Series.id, Series.mikan_bangumi_id))).all()
    assert series == [(1, 3901)], "the Mikan id finds the show; no title fallback series"


async def test_resolving_a_pending_torrent_of_a_show_with_an_enabled_card_uses_it(db_session):
    from module.services.pending_enrichment import resolve_with_mikan_url

    db_session.add(Series(id=1, mikan_bangumi_id=3901, canonical_title="Show", normalized_title="show",
                          season=1, root_path="/b/Show"))
    await db_session.flush()
    db_session.add(Bangumi(id=5, series_id=1, mikan_subgroup_id=1243, rss_link="", group_name="ANi", filter=""))
    await _pending(db_session)

    result = await resolve_as_seen(
        db_session, "h" * 40, "https://mikanani.me/Home/Bangumi/3901#1243", "Other title", 1
    )

    assert (result.bangumi_id, result.short_circuited) == (5, True)
    db_session.expire_all()
    assert (await db_session.execute(select(Bangumi.id))).scalars().all() == [5]
    assert (await db_session.get(Bangumi, 5)).mikan_bangumi_url == "https://mikanani.me/Home/Bangumi/3901#1243"


# ----------------------------------------------------------- merge undo


async def test_undo_refuses_when_another_card_now_holds_the_losers_show(db_session):
    """A disabled loser was merged away, the show was added again (a new
    enabled card), then the merge is undone: two cards of one show. The
    undo refuses with the card that holds it."""
    from module.repositories.bangumi import BangumiRepository
    from module.services.bangumi_merge import BangumiMergeService

    db_session.add(Series(id=1, mikan_bangumi_id=42, canonical_title="X", normalized_title="x",
                          season=1, root_path="/p/X"))
    await db_session.flush()
    winner = Bangumi(id=1, series_id=1, mikan_subgroup_id=370, rss_link="", group_name="A")
    loser = Bangumi(id=2, series_id=1, mikan_subgroup_id=371, rss_link="", group_name="B", deleted=True)
    db_session.add_all([winner, loser])
    db_session.add(Torrent(bangumi_id=2, name="ep1", url="u", hash="h1"))
    await db_session.flush()
    svc = BangumiMergeService(db_session)
    history = await svc.merge(winner_id=1, loser_id=2, merge_reason="t", merged_by="t")
    history_id = history.id
    db_session.add(Bangumi(id=3, series_id=1, mikan_subgroup_id=371, rss_link="", group_name="B again"))
    await db_session.commit()

    with pytest.raises(ValueError) as err:
        await svc.undo(history_id=history_id, undone_by="test")

    assert "3" in str(err.value) and "undo unavailable" in str(err.value)
    await db_session.rollback()
    listed = sorted(b.id for b in await BangumiRepository(db_session).get_listed())
    assert listed == [1, 3]
    assert (await svc._history_repo.get_by_id(history_id)).undone_at is None
