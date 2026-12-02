"""Every path that submits, deletes or moves a bangumi's downloader tasks, or
moves its torrent rows, runs as one change in the one queue
(``module/concurrency/mutation.py``).

Each test runs one path while another path's downloader call is in flight,
and checks that the downloader and the database agree afterwards.
"""

import asyncio
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager
from unittest.mock import patch

import pytest

from module.database.engine import DB_PATH, AsyncSessionLocal
from module.domain.models.bangumi import Bangumi
from module.scheduler.jobs.rss_refresh import _trigger_downloads
from module.services.downloader.interface import TorrentInfo
from tests.test_e2e.conftest import add_non_aggregate_rss


@pytest.fixture(autouse=True)
def _pin_global_filter(monkeypatch):
    from module.conf import settings

    monkeypatch.setattr(settings.rss_parser, "filter", ["720", r"\d+-\d"])


def sql(query, params=()):
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        return db.execute(query, params).fetchall()


def url_hash(url):
    return url.split("/")[-1].removesuffix(".torrent").lower()


class FakeTasks:
    """The downloader's tasks as ``{hash: save_path}``. The add numbered
    ``slow_add`` waits 0.9s before its task appears."""

    def __init__(self, dl, slow_add=1):
        self.tasks: dict[str, str] = {}
        self.in_flight = threading.Event()
        self.adds = 0
        dl.reset_mock()

        async def add(*, urls, save_path, **_kwargs):
            self.adds += 1
            if self.adds == slow_add:
                self.in_flight.set()
                await asyncio.sleep(0.9)
            for url in urls:
                self.tasks[url_hash(url)] = save_path
            return True

        async def delete(hashes, tracked, delete_files):
            for torrent_hash in hashes:
                self.tasks.pop(torrent_hash.lower(), None)
            return True

        async def move(hashes, tracked, path):
            moved = [h for h in hashes if h.lower() in self.tasks]
            for torrent_hash in moved:
                self.tasks[torrent_hash.lower()] = path
            return moved

        async def info(tracked=(), status_filter=None, **_kwargs):
            return [
                TorrentInfo(
                    hash=h, name=h, state="completed", progress=1.0,
                    save_path=path, size=1, files=[],
                )
                for h, path in self.tasks.items()
            ]

        dl.add_torrents.side_effect = add
        dl.torrents_delete.side_effect = delete
        dl.move_torrent.side_effect = move
        dl.torrents_info.side_effect = info


def while_in_flight(fake, first, then, *, timeout=10):
    """Run ``first`` in a thread; once its slow add is in flight run
    ``then`` and return both results."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(first)
        assert fake.in_flight.wait(timeout)
        second = then()
        return job.result(timeout), second


def submit_pending(client, dl):
    """The submit half of an RSS refresh: every torrent waiting for the
    downloader, one at a time under its bangumi's lock."""

    async def run():
        async with AsyncSessionLocal() as session:
            await _trigger_downloads(session, dl)

    client.portal.call(run)


def subscribe(client, **kwargs):
    assert add_non_aggregate_rss(client, **kwargs).status_code == 200


def test_backfill_holds_the_lock_so_disable_with_files_removes_its_tasks(authed_client):
    client, dl, _ = authed_client
    subscribe(client)
    sql("delete from torrent")
    fake = FakeTasks(dl)

    backfill, disable = while_in_flight(
        fake,
        lambda: client.post("/api/v1/bangumi/1/backfill-source"),
        lambda: client.delete("/api/v1/bangumi/disable/1?file=true"),
    )

    assert backfill.status_code == disable.status_code == 200
    assert fake.tasks == {}


def test_backfill_after_a_disable_with_files_submits_nothing(authed_client):
    client, dl, _ = authed_client
    subscribe(client)
    sql("delete from torrent")
    fake = FakeTasks(dl)

    assert client.delete("/api/v1/bangumi/disable/1?file=true").status_code == 200
    assert client.post("/api/v1/bangumi/1/backfill-source").status_code == 200

    assert fake.adds == 0
    assert fake.tasks == {}


def test_redownload_holds_the_lock_so_disable_with_files_removes_its_task(authed_client):
    client, dl, _ = authed_client
    subscribe(client)
    fake = FakeTasks(dl)
    fake.tasks.update({h: "/old" for (h,) in sql("select hash from torrent")})

    redownload, disable = while_in_flight(
        fake,
        lambda: client.post("/api/v1/bangumi/torrent/download?torrent_id=1"),
        lambda: client.delete("/api/v1/bangumi/disable/1?file=true"),
    )

    assert redownload.status_code == disable.status_code == 200
    assert fake.tasks == {}


def two_bangumi_with_pending_torrents(client):
    """Bangumi 1 keeps its first six torrents, downloaded. Bangumi 2, saved
    in its own folder, owns the other six, which wait for the downloader."""
    subscribe(client)

    async def add_second():
        async with AsyncSessionLocal() as session:
            session.add(Bangumi(
                series_id=1, group_name="Other", rss_link="", rss_id=1,
                mikan_subgroup_id=99999, path_override="/second", eps_collect=True,
            ))
            await session.commit()

    client.portal.call(add_second)
    sql("update bangumi set eps_collect=1")
    sql(
        "update torrent set bangumi_id=2, downloaded=0, pikpak_cloud_path=null"
        " where id > 6"
    )


def test_merge_waits_for_a_refresh_submit_of_the_loser(authed_client):
    client, dl, _ = authed_client
    two_bangumi_with_pending_torrents(client)
    fake = FakeTasks(dl, slow_add=2)

    _, merge = while_in_flight(
        fake,
        lambda: submit_pending(client, dl),
        lambda: client.post(
            "/api/v1/bangumi/merge", json={"winner_id": 1, "loser_id": 2}
        ),
    )

    assert merge.status_code == 200
    downloaded = {h for (h,) in sql("select hash from torrent where downloaded=1")}
    assert set(fake.tasks) <= downloaded
    assert sql("select count(*) from torrent where bangumi_id=2") == [(0,)]


def test_merge_of_a_loser_without_torrents_waits_for_the_submit_too(authed_client):
    """One change at a time: even a merge that moves no torrent row waits
    for the refresh submit in flight, then goes through."""
    client, dl, _ = authed_client
    two_bangumi_with_pending_torrents(client)
    sql("delete from torrent where bangumi_id=1")
    fake = FakeTasks(dl, slow_add=2)

    def merge_timed():
        start = time.monotonic()
        resp = client.post("/api/v1/bangumi/merge", json={"winner_id": 2, "loser_id": 1})
        return resp, time.monotonic() - start

    _, (merge, seconds) = while_in_flight(
        fake, lambda: submit_pending(client, dl), merge_timed
    )

    assert merge.status_code == 200
    assert seconds > 0.3


def one_bangumi_waiting_for_the_downloader(client):
    subscribe(client)
    sql("update bangumi set eps_collect=1")
    sql("update torrent set downloaded=0, pikpak_cloud_path=null")


def test_series_title_change_waits_for_a_refresh_submit(authed_client):
    client, dl, _ = authed_client
    one_bangumi_waiting_for_the_downloader(client)
    fake = FakeTasks(dl, slow_add=2)

    _, rename = while_in_flight(
        fake,
        lambda: submit_pending(client, dl),
        lambda: client.patch("/api/v1/series/1", json={"canonical_title": "New Boss"}),
    )

    assert rename.status_code == 200
    folders = set(fake.tasks.values())
    assert len(folders) == 1 and "New Boss" in folders.pop()
    rows = dict(sql("select hash, pikpak_cloud_path from torrent where downloaded=1"))
    assert rows == fake.tasks


@pytest.mark.parametrize(
    "body", [{"default_filter": "1080"}, {"poster_url": "/p.jpg"}]
)
def test_series_edit_that_moves_no_folder_does_not_wait_for_a_slow_submit(authed_client, body):
    """Round 4: an edit that only writes rows never waits for the downloader
    (the submit hands the queue back while the downloader answers)."""
    client, dl, _ = authed_client
    one_bangumi_waiting_for_the_downloader(client)
    fake = FakeTasks(dl, slow_add=2)

    def edit_timed():
        start = time.monotonic()
        resp = client.patch("/api/v1/series/1", json=body)
        return resp, time.monotonic() - start

    _, (edit, seconds) = while_in_flight(
        fake, lambda: submit_pending(client, dl), edit_timed
    )

    assert edit.status_code == 200
    assert seconds < 0.3


def test_overlapping_locked_paths_all_finish(authed_client):
    """While a refresh submit holds bangumi 1's lock, a series title change
    (bangumi 1), a merge (bangumi 1 and 2) and a re-download (bangumi 2)
    all wait for locks. Every one of them finishes."""
    client, dl, _ = authed_client
    two_bangumi_with_pending_torrents(client)
    sql("update torrent set downloaded=0, pikpak_cloud_path=null where bangumi_id=1")
    (other_id,) = sql("select max(id) from torrent where bangumi_id=2")[0]
    fake = FakeTasks(dl, slow_add=2)

    def overlap():
        with ThreadPoolExecutor(max_workers=3) as pool:
            rename = pool.submit(
                client.patch, "/api/v1/series/1", json={"canonical_title": "New Boss"}
            )
            merge = pool.submit(
                client.post, "/api/v1/bangumi/merge", json={"winner_id": 1, "loser_id": 2}
            )
            redownload = pool.submit(
                client.post, f"/api/v1/bangumi/torrent/download?torrent_id={other_id}"
            )
            return rename.result(15), merge.result(15), redownload.result(15)

    start = time.monotonic()
    _, (rename, merge, redownload) = while_in_flight(
        fake, lambda: submit_pending(client, dl), overlap, timeout=15
    )

    assert time.monotonic() - start < 15
    assert rename.status_code == merge.status_code == 200
    assert redownload.status_code in (200, 409)


def test_redownload_of_a_disabled_bangumi_is_refused(authed_client):
    client, dl, _ = authed_client
    subscribe(client)
    fake = FakeTasks(dl)
    fake.tasks.update({h: "/old" for (h,) in sql("select hash from torrent")})
    assert client.delete("/api/v1/bangumi/disable/1?file=true").status_code == 200

    resp = client.post("/api/v1/bangumi/torrent/download?torrent_id=1")

    assert resp.status_code == 400
    assert "disabled" in resp.json()["msg_en"]
    assert fake.adds == 0
    assert fake.tasks == {}


@contextmanager
def renames_seen_with_locks():
    """``{bangumi_id: whether the change queue was held}`` for every
    ``rename_bangumi`` call in the block."""
    from module.concurrency.mutation import mutation_held
    from module.services.renamer import RenamerService

    seen: dict[int, bool] = {}
    original = RenamerService.rename_bangumi

    async def spy(self, downloader, bangumi_id, retrigger=False):
        seen[bangumi_id] = mutation_held()
        return await original(self, downloader, bangumi_id, retrigger=retrigger)

    with patch.object(RenamerService, "rename_bangumi", spy):
        yield seen


def series_title():
    return sql("select canonical_title from series where id=1")[0][0]


def test_series_title_change_to_the_same_folder_renames_under_the_locks(authed_client):
    client, dl, _ = authed_client
    subscribe(client)
    FakeTasks(dl)

    with renames_seen_with_locks() as seen:
        resp = client.patch("/api/v1/series/1", json={"canonical_title": series_title() + " "})

    assert resp.status_code == 200
    assert seen == {1: True}


def test_series_title_change_reads_the_folder_after_taking_the_rename_lock(authed_client):
    """Another title change lands just before this one takes the rename
    lock. This one still moves the files, so it holds the locks."""
    import module.api.v1.series as series_api
    from module.services.identity_resolver import _derive_root_path

    client, dl, _ = authed_client
    subscribe(client)
    FakeTasks(dl)
    title = series_title()
    real_guard = series_api.rename_lock_guard

    @asynccontextmanager
    async def guard_after_another_rename():
        sql(
            "update series set canonical_title='Show Y', root_path=? where id=1",
            (_derive_root_path("Show Y"),),
        )
        async with real_guard() as lock:
            yield lock

    with renames_seen_with_locks() as seen, patch.object(
        series_api, "rename_lock_guard", guard_after_another_rename
    ):
        resp = client.patch("/api/v1/series/1", json={"canonical_title": title + " "})

    assert resp.status_code == 200
    assert seen == {1: True}


def add_bangumi_to_series_1():
    columns = [
        name for (_cid, name, *_rest) in sql("pragma table_info(bangumi)")
        if name not in ("id", "mikan_subgroup_id")
    ]
    names = ", ".join(columns)
    sql(
        f"insert into bangumi ({names}, mikan_subgroup_id)"
        f" select {names}, 424242 from bangumi where id=1"
    )


def test_series_title_change_renames_only_the_bangumi_it_locked(authed_client):
    import module.api.v1.series as series_api

    client, dl, _ = authed_client
    subscribe(client)
    FakeTasks(dl)
    real_apply = series_api._apply_patch

    def apply_after_a_new_subscription(s, updates):
        add_bangumi_to_series_1()
        real_apply(s, updates)

    with renames_seen_with_locks() as seen, patch.object(
        series_api, "_apply_patch", apply_after_a_new_subscription
    ):
        resp = client.patch("/api/v1/series/1", json={"canonical_title": "New Boss"})

    assert resp.status_code == 200
    assert seen == {1: True}


def test_series_move_commits_before_it_asks_the_downloader_again(authed_client):
    """After a move is recorded, the renamer asks the downloader again. No
    SQLite write lock is held while it answers."""
    client, dl, _ = authed_client
    subscribe(client)
    fake = FakeTasks(dl)
    fake.tasks.update(dict(sql("select hash, pikpak_cloud_path from torrent")))
    list_tasks = dl.torrents_info.side_effect
    writes = []

    async def info_while_writing(*args, **kwargs):
        other = sqlite3.connect(DB_PATH, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            writes.append("ok")
        except sqlite3.OperationalError as exc:
            writes.append(str(exc))
        finally:
            other.close()
        return await list_tasks(*args, **kwargs)

    dl.torrents_info.side_effect = info_while_writing

    resp = client.patch("/api/v1/series/1", json={"canonical_title": "New Boss"})

    assert resp.status_code == 200
    assert dl.move_torrent.await_count == 1
    assert writes and set(writes) == {"ok"}
