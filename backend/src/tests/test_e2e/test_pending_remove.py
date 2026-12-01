"""DELETE /api/v1/rss/aggregate/pending/{rss_id} removes bangumi still
waiting for review in that feed, and nothing else."""

import sqlite3
from contextlib import closing

import pytest

from module.database.engine import DB_PATH, AsyncSessionLocal
from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from tests.test_e2e.conftest import AGGREGATE_RSS_URL, add_aggregate_rss, get_all_rss

OTHER_AGGREGATE_URL = "http://mikanani.me/RSS/MyBangumi?token=OTHER_FAKE_TOKEN"


def sql(query, params=()):
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        return db.execute(query, params).fetchall()


def feed_id(client, url):
    from module.mikan.session_store import mask_my_bangumi_url

    return next(rss["id"] for rss in get_all_rss(client).json() if rss["url"] == mask_my_bangumi_url(url))


def seed(client, rss_id, title, *, pending, hashes=()):
    """One series with one bangumi of ``rss_id`` and a torrent row per hash."""

    async def run():
        async with AsyncSessionLocal() as session:
            series = Series(
                canonical_title=title, normalized_title=title.lower(),
                season=1, root_path=f"/downloads/{title}",
            )
            session.add(series)
            await session.flush()
            bangumi = Bangumi(
                rss_id=rss_id, series_id=series.id, group_name="A",
                filter="简", pending_review=pending,
            )
            session.add(bangumi)
            await session.flush()
            for torrent_hash in hashes:
                session.add(Torrent(
                    bangumi_id=bangumi.id, rss_id=rss_id,
                    name=f"{title} {torrent_hash}",
                    url=f"https://mikanani.me/Download/1/{torrent_hash}.torrent",
                    hash=torrent_hash,
                ))
            await session.commit()
            return bangumi.id, series.id

    return client.portal.call(run)


def remove(client, rss_id, ids):
    return client.request(
        "DELETE", f"/api/v1/rss/aggregate/pending/{rss_id}", json=ids
    )


@pytest.fixture
def feeds(authed_client):
    client, dl, _ = authed_client
    assert add_aggregate_rss(client).status_code == 200
    assert add_aggregate_rss(client, name="Other", url=OTHER_AGGREGATE_URL).status_code == 200
    return client, dl, feed_id(client, AGGREGATE_RSS_URL), feed_id(client, OTHER_AGGREGATE_URL)


@pytest.mark.e2e
class TestRemovePending:
    def test_removes_the_pending_row_its_torrents_and_its_orphan_series(self, feeds):
        client, _, rss_id, _ = feeds
        bangumi_id, series_id = seed(client, rss_id, "GroupA", pending=True, hashes=("a" * 40, "b" * 40))

        resp = remove(client, rss_id, [bangumi_id])

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"] == {"removed": 1}
        assert sql("select id from bangumi where id = ?", (bangumi_id,)) == []
        assert sql("select id from torrent where bangumi_id = ?", (bangumi_id,)) == []
        assert sql("select id from series where id = ?", (series_id,)) == []
        pending = client.get(f"/api/v1/rss/aggregate/pending/{rss_id}").json()
        assert pending["pending_count"] == 0

    def test_keeps_a_row_of_the_same_feed_that_was_activated_meanwhile(self, feeds):
        client, _, rss_id, _ = feeds
        pending_id, _ = seed(client, rss_id, "GroupA", pending=True)
        active_id, active_series = seed(client, rss_id, "GroupB", pending=False, hashes=("c" * 40,))

        resp = remove(client, rss_id, [pending_id, active_id])

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"] == {"removed": 1}
        assert sql("select pending_review from bangumi where id = ?", (active_id,)) == [(0,)]
        assert sql("select hash from torrent where bangumi_id = ?", (active_id,)) == [("c" * 40,)]
        assert sql("select id from series where id = ?", (active_series,)) == [(active_series,)]

    def test_keeps_a_pending_row_of_another_feed(self, feeds):
        client, _, rss_id, other_id = feeds
        other_bangumi, _ = seed(client, other_id, "GroupC", pending=True, hashes=("d" * 40,))

        resp = remove(client, rss_id, [other_bangumi])

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"] == {"removed": 0}
        assert sql("select pending_review from bangumi where id = ?", (other_bangumi,)) == [(1,)]
        assert sql("select hash from torrent where bangumi_id = ?", (other_bangumi,)) == [("d" * 40,)]

    def test_never_touches_the_downloader(self, feeds):
        client, dl, rss_id, _ = feeds
        bangumi_id, _ = seed(client, rss_id, "GroupA", pending=True, hashes=("e" * 40,))
        dl.reset_mock()

        assert remove(client, rss_id, [bangumi_id]).status_code == 200

        assert dl.mock_calls == []

    def test_unknown_feed_is_404(self, feeds):
        client, _, rss_id, _ = feeds
        bangumi_id, _ = seed(client, rss_id, "GroupA", pending=True)

        resp = remove(client, 9999, [bangumi_id])

        assert resp.status_code == 404
        assert sql("select id from bangumi where id = ?", (bangumi_id,)) == [(bangumi_id,)]
