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
from module.services.downloader.interface import (
    NOWHERE,
    Deleted,
    HeldTorrent,
    Moved,
    RenameOutcome,
    TorrentInfo,
)
from tests.shown_helpers import disable_card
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

        async def add(*, url, save_path):
            self.adds += 1
            if self.adds == slow_add:
                self.in_flight.set()
                await asyncio.sleep(0.9)
            self.tasks[url_hash(url)] = save_path
            return True

        async def delete(files, put_in=NOWHERE):
            for torrent_hash in files:
                self.tasks.pop(torrent_hash.lower(), None)
            return Deleted()

        async def move(hashes, path, put_in=NOWHERE):
            found = [h for h in hashes if h.lower() in self.tasks]
            self.tasks.update((h.lower(), path) for h in found)
            return dict.fromkeys(found, Moved(RenameOutcome.OK))

        async def info(tracked=(), status_filter=None, **_kwargs):
            return [
                TorrentInfo(
                    hash=h, name=h, state="completed", progress=1.0,
                    save_path=path, size=1, files=[],
                )
                for h, path in self.tasks.items()
            ]

        async def held_hashes(hashes):
            return {h for h in hashes if h.lower() in self.tasks}

        async def held(hashes, put_in=NOWHERE):
            return {
                h: HeldTorrent(h, self.tasks[h.lower()], False, False, (), ours=True)
                for h in hashes if h.lower() in self.tasks
            }

        dl.add_torrent.side_effect = add
        dl.held.side_effect = held
        dl.held_hashes.side_effect = held_hashes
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
        lambda: disable_card(client, 1, file=True),
    )

    assert backfill.status_code == disable.status_code == 200
    assert fake.tasks == {}


def test_backfill_after_a_disable_with_files_submits_nothing(authed_client):
    client, dl, _ = authed_client
    subscribe(client)
    sql("delete from torrent")
    fake = FakeTasks(dl)

    assert disable_card(client, 1, file=True).status_code == 200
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
        lambda: disable_card(client, 1, file=True),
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
        "update torrent set bangumi_id=2, downloaded=0, pikpak_cloud_path=null, state='pending'"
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


def test_overlapping_locked_paths_all_finish(authed_client):
    """While a refresh submit holds bangumi 1's lock, a merge (bangumi 1 and
    2) and a re-download (bangumi 2) both wait for locks. Both finish."""
    client, dl, _ = authed_client
    two_bangumi_with_pending_torrents(client)
    sql("update torrent set downloaded=0, pikpak_cloud_path=null, state='pending' where bangumi_id=1")
    (other_id,) = sql("select max(id) from torrent where bangumi_id=2")[0]
    fake = FakeTasks(dl, slow_add=2)

    def overlap():
        with ThreadPoolExecutor(max_workers=2) as pool:
            merge = pool.submit(
                client.post, "/api/v1/bangumi/merge", json={"winner_id": 1, "loser_id": 2}
            )
            redownload = pool.submit(
                client.post, f"/api/v1/bangumi/torrent/download?torrent_id={other_id}"
            )
            return merge.result(15), redownload.result(15)

    start = time.monotonic()
    _, (merge, redownload) = while_in_flight(
        fake, lambda: submit_pending(client, dl), overlap, timeout=15
    )

    assert time.monotonic() - start < 15
    assert merge.status_code == 200
    assert redownload.status_code in (200, 409)


def test_redownload_of_a_disabled_bangumi_is_refused(authed_client):
    client, dl, _ = authed_client
    subscribe(client)
    fake = FakeTasks(dl)
    fake.tasks.update({h: "/old" for (h,) in sql("select hash from torrent")})
    assert disable_card(client, 1, file=True).status_code == 200

    resp = client.post("/api/v1/bangumi/torrent/download?torrent_id=1")

    assert resp.status_code == 400
    assert "disabled" in resp.json()["msg_en"]
    assert fake.adds == 0
    assert fake.tasks == {}
