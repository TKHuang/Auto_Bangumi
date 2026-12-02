"""Rolling back a failed save removes only the tasks this call added.

The downloader may already hold some of the submitted hashes (added by the
user, or by an earlier run). Those tasks and their files must survive the
rollback; tasks another bangumi owns must survive too.
"""

import sqlite3
from pathlib import Path

import pytest

from module.database.engine import DB_PATH
from tests.shown_helpers import http_feeds
from tests.test_e2e.conftest import (
    DRAGON_MAID_RSS_URL,
    WILD_BOSS_RSS_URL,
    add_non_aggregate_rss,
)


def db(query, params=()):
    with sqlite3.connect(DB_PATH) as con:
        return con.execute(query, params).fetchall()


def copy_row(table, row_id, **overrides):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute(f"select * from {table} where id=?", (row_id,)).fetchone())
        row.update(overrides)
        row.pop("id")
        conn.execute(
            f"insert into {table} ({','.join(row)}) values ({','.join('?' for _ in row)})",
            list(row.values()),
        )


@pytest.mark.parametrize("stage", ["torrent", "bangumi", "rss"])
def test_rollback_keeps_preexisting_and_shared_tasks(authed_client, stage):
    client, dl, _ = authed_client
    assert add_non_aggregate_rss(client).status_code == 200
    old = client.get("/api/v1/bangumi/get/1").json()
    assert add_non_aggregate_rss(client, name="Other", url=DRAGON_MAID_RSS_URL).status_code == 200
    rows = db("select id, hash from torrent where bangumi_id=1 order by id")
    shared_id, shared = rows[0]
    preexisting = rows[1][1]
    copy_row("torrent", shared_id, bangumi_id=2, rss_id=2)
    db("delete from torrent where bangumi_id=1")
    db("update bangumi set eps_collect=0 where id=1")

    in_downloader = {shared, preexisting}

    def add(*_args, urls, **_kw):
        in_downloader.update(Path(url).stem.lower() for url in urls)
        return True

    def delete(hashes, *_args, delete_files, **_kw):
        in_downloader.difference_update(hashes)
        return True

    dl.reset_mock()
    dl.held_hashes.side_effect = lambda hashes: {h for h in hashes if h in in_downloader}
    dl.add_torrents.side_effect = add
    dl.torrents_delete.side_effect = delete

    if stage == "torrent":
        db("CREATE TRIGGER broken BEFORE INSERT ON torrent BEGIN SELECT RAISE(ABORT,'fail'); END")
        resp = client.post("/api/v1/bangumi/1/backfill-source")
    elif stage == "bangumi":
        db("CREATE TRIGGER broken BEFORE UPDATE OF eps_collect ON bangumi BEGIN SELECT RAISE(ABORT,'fail'); END")
        resp = client.post("/api/v1/bangumi/1/backfill-source")
    else:
        db(
            "CREATE TRIGGER broken BEFORE UPDATE OF last_status ON rssitem "
            "WHEN NEW.last_status='Success' BEGIN SELECT RAISE(ABORT,'fail'); END"
        )
        resp = client.post(
            "/api/v1/rss/subscribe",
            json={
                "rss": {"id": 1, "url": WILD_BOSS_RSS_URL, "name": "Test"}, "data": old,
                "shown": http_feeds(client, 1, change="recreate"),
            },
        )

    assert resp.status_code == 500
    assert dl.add_torrents.await_count == 1
    assert in_downloader == {shared, preexisting}
