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
from module.scheduler.jobs.rss_refresh import rss_refresh_job, run_refresh_once
from module.services.downloader.pikpak.adapter import PikPakDownloader
from module.services.downloader.pikpak.tasks import OfflineTasks, extract_hash
from module.services.downloader.qbittorrent import QBittorrentDownloader
from module.services.rss_engine import RSSEngine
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
            "update torrent set downloaded=0, pikpak_cloud_path=null where id <= ?",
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

    async def add(*, urls, save_path, **_kwargs):
        if dl.add_torrents.await_count == 2:
            second_add_in_flight.set()
            await asyncio.sleep(0.9)
        for url in urls:
            tasks[url.split("/")[-1].removesuffix(".torrent").lower()] = save_path
        return True

    async def delete(hashes, tracked, delete_files):
        for torrent_hash in hashes:
            tasks.pop(torrent_hash, None)
        return True

    async def move(hashes, tracked, path):
        moved = [h for h in hashes if h in tasks]
        for torrent_hash in moved:
            tasks[torrent_hash] = path
        return moved

    dl.add_torrents.side_effect = add
    dl.torrents_delete.side_effect = delete
    dl.move_torrent.side_effect = move
    return tasks, second_add_in_flight


def during_second_add(client, second_add_in_flight, ui_action):
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(client.portal.call, rss_refresh_job)
        assert second_add_in_flight.wait(10)
        resp = ui_action()
        job.result(10)
    return resp


def test_disable_with_files_while_refresh_submits_leaves_no_task(authed_client):
    client, dl, _ = authed_client
    seed(client)
    tasks, in_flight = fake_downloader_tasks(dl)

    resp = during_second_add(
        client, in_flight, lambda: disable_card(client, 1, file=True)
    )

    assert resp.status_code == 200
    assert tasks == {}
    assert dl.add_torrents.await_count == 2


@pytest.mark.parametrize("redownload_first", [False, True])
def test_move_while_refresh_submits_keeps_db_paths_equal_to_downloader(
    authed_client, redownload_first
):
    client, dl, _ = authed_client
    seed(client)
    tasks, in_flight = fake_downloader_tasks(dl)

    def redownload_then_move():
        if redownload_first:
            assert client.post("/api/v1/bangumi/torrent/download?torrent_id=1").status_code == 200
        version = client.get("/api/v1/bangumi/get/1").json()["version"]
        return client.patch("/api/v1/bangumi/update/1", json={"year": "2028", "version": version})

    resp = during_second_add(client, in_flight, redownload_then_move)

    assert resp.status_code == 200
    with closing(sqlite3.connect(DB_PATH)) as db:
        rows = db.execute("select hash, pikpak_cloud_path from torrent").fetchall()
    assert len(tasks) == len(rows) == downloaded_rows()
    assert {h: path for h, path in rows if h in tasks} == tasks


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

    def add(**_kwargs):
        if dl.add_torrents.await_count == 1:
            blocker.execute("BEGIN IMMEDIATE")
        return True

    dl.add_torrents.side_effect = add
    event.listen(engine.sync_engine, "checkout", short_busy_timeout)
    event.listen(engine.sync_engine, "handle_error", release_blocker)
    try:
        result = client.portal.call(run_refresh_once)
    finally:
        blocker.close()
        event.remove(engine.sync_engine, "checkout", short_busy_timeout)
        event.remove(engine.sync_engine, "handle_error", release_blocker)
    submitted = dl.add_torrents.await_count

    assert result.ok
    assert busy == [True]
    assert downloaded_rows() == submitted - 1

    dl.reset_mock()
    dl.add_torrents.side_effect = None
    client.portal.call(rss_refresh_job)
    assert dl.add_torrents.await_count == 1
    assert downloaded_rows() == submitted


def add_second_owner_of_first_hash(client):
    urls = seed(client, first_n=1)
    url, torrent_hash = next(iter(urls.items()))

    async def make():
        async with AsyncSessionLocal() as session:
            other = Bangumi(
                series_id=1, group_name="Other", rss_link="",
                mikan_subgroup_id=99999, path_override="/second", eps_collect=True,
            )
            session.add(other)
            await session.flush()
            session.add(Torrent(
                bangumi_id=other.id, name="same", url=url, hash=torrent_hash,
                downloaded=False,
            ))
            await session.commit()

    client.portal.call(make)
    return url, torrent_hash


def test_second_owner_of_a_hash_is_submitted_with_the_first_save_path(authed_client):
    client, dl, _ = authed_client
    _url, torrent_hash = add_second_owner_of_first_hash(client)
    tracked = []

    def add(**kwargs):
        tracked.append([t.save_path for t in kwargs["tracked"]])
        return True

    dl.add_torrents.side_effect = add
    client.portal.call(rss_refresh_job)

    with closing(sqlite3.connect(DB_PATH)) as db:
        first_path = db.execute(
            "select pikpak_cloud_path from torrent where hash=? and bangumi_id=1",
            (torrent_hash,),
        ).fetchone()[0]
    assert tracked == [[], [first_path]]


def test_pikpak_clears_stale_task_for_second_owner_of_a_hash(authed_client):
    client, dl, _ = authed_client
    url, _hash = add_second_owner_of_first_hash(client)
    adapter = object.__new__(PikPakDownloader)
    adapter._session = AsyncMock()
    adapter._fs = AsyncMock()
    adapter._fs.list_files_in_folder.return_value = []
    adapter._tasks = MagicMock()
    adapter._tasks.get_all = AsyncMock(side_effect=[
        [],
        [{"id": "t1", "file_url": url, "phase": "PHASE_TYPE_COMPLETE"}],
    ])
    adapter._tasks.delete = AsyncMock()
    adapter._client = AsyncMock()
    dl.add_torrents.side_effect = adapter.add_torrents

    client.portal.call(rss_refresh_job)

    assert adapter._fs.list_files_in_folder.await_count == 1
    assert adapter._tasks.delete.await_count == 1


def test_locked_write_does_not_stop_the_next_feed(authed_client):
    client, dl, _ = authed_client
    seed(client)
    assert add_non_aggregate_rss(client, name="Other", url=DRAGON_MAID_RSS_URL).status_code == 200
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute("update torrent set downloaded=0, pikpak_cloud_path=null")
        db.execute("update rssitem set last_status=null")
    blocker = sqlite3.connect(DB_PATH, timeout=0, check_same_thread=False)

    def short_busy_timeout(dbapi_connection, _record, _proxy):
        dbapi_connection.execute("pragma busy_timeout=100")

    def release_blocker(context):
        if "database is locked" in str(context.original_exception):
            blocker.rollback()

    dl.reset_mock()

    def add(**_kwargs):
        if dl.add_torrents.await_count == 1:
            blocker.execute("BEGIN IMMEDIATE")
        return True

    dl.add_torrents.side_effect = add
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


def pikpak_with_mocked_cloud(dl, urls, *, user_task=None):
    """The real PikPak adapter on a mocked cloud. The second add waits 0.9s.

    ``user_task`` says when the user adds their own task for the second hash
    in PikPak: ``"first_add"`` while the first submit is answered,
    ``"second_add"`` while the second one is, after every task-list read the
    refresh made for it.
    """
    session = MagicMock()
    session.ensure_valid_token = AsyncMock()
    wire = MagicMock()
    session.client = wire
    wire.PIKPAK_API_HOST = "mock.invalid"
    offline: list[dict] = []

    async def list_page(**_kwargs):
        return {"tasks": list(offline)}

    second_add_in_flight = threading.Event()

    def add_user_task():
        offline.append(dict(
            id="user-task", file_url=urls[1], phase="PHASE_TYPE_RUNNING",
            file_id="user-file",
        ))

    async def offline_download(*, file_url, parent_id):
        url = next(u for u in urls if extract_hash(u) == extract_hash(file_url))
        if url == urls[0] and user_task == "first_add":
            add_user_task()
        if url == urls[1] and user_task == "second_add":
            add_user_task()
        offline.append(dict(
            id=f"job-{urls.index(url)}", file_url=file_url,
            phase="PHASE_TYPE_RUNNING",
        ))
        if url == urls[1]:
            second_add_in_flight.set()
            await asyncio.sleep(0.9)
        return {}

    async def delete_tasks(_method, _url, *, params, headers):
        removed = set(params["task_ids"].split(","))
        offline[:] = [task for task in offline if task["id"] not in removed]
        return SimpleNamespace(status_code=200, text="OK")

    wire.offline_list = AsyncMock(side_effect=list_page)
    wire.offline_download = AsyncMock(side_effect=offline_download)
    wire.httpx_client.request = AsyncMock(side_effect=delete_tasks)
    wire.delete_to_trash = AsyncMock()
    adapter = object.__new__(PikPakDownloader)
    adapter._session = session
    adapter._client = wire
    adapter._fs = AsyncMock()
    adapter._fs.invalidate_path_cache = MagicMock()
    adapter._fs.get_or_create_folder.return_value = "folder"
    adapter._fs.folder_id.return_value = "folder"
    adapter._tasks = OfflineTasks(session)
    dl.reset_mock()
    dl.add_torrents.side_effect = adapter.add_torrents
    dl.held_hashes.side_effect = adapter.held_hashes
    dl.torrents_delete.side_effect = adapter.torrents_delete
    return wire, second_add_in_flight, offline


def deleted_task_params(wire):
    return [call.kwargs["params"] for call in wire.httpx_client.request.await_args_list]


@pytest.mark.parametrize("user_task", [None, "first_add", "second_add"])
@pytest.mark.parametrize("action", ["disable", "delete"])
def test_keep_files_stop_while_refresh_submits_removes_no_task(
    authed_client, action, user_task
):
    """A stop that keeps files does not wait for the submit in flight and
    removes no task: neither the refresh's own nor one the user added for the
    same hash at any point. The accepted submit is still recorded."""
    client, dl, _ = authed_client
    urls = list(seed(client))
    wire, in_flight, offline = pikpak_with_mocked_cloud(dl, urls, user_task=user_task)

    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(client.portal.call, run_refresh_once, 1)
        assert in_flight.wait(10)
        resp = (disable_card if action == "disable" else delete_card)(client, 1)
        assert job.result(10).ok

    assert resp.status_code == 200
    assert deleted_task_params(wire) == []
    assert wire.delete_to_trash.await_count == 0
    assert {t["id"] for t in offline} >= {"job-0", "job-1"}
    assert ("user-task" in {t["id"] for t in offline}) == (user_task is not None)
    with closing(sqlite3.connect(DB_PATH)) as db:
        recorded = db.execute(
            "select downloaded from torrent where url=?", (urls[1],)
        ).fetchone()
    assert recorded in {(1,), None}


@pytest.mark.parametrize("action", ["disable", "delete"])
def test_delete_files_stop_while_refresh_submits_never_deletes_pikpak_tasks_by_hash(
    authed_client, action
):
    """A stop that deletes files waits for the submit in flight, then asks
    the PikPak adapter nothing: a PikPak file is the file ledger's, trashed
    by a PURGE op by its file ID (``services/download_removal.py``), and a
    task is never found by its hash to delete it with its files (#4, #7)."""
    client, dl, _ = authed_client
    urls = list(seed(client))
    wire, in_flight, offline = pikpak_with_mocked_cloud(dl, urls)

    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(client.portal.call, run_refresh_once, 1)
        assert in_flight.wait(10)
        resp = (disable_card if action == "disable" else delete_card)(client, 1, file=True)
        assert job.result(10).ok

    assert resp.status_code == 200
    assert deleted_task_params(wire) == []
    assert wire.delete_to_trash.await_count == 0
    assert {t["id"] for t in offline} == {"job-0", "job-1"}
    assert dl.add_torrents.await_count == 2


def test_other_bangumi_collecting_the_same_hash_keeps_its_task(authed_client, monkeypatch):
    """Bangumi 1 is disabled while its refresh submit of a hash is in flight.
    Bangumi 2 then collects the same hash from the WebUI. The collect ends
    downloaded and its PikPak task stays."""
    client, dl, _ = authed_client
    from module.conf import settings

    monkeypatch.setattr(settings.rss_parser, "filter", ["720", r"\d+-\d"])
    urls = list(seed(client))
    dl.add_torrents.return_value = False
    assert add_non_aggregate_rss(
        client, name="Second", url=DRAGON_MAID_RSS_URL
    ).status_code == 200
    other = next(b for b in get_all_bangumi(client).json() if b["id"] == 2)
    shared_hash = urls[1].split("/")[-1].removesuffix(".torrent")
    shared = SimpleNamespace(name="Shared", url=urls[1], hash=shared_hash, homepage="")
    wire, in_flight, offline = pikpak_with_mocked_cloud(dl, urls)
    disabled = threading.Event()
    collected = []
    list_page = wire.offline_list.side_effect

    async def collect():
        collected.append(await asyncio.to_thread(
            client.post, "/api/v1/rss/collect", json=other
        ))

    async def list_then_collect(**kwargs):
        if disabled.is_set() and not collected:
            await collect()
        return await list_page(**kwargs)

    wire.offline_list.side_effect = list_then_collect
    dl.torrents_info.side_effect = lambda *a, **k: [
        SimpleNamespace(hash=extract_hash(t["file_url"])) for t in offline
    ]
    with ThreadPoolExecutor(max_workers=1) as pool, patch("module.searcher.SearchTorrent") as search:
        searcher = search.return_value.__enter__.return_value
        searcher.search_season.return_value = [shared]
        searcher.get_torrents.return_value = [shared]
        job = pool.submit(client.portal.call, run_refresh_once, 1)
        assert in_flight.wait(10)
        assert disable_card(client, 1).status_code == 200
        disabled.set()
        assert job.result(10).ok
        if not collected:
            client.portal.call(collect)

    with closing(sqlite3.connect(DB_PATH)) as db:
        claimed = db.execute(
            "select downloaded from torrent where bangumi_id=2 and hash=?",
            (shared_hash,),
        ).fetchone()
    assert collected[0].status_code == 200
    assert claimed == (1,)
    assert deleted_task_params(wire) == []
    assert shared_hash in {extract_hash(t["file_url"]) for t in offline}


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


def test_refresh_reads_no_qbittorrent_status_per_submit(authed_client):
    client, dl, _ = authed_client
    pending_torrents(client, 50)
    qb = object.__new__(QBittorrentDownloader)
    qb._client = MagicMock()
    qb._client.torrents_info.return_value = []
    qb._client.torrents_add.return_value = "Ok."
    dl.reset_mock()
    dl.held_hashes.side_effect = qb.held_hashes
    dl.add_torrents.side_effect = qb.add_torrents

    assert client.portal.call(run_refresh_once, 1).ok

    assert qb._client.torrents_add.call_count == 50
    assert qb._client.torrents_info.call_count == 0


@pytest.mark.parametrize("list_fails", [False, True])
def test_refresh_reads_the_pikpak_task_list_once_per_submit(authed_client, list_fails):
    client, dl, _ = authed_client
    pending_torrents(client, 50)
    wire, _in_flight, _offline = pikpak_with_mocked_cloud(dl, ["-", "-"])

    async def page(**kwargs):
        if list_fails:
            raise OSError("task list unavailable")
        return {"tasks": [], "next_page_token": "" if kwargs.get("next_page_token") else "p2"}

    wire.offline_list.side_effect = page
    wire.offline_download.side_effect = None
    wire.offline_download.return_value = {}

    assert client.portal.call(run_refresh_once, 1).ok

    assert wire.offline_download.await_count == 50
    assert wire.offline_list.await_count == (50 if list_fails else 100)


def test_reused_torrent_id_is_not_marked_by_an_old_submit(authed_client, monkeypatch):
    client, dl, _ = authed_client
    from module.conf import settings

    # A local config_dev.json with more global rules filters every torrent of the
    # second feed, which then goes to pending review and is not in get/all.
    monkeypatch.setattr(settings.rss_parser, "filter", ["720", r"\d+-\d"])
    seed(client)
    dl.add_torrents.return_value = False
    assert add_non_aggregate_rss(
        client, name="Second", url=DRAGON_MAID_RSS_URL
    ).status_code == 200
    other = next(b for b in get_all_bangumi(client).json() if b["id"] == 2)
    new_hash = "e" * 40
    new_url = f"https://example.invalid/{new_hash}.torrent"
    new = SimpleNamespace(name="Replacement", url=new_url, hash=new_hash, homepage="")
    first_add_in_flight = threading.Event()
    release = threading.Event()

    async def add(*, urls, **_kwargs):
        if new_url in urls:
            return False
        if not first_add_in_flight.is_set():
            first_add_in_flight.set()
            await asyncio.to_thread(release.wait, 8)
        return True

    dl.add_torrents.side_effect = add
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
    cloud = AsyncMock()
    cloud.client.offline_list.return_value = {"tasks": []}
    adapter = object.__new__(PikPakDownloader)
    adapter._tasks = OfflineTasks(cloud)
    dl.reset_mock()
    dl.held_hashes.side_effect = adapter.held_hashes

    assert client.portal.call(run_refresh_once).ok

    assert dl.add_torrents.await_count == 0
    assert dl.held_hashes.await_count == 0
    assert cloud.client.offline_list.await_count == 0
