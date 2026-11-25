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
from module.services.downloader.pikpak.tasks import OfflineTasks
from module.services.rss_engine import RSSEngine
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
        client, in_flight, lambda: client.delete("/api/v1/bangumi/disable/1?file=true")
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
        return client.patch("/api/v1/bangumi/update/1", json={"year": "2028"})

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


def pikpak_with_mocked_cloud(dl, urls, *, user_adds_second_hash):
    """The real PikPak adapter on a mocked cloud. The second add waits 0.9s.

    With ``user_adds_second_hash`` the user adds their own task for the
    second hash in PikPak while the first submit is answered.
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

    async def offline_download(*, file_url, parent_id):
        if file_url == urls[0] and user_adds_second_hash:
            offline.append(dict(
                id="user-task", file_url=urls[1], phase="PHASE_TYPE_RUNNING",
                file_id="user-file",
            ))
        offline.append(dict(
            id=f"job-{urls.index(file_url)}", file_url=file_url,
            phase="PHASE_TYPE_RUNNING",
        ))
        if file_url == urls[1]:
            second_add_in_flight.set()
            await asyncio.sleep(0.9)
        return {}

    wire.offline_list = AsyncMock(side_effect=list_page)
    wire.offline_download = AsyncMock(side_effect=offline_download)
    wire.httpx_client.request = AsyncMock(
        return_value=SimpleNamespace(status_code=200, text="OK")
    )
    wire.delete_to_trash = AsyncMock()
    adapter = object.__new__(PikPakDownloader)
    adapter._session = session
    adapter._client = wire
    adapter._fs = AsyncMock()
    adapter._fs.get_or_create_folder.return_value = "folder"
    adapter._fs.find_file_id_by_path.return_value = "folder"
    adapter._tasks = OfflineTasks(session)
    dl.reset_mock()
    dl.add_torrents.side_effect = adapter.add_torrents
    dl.held_hashes.side_effect = adapter.held_hashes
    dl.torrents_delete.side_effect = adapter.torrents_delete
    return wire, second_add_in_flight


@pytest.mark.parametrize(
    ("user_adds_second_hash", "deleted_tasks"),
    [
        (True, []),
        (False, [{"task_ids": "job-1", "delete_files": "false"}]),
    ],
)
@pytest.mark.parametrize("action", ["disable", "delete"])
def test_keep_files_stop_while_refresh_submits_never_deletes_files(
    authed_client, action, user_adds_second_hash, deleted_tasks
):
    client, dl, _ = authed_client
    urls = list(seed(client))
    wire, in_flight = pikpak_with_mocked_cloud(
        dl, urls, user_adds_second_hash=user_adds_second_hash
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(client.portal.call, run_refresh_once, 1)
        assert in_flight.wait(10)
        resp = client.delete(f"/api/v1/bangumi/{action}/1?file=false")
        assert job.result(10).ok

    assert resp.status_code == 200
    sent = [call.kwargs["params"] for call in wire.httpx_client.request.await_args_list]
    assert sent == deleted_tasks
    assert wire.delete_to_trash.await_count == 0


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
            assert client.delete("/api/v1/bangumi/delete/1?file=false").status_code == 200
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
    assert reused == (1,)
    assert after == (1, 0, None)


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
