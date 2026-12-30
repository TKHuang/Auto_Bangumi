"""The Mikan routes through the whole app: AutoBangumi login required, no
secret in any answer, Mikan login problems as 409 (never 401), and the
card unsubscribe branches end to end."""
import json
from unittest.mock import patch

import pytest

from module.mikan.account_client import set_mikan_account
from module.services import mikan_catalog, mikan_poster, subscription
from tests.fake_mikan import IDENTITY, PNG, TOKEN, FakeMikan

pytestmark = pytest.mark.e2e


# Mikan shows the MyBangumi link only while the account subscribes something.
OTHER_SHOW = (3437, None)

@pytest.fixture
def site(tmp_path, monkeypatch):
    fake = FakeMikan()
    set_mikan_account(fake.client(tmp_path / "mikan_session.enc"))
    monkeypatch.setattr(mikan_poster, "CACHE_DIR", tmp_path / "posters")
    mikan_catalog.clear_cache()
    yield fake
    set_mikan_account(None)
    mikan_catalog.clear_cache()


def _no_secret(response) -> None:
    text = response.text
    for secret in ("s3cret", TOKEN, IDENTITY, "session-"):
        assert secret not in text, f"{secret!r} leaked in {response.request.url}"


def _login(client) -> dict:
    resp = client.post("/api/v1/mikan/account/login", json={"username": "owner", "password": "s3cret"})
    assert resp.status_code == 200, resp.text
    _no_secret(resp)
    return resp.json()


@pytest.mark.parametrize("method,path", [
    ("get", "/api/v1/mikan/account/status"),
    ("post", "/api/v1/mikan/account/login"),
    ("post", "/api/v1/mikan/account/bind-rss"),
    ("get", "/api/v1/mikan/catalog"),
    ("get", "/api/v1/mikan/search?q=x"),
    ("get", "/api/v1/mikan/bangumi/4031"),
    ("post", "/api/v1/mikan/subscribe"),
    ("post", "/api/v1/mikan/unsubscribe"),
    ("post", "/api/v1/mikan/open-commands/1/stop"),
    ("get", "/api/v1/mikan/poster?path=/images/Bangumi/a.jpg"),
    ("get", "/api/v1/bangumi/1/subscription"),
    ("post", "/api/v1/bangumi/1/unsubscribe"),
])
def test_every_route_needs_the_autobangumi_login(e2e_client, site, method, path):
    client, _ = e2e_client
    assert getattr(client, method)(path).status_code == 401
    assert site.calls == []


def test_account_flow_never_returns_secrets(authed_client, site):
    client, _, _ = authed_client

    status = client.get("/api/v1/mikan/account/status").json()
    assert status["state"] == "logged_out" and status["bound_rss"] is None

    wrong = client.post("/api/v1/mikan/account/login", json={"username": "owner", "password": "nope-pass"})
    assert wrong.status_code == 409 and wrong.json()["error_code"] == "mikan_auth_failed"
    assert "nope-pass" not in wrong.text
    bad = client.post("/api/v1/mikan/account/login", content=b'{"username": 1, "password": "leak-me"}',
                      headers={"content-type": "application/json"})
    assert bad.status_code == 422 and "leak-me" not in bad.text

    site.subscriptions[OTHER_SHOW] = 0
    account = _login(client)
    assert account["state"] == "logged_in" and account["username"] == "owner"
    assert account["token_tail"] == "3f2a"
    assert account["my_bangumi_rss_url_display"] == "https://mikanani.me/RSS/MyBangumi?token=••••3f2a"

    bound = client.post("/api/v1/mikan/account/bind-rss")
    _no_secret(bound)
    assert bound.status_code == 200 and bound.json()["created"] is True
    rss_id = bound.json()["rss_id"]
    assert bound.json()["account"]["bound_rss"] == {"rss_id": rss_id, "name": "Mikan 我的番组", "enabled": True}
    feeds = {f["id"]: f for f in client.get("/api/v1/rss").json()}
    assert feeds[rss_id]["aggregate"] is True

    client.patch(f"/api/v1/rss/disable/{rss_id}")
    again = client.post("/api/v1/mikan/account/bind-rss").json()
    assert again["rss_id"] == rss_id and again["created"] is False
    assert client.get("/api/v1/mikan/account/status").json()["bound_rss"]["enabled"] is True

    site.expire_sessions()
    tested = client.post("/api/v1/mikan/account/test")
    assert tested.status_code == 200 and tested.json()["state"] == "logged_in"
    _no_secret(tested)

    out = client.post("/api/v1/mikan/account/logout").json()
    assert out["state"] == "logged_out"


def test_an_open_change_of_an_earlier_login_can_be_taken_off_the_list(authed_client, site):
    client, _, _ = authed_client
    site.subscriptions[OTHER_SHOW] = 0
    _login(client)
    site.on_post = lambda: site._maybe_fail("timeout")
    lost = client.post("/api/v1/mikan/subscribe", json={"mikan_bangumi_id": 4031, "subgroup_id": 583})
    assert lost.status_code == 502
    (still_open,) = client.get("/api/v1/mikan/account/status").json()["open_commands"]
    stop = f"/api/v1/mikan/open-commands/{still_open['id']}/stop"

    refused = client.post(stop)
    assert refused.status_code == 409 and refused.json()["error_code"] == "still_followed"
    client.post("/api/v1/mikan/account/logout")
    stopped = client.post(stop)

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["state"] == "logged_out" and stopped.json()["open_commands"] == []


def test_mikan_login_problems_are_409_not_401(authed_client, site):
    client, _, _ = authed_client
    resp = client.post("/api/v1/mikan/subscribe", json={"mikan_bangumi_id": 4031, "subgroup_id": 583})
    assert resp.status_code == 409 and resp.json()["error_code"] == "mikan_login_required"

    _login(client)
    site.fail = 503
    resp = client.post("/api/v1/mikan/subscribe", json={"mikan_bangumi_id": 4031, "subgroup_id": 583})
    assert resp.status_code == 502 and resp.json()["error_code"] == "mikan_unreachable"
    site.fail = None
    assert client.get("/api/v1/mikan/account/status").json()["state"] == "logged_in"


def test_catalog_search_detail(authed_client, site):
    client, _, _ = authed_client
    catalog = client.get("/api/v1/mikan/catalog").json()
    assert catalog["year"] == 2026 and len(catalog["groups"]) == 9
    spring = client.get("/api/v1/mikan/catalog", params={"year": 2026, "season": "春"}).json()
    assert spring["season"] == "春"
    assert client.get("/api/v1/mikan/catalog", params={"year": 2026}).status_code == 422
    assert client.get("/api/v1/mikan/search", params={"q": "僵尸"}).json()["results"]
    detail = client.get("/api/v1/mikan/bangumi/4031").json()
    assert [s["subgroup_id"] for s in detail["subgroups"]] == [615, 583]
    episodes = client.get("/api/v1/mikan/bangumi/4031/episodes", params={"subgroup_id": 583}).json()
    assert len(episodes["episodes"]) == 3


def test_each_subgroup_gets_its_own_episode_table(authed_client, site):
    """The fake answers ExpandEpisodeTable per subtitleGroupId, as Mikan does,
    so switching the subgroup changes the middle column."""
    client, _, _ = authed_client

    def titles(subgroup_id):
        answer = client.get("/api/v1/mikan/bangumi/4031/episodes", params={"subgroup_id": subgroup_id})
        return [e["title"] for e in answer.json()["episodes"]]

    ani, kirara = titles(583), titles(615)
    assert ani and all(t.startswith("[ANi]") for t in ani)
    assert kirara and all(t.startswith("[黒ネズミたち]") for t in kirara)
    assert titles(999) == []


def test_subscribe_and_unsubscribe_on_the_mikan_page(authed_client, site):
    client, _, _ = authed_client
    site.subscriptions[OTHER_SHOW] = 0
    _login(client)
    client.post("/api/v1/mikan/account/bind-rss")
    with patch.object(subscription, "schedule_feed_refresh") as schedule:
        resp = client.post(
            "/api/v1/mikan/subscribe",
            json={"mikan_bangumi_id": 4031, "subgroup_id": 583, "language": 2},
        )
    assert resp.status_code == 200 and resp.json()["refresh_scheduled"] is True
    schedule.assert_called_once()
    assert site.subscriptions == {OTHER_SHOW: 0, (4031, 583): 2}
    assert client.post("/api/v1/mikan/subscribe", json={"mikan_bangumi_id": 4031, "language": 3}).status_code == 422

    detail = client.get("/api/v1/mikan/bangumi/4031").json()
    shown = next(s["ab_shown"] for s in detail["subgroups"] if s["subgroup_id"] == 583)
    resp = client.post(
        "/api/v1/mikan/unsubscribe", json={"mikan_bangumi_id": 4031, "subgroup_id": 583, "shown": shown}
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "remote": "unsubscribed", "kept_bangumi_ids": [], "deleted_bangumi_ids": [],
        "skipped_bangumi_ids": [],
    }
    assert site.subscriptions == {OTHER_SHOW: 0}


def test_card_unsubscribe_of_an_aggregate_bangumi(authed_client, site):
    client, mock_dl, _ = authed_client
    site.subscriptions[OTHER_SHOW] = 0
    _login(client)
    rss_id = client.post("/api/v1/mikan/account/bind-rss").json()["rss_id"]
    assert client.post(f"/api/v1/rss/refresh/{rss_id}").status_code == 200
    bangumi = [b for b in client.get("/api/v1/bangumi/get/all").json() if b["rss_id"] == rss_id]
    assert bangumi, "the aggregate fixture feed builds bangumi"
    target = bangumi[0]["id"]

    source = client.get(f"/api/v1/bangumi/{target}/subscription")
    _no_secret(source)
    body = source.json()
    assert body["kind"] == "mikan_aggregate" and body["mikan_account_state"] == "logged_in"
    assert body["mikan_account_matches"] is True
    assert body["rss_url_display"].endswith("token=••••3f2a")
    assert body["mikan_bangumi_id"] and body["mikan_subgroup_id"]

    site.fail = "timeout"
    failed = client.post(
        f"/api/v1/bangumi/{target}/unsubscribe", json={"keep_bangumi": False, "shown": body["shown"]}
    )
    assert failed.status_code == 502 and failed.json()["error_code"] == "mikan_unreachable"
    assert client.get(f"/api/v1/bangumi/get/{target}").json()["rss_id"] == rss_id
    mock_dl.torrents_delete.assert_not_called()
    site.fail = None

    shown = client.get(f"/api/v1/bangumi/{target}/subscription").json()["shown"]
    kept = client.post(f"/api/v1/bangumi/{target}/unsubscribe", json={"shown": shown})
    assert kept.status_code == 200, kept.text
    assert kept.json()["kept_bangumi_ids"] == [target]
    row = client.get(f"/api/v1/bangumi/get/{target}").json()
    assert row["rss_id"] is None and row["deleted"] is True, "kept, and downloads nothing new"
    assert ("POST", "/Home/UnsubscribeBangumi") in site.calls

    assert client.post(f"/api/v1/bangumi/{target}/unsubscribe", json={}).json()["error_code"] == "no_source"


def test_card_unsubscribe_of_a_single_feed_never_calls_mikan(authed_client, site):
    from tests.test_e2e.conftest import add_non_aggregate_rss, get_all_rss

    client, mock_dl, _ = authed_client
    assert add_non_aggregate_rss(client).status_code == 200
    rss_id = get_all_rss(client).json()[0]["id"]
    target = client.get("/api/v1/bangumi/get/all").json()[0]["id"]

    source = client.get(f"/api/v1/bangumi/{target}/subscription").json()
    assert source["kind"] == "single_rss"
    resp = client.post(
        f"/api/v1/bangumi/{target}/unsubscribe", json={"keep_bangumi": True, "shown": source["shown"]}
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["rss_deleted"] is True and resp.json()["remote"] == "skipped"
    assert site.calls == []
    assert all(f["id"] != rss_id for f in get_all_rss(client).json())
    kept = client.get(f"/api/v1/bangumi/get/{target}")
    assert kept.status_code == 200 and kept.json()["rss_id"] is None
    mock_dl.torrents_delete.assert_not_called()


def test_poster_route(authed_client, site, tmp_path):
    client, _, _ = authed_client
    resp = client.get("/api/v1/mikan/poster", params={"path": "/images/Bangumi/202607/936c616f.jpg"})
    assert resp.status_code == 200 and resp.content == PNG
    assert resp.headers["cache-control"] == "public, max-age=86400"
    assert resp.headers["content-type"] == "image/jpeg"
    assert (tmp_path / "posters" / "202607" / "936c616f.jpg").exists()

    for bad in ("https://evil.example/x.jpg", "/images/Bangumi/../../etc/passwd", "/images/Bangumi/a.jpg?x"):
        resp = client.get("/api/v1/mikan/poster", params={"path": bad})
        assert resp.status_code == 400 and json.loads(resp.text)["error_code"] == "invalid_poster_path"


def test_the_rss_list_never_shows_the_whole_my_bangumi_token(authed_client, site):
    client, _, _ = authed_client
    site.subscriptions[OTHER_SHOW] = 0
    _login(client)
    rss_id = client.post("/api/v1/mikan/account/bind-rss").json()["rss_id"]

    listed = client.get("/api/v1/rss")
    assert TOKEN not in listed.text
    feed = next(f for f in listed.json() if f["id"] == rss_id)
    assert feed["url"].endswith("token=••••3f2a")

    renamed = client.patch(f"/api/v1/rss/update/{rss_id}", json={**feed, "name": "renamed"})
    assert renamed.status_code == 200
    again = next(f for f in client.get("/api/v1/rss").json() if f["id"] == rss_id)
    assert again["name"] == "renamed"
    status = client.get("/api/v1/mikan/account/status").json()
    assert status["bound_rss"]["rss_id"] == rss_id, "the stored URL still has the whole token"
    masked_elsewhere = client.patch(
        f"/api/v1/rss/update/{rss_id}", json={"url": "https://mikanani.me/RSS/MyBangumi?token=••••0000"}
    )
    assert masked_elsewhere.status_code == 422


# ---------------------------------------------------------------- N8 (round 2)


def _bound_feed(client, site):
    site.subscriptions[OTHER_SHOW] = 0
    _login(client)
    rss_id = client.post("/api/v1/mikan/account/bind-rss").json()["rss_id"]
    return next(f for f in client.get("/api/v1/rss").json() if f["id"] == rss_id)


def test_a_failed_recreate_never_answers_the_token(authed_client, site):
    client, _, _ = authed_client
    feed = _bound_feed(client, site)

    async def failed(self, url, **kwargs):
        raise RuntimeError(f"Fixture could not read {url}")

    with patch("module.api.v1.rss.AsyncRSSAnalyserAdapter.get_rss_torrents", failed):
        answer = client.post(f"/api/v1/rss/recreate/{feed['id']}")

    assert answer.status_code == 500
    assert TOKEN not in answer.text


def test_recreate_candidates_never_carry_the_token(authed_client, site):
    from module.models import BangumiCandidate

    client, _, _ = authed_client
    feed = _bound_feed(client, site)

    async def torrents(self, url, **kwargs):
        return ["t"]

    async def to_data(self, torrents, rss, **kwargs):
        return [BangumiCandidate(official_title="Show", rss_link=rss.url, rss_id=rss.id)]

    with patch("module.api.v1.rss.AsyncRSSAnalyserAdapter.get_rss_torrents", torrents), \
            patch("module.api.v1.rss.AsyncRSSAnalyserAdapter.torrents_to_data", to_data):
        answer = client.post(f"/api/v1/rss/recreate/{feed['id']}")

    assert answer.status_code == 200
    assert TOKEN not in answer.text
    assert answer.json()[0]["rss_link"] == feed["url"]


def test_a_masked_feed_url_sent_back_is_read_from_the_feed(authed_client, site):
    from module.models import BangumiCandidate

    client, _, _ = authed_client
    feed = _bound_feed(client, site)
    seen = []

    async def analyse(rss, *_a, **_k):
        seen.append(rss.url)
        return []

    async def subscribe_season(session, downloader, data, **_k):
        seen.append(data.rss_link)
        from module.domain.value_objects import ResponseModel
        return ResponseModel(status=True, status_code=200, msg_en="ok", msg_zh="ok")

    with patch("module.api.v1.rss.analyser.analyse_torrents", analyse), \
            patch("module.api.v1.rss.SeasonCollectorService.subscribe_season", subscribe_season):
        preview = client.post("/api/v1/rss/analysis/torrents", json=feed)
        subscribed = client.post("/api/v1/rss/subscribe", json={
            "data": BangumiCandidate(official_title="Show", rss_link=feed["url"]).model_dump(),
            "rss": feed,
        })

    assert preview.status_code == 200 and subscribed.status_code == 200
    assert seen and all(url.endswith(TOKEN) for url in seen)


def test_a_masked_url_of_no_feed_is_refused(authed_client, site):
    client, _, _ = authed_client
    feed = _bound_feed(client, site)
    stray = {**feed, "id": None, "url": "https://mikanani.me/RSS/MyBangumi?token=••••0000"}

    answer = client.post("/api/v1/rss/analysis/torrents", json=stray)

    assert answer.status_code == 422


async def _falls_back_to_the_feed_url(rss, *_a, **_k):
    """The analyser found no season RSS: the candidate's ``rss_link`` is the
    feed's own URL (``RSSAnalyser.torrent_to_data`` fallback)."""
    from module.models import BangumiCandidate

    return BangumiCandidate(official_title="Show", rss_link=rss.url, rss_id=rss.id)


def test_f7_an_analysis_answer_never_carries_the_token(authed_client, site):
    client, _, _ = authed_client
    feed = _bound_feed(client, site)

    with patch("module.api.v1.rss.analyser.link_to_data", _falls_back_to_the_feed_url):
        answer = client.post("/api/v1/rss/analysis", json=feed)

    assert answer.status_code == 200
    assert TOKEN not in answer.text
    assert answer.json()["rss_link"] == feed["url"]


def test_f7_an_analysed_new_feed_comes_back_whole_from_the_url_sent_with_it(authed_client, site):
    from module.domain.value_objects import ResponseModel

    client, _, _ = authed_client
    new_feed = {"name": "new", "url": f"https://mikanani.me/RSS/MyBangumi?token={TOKEN}", "aggregate": False}
    seen = []

    async def subscribe_season(session, downloader, data, **_k):
        seen.append(data.rss_link)
        return ResponseModel(status=True, status_code=200, msg_en="ok", msg_zh="ok")

    with patch("module.api.v1.rss.analyser.link_to_data", _falls_back_to_the_feed_url), \
            patch("module.api.v1.rss.SeasonCollectorService.subscribe_season", subscribe_season):
        candidate = client.post("/api/v1/rss/analysis", json=new_feed).json()
        subscribed = client.post("/api/v1/rss/subscribe", json={"data": candidate, "rss": new_feed})

    assert TOKEN not in candidate["rss_link"]
    assert subscribed.status_code == 200
    assert seen == [new_feed["url"]]
