"""RSS refresh submits torrents one by one while the WebUI keeps writing.

Each accepted torrent is recorded and committed before the next submit, and
each torrent is re-read before it is submitted. So a disable, re-download or
move the user makes between two submits is seen by the rest of the refresh,
and one failed write loses only its own row.
"""

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import event

from module.database.engine import DB_PATH, AsyncSessionLocal, engine
from module.domain.models.bangumi import Bangumi
from module.domain.models.rss import RSSItem
from module.domain.models.torrent import Torrent
from module.scheduler.jobs.rename import rename_job
from module.scheduler.jobs.rss_refresh import rss_refresh_job, run_refresh_once
from module.services.downloader.interface import (
    NOWHERE,
    Deleted,
    HeldTorrent,
    Moved,
    RenameOutcome,
)
from module.services.downloader.qbittorrent import QBittorrentDownloader
from module.services.rss_engine import RSSEngine
from tests.fake_qbittorrent import holds_what_it_takes
from tests.shown_helpers import delete_card, disable_card
from tests.test_e2e.conftest import (
    DRAGON_MAID_RSS_URL,
    add_non_aggregate_rss,
    get_all_bangumi,
)


def seed(client, first_n=None):
    """One subscribed bangumi whose torrents all wait for the downloader."""
    assert add_non_aggregate_rss(client).status_code == 200
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute("update bangumi set eps_collect=1")
        db.execute(
            "update torrent set downloaded=0, pikpak_cloud_path=null, state='pending' where id <= ?",
            (first_n or 1000,),
        )
        return dict(db.execute("select url, hash from torrent where downloaded=0"))


def downloaded_rows():
    with closing(sqlite3.connect(DB_PATH)) as db:
        return db.execute("select count(*) from torrent where downloaded=1").fetchone()[0]


def fake_downloader_tasks(dl):
    """Keep the downloader's tasks in a dict; the second add waits 0.9s."""
    tasks: dict[str, str] = {}
    second_add_in_flight = threading.Event()
    dl.reset_mock()

    async def add(*, url, save_path):
        if dl.add_torrent.await_count == 2:
            second_add_in_flight.set()
            await asyncio.sleep(0.9)
        tasks[url.split("/")[-1].removesuffix(".torrent").lower()] = save_path
        return True

    async def delete(files, put_in=NOWHERE):
        for torrent_hash in files:
            tasks.pop(torrent_hash, None)
        return Deleted()

    async def move(hashes, path, put_in=NOWHERE):
        found = [h for h in hashes if h in tasks]
        tasks.update(dict.fromkeys(found, path))
        return dict.fromkeys(found, Moved(RenameOutcome.OK))

    async def held(hashes, put_in=NOWHERE):
        return {
            h: HeldTorrent(hash=h, folder=tasks[h], complete=False, moving=False, files=(), ours=True)
            for h in hashes if h in tasks
        }

    async def held_hashes(hashes):
        return {h for h in hashes if h in tasks}

    dl.add_torrent.side_effect = add
    dl.torrents_delete.side_effect = delete
    dl.move_torrent.side_effect = move
    dl.held.side_effect = held
    dl.held_hashes.side_effect = held_hashes
    return tasks, second_add_in_flight


def during_second_add(client, second_add_in_flight, ui_action):
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(client.portal.call, rss_refresh_job)
        assert second_add_in_flight.wait(10)
        resp = ui_action()
        job.result(10)
    return resp


@pytest.mark.parametrize("stop", [disable_card, delete_card], ids=["disable", "delete"])
def test_stop_with_files_while_refresh_submits_leaves_no_task(authed_client, stop):
    client, dl, _ = authed_client
    seed(client)
    tasks, in_flight = fake_downloader_tasks(dl)

    resp = during_second_add(client, in_flight, lambda: stop(client, 1, file=True))

    assert resp.status_code == 200
    assert tasks == {}
    assert dl.add_torrent.await_count == 2


@pytest.mark.parametrize("redownload_first", [False, True])
def test_move_while_refresh_submits_leaves_every_task_in_the_new_folder(
    authed_client, redownload_first
):
    client, dl, _ = authed_client
    seed(client)
    tasks, in_flight = fake_downloader_tasks(dl)

    def redownload_then_move():
        if redownload_first:
            assert client.post("/api/v1/bangumi/torrent/download?torrent_id=1").status_code == 200
        card = client.get("/api/v1/bangumi/get/1").json()
        return client.patch("/api/v1/bangumi/update/1", json={
            "year": "2028", "version": card["version"], "series_version": card["series_version"]})

    resp = during_second_add(client, in_flight, redownload_then_move)
    client.portal.call(rename_job)

    assert resp.status_code == 200, resp.text
    with closing(sqlite3.connect(DB_PATH)) as db:
        rows = db.execute("select hash from torrent").fetchall()
    assert len(tasks) == len(rows) == downloaded_rows()
    new_path = client.get("/api/v1/bangumi/get/1").json()["save_path"]
    assert set(tasks.values()) == {new_path}


def test_one_locked_write_loses_only_its_row(authed_client):
    client, dl, _ = authed_client
    seed(client)
    blocker = sqlite3.connect(DB_PATH, timeout=0, check_same_thread=False)
    busy = []

    def short_busy_timeout(dbapi_connection, _record, _proxy):
        dbapi_connection.execute("pragma busy_timeout=100")

    def release_blocker(context):
        if "database is locked" in str(context.original_exception):
            busy.append(True)
            blocker.rollback()

    dl.reset_mock()

    held: set[str] = set()

    def add(*, url, **_kwargs):
        if dl.add_torrent.await_count == 1:
            blocker.execute("BEGIN IMMEDIATE")
        held.add(url.split("/")[-1].removesuffix(".torrent").lower())
        return True

    dl.add_torrent.side_effect = add
    dl.held_hashes.side_effect = lambda hashes: held & set(hashes)
    event.listen(engine.sync_engine, "checkout", short_busy_timeout)
    event.listen(engine.sync_engine, "handle_error", release_blocker)
    try:
        result = client.portal.call(run_refresh_once)
    finally:
        blocker.close()
        event.remove(engine.sync_engine, "checkout", short_busy_timeout)
        event.remove(engine.sync_engine, "handle_error", release_blocker)
    submitted = dl.add_torrent.await_count

    assert result.ok
    assert busy == [True]
    assert downloaded_rows() == submitted - 1

    dl.reset_mock()
    dl.add_torrent.side_effect = None
    client.portal.call(rss_refresh_job)
    # The lost row is read back from the downloader, not sent again.
    assert dl.add_torrent.await_count == 0
    assert downloaded_rows() == submitted


def test_locked_write_does_not_stop_the_next_feed(authed_client):
    client, dl, _ = authed_client
    seed(client)
    assert add_non_aggregate_rss(client, name="Other", url=DRAGON_MAID_RSS_URL).status_code == 200
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute("update torrent set downloaded=0, pikpak_cloud_path=null, state='pending'")
        db.execute("update rssitem set last_status=null")
    blocker = sqlite3.connect(DB_PATH, timeout=0, check_same_thread=False)

    def short_busy_timeout(dbapi_connection, _record, _proxy):
        dbapi_connection.execute("pragma busy_timeout=100")

    def release_blocker(context):
        if "database is locked" in str(context.original_exception):
            blocker.rollback()

    dl.reset_mock()

    def add(**_kwargs):
        if dl.add_torrent.await_count == 1:
            blocker.execute("BEGIN IMMEDIATE")
        return True

    dl.add_torrent.side_effect = add
    event.listen(engine.sync_engine, "checkout", short_busy_timeout)
    event.listen(engine.sync_engine, "handle_error", release_blocker)
    try:
        result = client.portal.call(run_refresh_once)
    finally:
        blocker.close()
        event.remove(engine.sync_engine, "checkout", short_busy_timeout)
        event.remove(engine.sync_engine, "handle_error", release_blocker)

    assert result.ok
    with closing(sqlite3.connect(DB_PATH)) as db:
        statuses = [s for (s,) in db.execute("select last_status from rssitem order by id")]
    assert statuses == ["Success", "Success"]


@pytest.mark.parametrize("action", ["disable", "delete"])
def test_keep_files_stop_while_refresh_submits_removes_no_task(authed_client, action):
    """A stop that keeps files does not wait for the submit in flight and
    removes no task. The accepted submit is still recorded."""
    client, dl, _ = authed_client
    urls = list(seed(client))
    tasks, in_flight = fake_downloader_tasks(dl)

    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(client.portal.call, run_refresh_once, 1)
        assert in_flight.wait(10)
        resp = (disable_card if action == "disable" else delete_card)(client, 1)
        assert job.result(10).ok

    assert resp.status_code == 200
    assert dl.torrents_delete.await_count == 0
    assert len(tasks) == 2
    with closing(sqlite3.connect(DB_PATH)) as db:
        recorded = db.execute(
            "select downloaded from torrent where url=?", (urls[1],)
        ).fetchone()
    assert recorded in {(1,), None}


def test_other_bangumi_collecting_the_same_hash_keeps_its_task(authed_client, monkeypatch):
    """Bangumi 1 is disabled while its refresh submit of a hash is in flight.
    Bangumi 2 collects the same hash from the WebUI before that submit ends.
    The collect ends downloaded and the task stays."""
    client, dl, _ = authed_client
    from module.conf import settings

    monkeypatch.setattr(settings.rss_parser, "filter", ["720", r"\d+-\d"])
    urls = list(seed(client))
    dl.add_torrent.return_value = False
    assert add_non_aggregate_rss(
        client, name="Second", url=DRAGON_MAID_RSS_URL
    ).status_code == 200
    other = next(b for b in get_all_bangumi(client).json() if b["id"] == 2)
    shared_hash = urls[1].split("/")[-1].removesuffix(".torrent")
    shared = SimpleNamespace(name="Shared", url=urls[1], hash=shared_hash, homepage="")
    tasks, in_flight = fake_downloader_tasks(dl)
    dl.torrents_info.side_effect = lambda *a, **k: [SimpleNamespace(hash=h) for h in tasks]

    with ThreadPoolExecutor(max_workers=1) as pool, patch("module.searcher.SearchTorrent") as search:
        searcher = search.return_value.__enter__.return_value
        searcher.search_season.return_value = [shared]
        searcher.get_torrents.return_value = [shared]
        job = pool.submit(client.portal.call, run_refresh_once, 1)
        assert in_flight.wait(10)
        assert disable_card(client, 1).status_code == 200
        assert not job.done()
        collected = client.post("/api/v1/rss/collect", json=other)
        assert job.result(10).ok

    with closing(sqlite3.connect(DB_PATH)) as db:
        claimed = db.execute(
            "select downloaded from torrent where bangumi_id=2 and hash=?",
            (shared_hash,),
        ).fetchone()
    assert collected.status_code == 200
    assert claimed == (1,)
    assert dl.torrents_delete.await_count == 0
    assert shared_hash in tasks


def pending_torrents(client, size):
    """``size`` torrents of bangumi 1 waiting for the downloader."""
    urls = seed(client)

    async def extend():
        async with AsyncSessionLocal() as session:
            for n in range(size - len(urls)):
                torrent_hash = f"{n + 1:040x}"
                session.add(Torrent(
                    bangumi_id=1, rss_id=1, hash=torrent_hash, name=f"Extra {n}",
                    url=f"https://example.invalid/{torrent_hash}.torrent",
                ))
            await session.commit()

    client.portal.call(extend)


def test_refresh_reads_only_the_torrent_it_sends(authed_client):
    client, dl, _ = authed_client
    pending_torrents(client, 50)
    qb = object.__new__(QBittorrentDownloader)
    qb._client = MagicMock()
    qb._client.torrents_info.return_value = []
    qb._client.torrents_add.return_value = "Ok."
    dl.reset_mock()
    dl.held_hashes.side_effect = qb.held_hashes
    dl.add_torrent.side_effect = qb.add_torrent

    assert client.portal.call(run_refresh_once, 1).ok

    assert qb._client.torrents_add.call_count == 50
    # Before and after its add, and never the whole list.
    reads = qb._client.torrents_info.call_args_list
    assert len(reads) == 100
    assert all(len(read.kwargs["torrent_hashes"]) == 1 for read in reads)


def test_reused_torrent_id_is_not_marked_by_an_old_submit(authed_client, monkeypatch):
    client, dl, _ = authed_client
    from module.conf import settings

    # A local config_dev.json with more global rules filters every torrent of the
    # second feed, which then goes to pending review and is not in get/all.
    monkeypatch.setattr(settings.rss_parser, "filter", ["720", r"\d+-\d"])
    seed(client)
    dl.add_torrent.return_value = False
    assert add_non_aggregate_rss(
        client, name="Second", url=DRAGON_MAID_RSS_URL
    ).status_code == 200
    other = next(b for b in get_all_bangumi(client).json() if b["id"] == 2)
    new_hash = "e" * 40
    new_url = f"https://example.invalid/{new_hash}.torrent"
    new = SimpleNamespace(name="Replacement", url=new_url, hash=new_hash, homepage="")
    first_add_in_flight = threading.Event()
    release = threading.Event()

    async def add(*, url, **_kwargs):
        if url == new_url:
            return False
        if not first_add_in_flight.is_set():
            first_add_in_flight.set()
            await asyncio.to_thread(release.wait, 8)
        return True

    dl.add_torrent.side_effect = add
    with ThreadPoolExecutor(max_workers=1) as pool, patch("module.searcher.SearchTorrent") as search:
        searcher = search.return_value.__enter__.return_value
        searcher.search_season.return_value = [new]
        searcher.get_torrents.return_value = [new]
        job = pool.submit(client.portal.call, run_refresh_once, 1)
        assert first_add_in_flight.wait(10)
        try:
            # A delete without the bangumi's lock, as a recreate's commit is:
            # the API delete would wait for this submit instead.
            with closing(sqlite3.connect(DB_PATH)) as db, db:
                db.execute("delete from torrent where bangumi_id=1")
                db.execute("delete from bangumi where id=1")
            client.post("/api/v1/rss/collect", json=other)
            with closing(sqlite3.connect(DB_PATH)) as db:
                reused = db.execute(
                    "select id from torrent where hash=?", (new_hash,)
                ).fetchone()
        finally:
            release.set()
        assert job.result(10).ok

    with closing(sqlite3.connect(DB_PATH)) as db:
        after = db.execute(
            "select id, downloaded, pikpak_cloud_path from torrent where hash=?",
            (new_hash,),
        ).fetchone()
    # Migration 0017: the new row never gets the deleted row's id 1, so the
    # old submit's write (by id) cannot mark it; it stays undownloaded.
    assert reused is not None and reused[0] != 1
    assert after == (reused[0], 0, None)


def test_refresh_with_nothing_to_submit_reads_no_task_list(authed_client, monkeypatch):
    client, dl, _ = authed_client
    seed(client)

    async def add_feeds():
        async with AsyncSessionLocal() as session:
            for n in range(2, 5):
                session.add(RSSItem(
                    name=f"Extra {n}", url=f"https://example.invalid/feed/{n}",
                    last_status="NotYet",
                ))
            await session.commit()

    client.portal.call(add_feeds)
    monkeypatch.setattr(RSSEngine, "parse_rss_feed", AsyncMock(return_value=[]))
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute("update bangumi set filter='.*'")
    dl.reset_mock()

    assert client.portal.call(run_refresh_once).ok

    assert dl.add_torrent.await_count == 0
    assert dl.held_hashes.await_count == 0
