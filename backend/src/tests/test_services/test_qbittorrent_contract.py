"""What the qBittorrent adapter promises, on the fake and on real qBittorrents.

Every test runs on ``FakeClient`` as each version in ``VERSIONS``.
``scripts/qbittorrent/check.sh`` starts the real ones and runs the same tests
on them, given in ``AB_QBITTORRENT``: ``version=url=downloads folder on this
machine``, comma-separated.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import os
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from qbittorrentapi import Client
from qbittorrentapi.exceptions import Conflict409Error

from module.conf import settings
from module.domain.value_objects import TrackedTorrent
from module.services.downloader.interface import (
    Deleted,
    DownloaderRefused,
    FileIdentity,
    HeldTorrent,
    Presence,
    RenameOutcome,
    RetireOutcome,
    TorrentInfo,
)
from module.services.downloader.qbittorrent import QBittorrentDownloader
from tests.fake_qbittorrent import (
    MAGNET,
    VERSIONS,
    FakeClient,
    Files,
    make_torrent,
    shown,
)

FOREIGN = "foreign"
REAL = dict((entry.split("=")[0], entry.split("=")[1:]) for entry in
            filter(None, os.getenv("AB_QBITTORRENT", "").split(",")))


class FakeRig:
    """One qBittorrent, its disk and an address it can download from."""

    def __init__(self, version: str):
        self.version = version
        self.client = FakeClient(version)
        self.base = "/downloads/contract"

    def publish(self, files: Files, root: str | None = None) -> tuple[str, str]:
        url = f"https://example.test/{uuid.uuid4().hex}.torrent"
        return url, self.client.serve(url, files, root)

    async def hold(self, files: Files, folder: str, root: str | None = None) -> str:
        url, _ = self.publish(files, root)
        return self.client.hold(url, folder)

    def put(self, folder: str, name: str) -> None:
        self.client.disk[f"{folder}/{name}"] = FOREIGN

    def lose(self, folder: str, name: str) -> None:
        """Somebody deletes the file on the disk."""
        self.client.lose(f"{folder}/{name}")

    def disk(self, folder: str) -> dict[str, str]:
        """Once every answered call has landed: name -> whose content it is,
        an info-hash or ``FOREIGN``."""
        self.client.settle()
        prefix = f"{folder}/"
        return {p.removeprefix(prefix): owner for p, owner in self.client.disk.items() if p.startswith(prefix)}

    def close(self) -> None:
        pass


class RealRig:
    def __init__(self, version: str, url: str, downloads: str):
        self.version = version
        self.client = Client(host=url, REQUESTS_ARGS={"timeout": (3, 20)})
        self.base = f"/downloads/{uuid.uuid4().hex}"
        self.downloads = Path(downloads)
        self.owners: dict[bytes, str] = {}
        self.served: dict[str, bytes] = {}
        served = self.served

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                data = served.get(self.path)
                self.send_response(200 if data else 404)
                self.end_headers()
                self.wfile.write(data or b"")

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("0.0.0.0", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _path(self, folder: str, name: str = "") -> Path:
        return self.downloads / folder.removeprefix("/downloads/") / name

    def _write(self, folder: str, name: str, data: bytes, owner: str) -> None:
        path = self._path(folder, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.owners[hashlib.sha1(data).digest()] = owner

    def publish(self, files: Files, root: str | None = None) -> tuple[str, str]:
        data, info_hash = make_torrent(files, root)
        self.served[f"/{info_hash}.torrent"] = data
        return f"http://host.docker.internal:{self.server.server_port}/{info_hash}.torrent", info_hash

    async def hold(self, files: Files, folder: str, root: str | None = None) -> str:
        data, info_hash = make_torrent(files, root)
        for name, content in files:
            self._write(folder, shown(name), content, info_hash)
        self.client.torrents_add(torrent_files=[data], save_path=folder, category="Bangumi", is_paused=False,
                                 use_auto_torrent_management=False, content_layout="NoSubfolder")
        for _ in range(200):
            [*held] = self.client.torrents_info(torrent_hashes=info_hash)
            if held and held[0].progress >= 1 and "check" not in held[0].state.lower():
                return info_hash
            await asyncio.sleep(0.1)
        raise AssertionError(f"{self.version} did not take the seeded torrent")

    def put(self, folder: str, name: str) -> None:
        self._write(folder, name, os.urandom(500), FOREIGN)

    def lose(self, folder: str, name: str) -> None:
        self._path(folder, name).unlink()

    def disk(self, folder: str) -> dict[str, str]:
        time.sleep(1)
        root = self._path(folder)
        return {str(p.relative_to(root)): self.owners.get(hashlib.sha1(p.read_bytes()).digest(), "unknown")
                for p in root.rglob("*") if p.is_file()}

    def close(self) -> None:
        self.server.shutdown()
        ours = [t.hash for t in self.client.torrents_info() if t.save_path.startswith(self.base)]
        if ours:
            self.client.torrents_delete(delete_files=True, torrent_hashes=ours)


@pytest.fixture(params=[*(f"fake-{v}" for v in VERSIONS), *(f"real-{v}" for v in REAL)])
def rig(request, monkeypatch) -> Iterator[FakeRig | RealRig]:
    kind, version = request.param.split("-")
    rig = FakeRig(version) if kind == "fake" else RealRig(version, *REAL[version])
    monkeypatch.setattr(settings.downloader, "path", rig.base)
    yield rig
    rig.close()


@pytest.fixture
def qb(rig, monkeypatch) -> QBittorrentDownloader:
    monkeypatch.setattr("module.services.downloader.qbittorrent._last_rename", float("-inf"))
    with patch("module.services.downloader.qbittorrent.Client", return_value=rig.client):
        return QBittorrentDownloader("http://qb", "u", "p", False)


def episode(name: str = "[G] Show - 01.mkv") -> Files:
    return [(name, os.urandom(20000))]


def as_info(info_hash: str) -> TorrentInfo:
    return TorrentInfo(hash=info_hash, name="", state="", progress=1.0, save_path="", size=0, files=[])


def sees_the_disk(rig) -> bool:
    """qBittorrent 4 cannot list a folder."""
    return not rig.version.startswith("4.")


async def retire(rig, qb: QBittorrentDownloader, info_hash: str, folder: str, name: str, size: int | None = None):
    """Retire a release for one that is there, as a switch does."""
    if not sees_the_disk(rig):
        pytest.skip("nothing is retired by a qBittorrent that cannot list a folder")
    instead = await rig.hold(episode("new.mkv"), f"{rig.base}/Instead")
    return await qb.retire_file(TrackedTorrent(info_hash, folder), FileIdentity(folder, name, info_hash, size),
                                "delete", FileIdentity(f"{rig.base}/Instead", "new.mkv", instead))


async def delete(qb: QBittorrentDownloader, *hashes: str) -> Deleted:
    """Delete these torrents with the files they have now."""
    return await qb.torrents_delete({h: torrent.paths for h, torrent in (await qb.held(hashes)).items()})


async def landed(qb: QBittorrentDownloader, info_hash: str, folder: str | None = None) -> HeldTorrent:
    """The torrent once it is held (in ``folder``)."""
    for _ in range(200):
        held = (await qb.held([info_hash])).get(info_hash)
        if held and not held.moving and folder in (None, held.folder):
            return held
        await asyncio.sleep(0.05)
    raise AssertionError(f"{info_hash} did not land in {folder}")


async def test_the_files_of_a_tracked_torrent_are_read(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    ours = await rig.hold(episode(), season)
    other = await rig.hold(episode("other.mkv"), season)

    listed = {t.hash: t for t in await qb.torrents_info([TrackedTorrent(ours, season)], status_filter="completed")}

    assert [(f.name, f.size) for f in listed[ours].files] == [("[G] Show - 01.mkv", 20000)]
    assert listed[ours].save_path == season
    assert listed[other].files == []


async def test_an_added_url_is_held_with_its_files_at_the_top_of_the_folder(rig, qb):
    url, pack = rig.publish([("01.mkv", os.urandom(20000)), ("02.mkv", os.urandom(20000))], root="Pack")

    assert await qb.add_torrents([url], f"{rig.base}/Show/Season 1") is True

    held = await landed(qb, pack)
    assert held.folder == f"{rig.base}/Show/Season 1"
    assert [f.name for f in held.files] == ["01.mkv", "02.mkv"]


async def test_an_added_url_that_gives_no_torrent_is_taken_and_never_held(rig, qb):
    url, info_hash = rig.publish(episode())

    assert await qb.add_torrents([url.replace(".torrent", ".gone")], f"{rig.base}/Show") is True

    await asyncio.sleep(0.5)
    assert await qb.held_hashes([info_hash]) == set()


async def test_a_magnet_is_held_without_files_and_refused_the_second_time(rig, qb):
    info_hash = uuid.uuid4().hex + "0" * 8

    assert await qb.add_torrents([MAGNET + info_hash], f"{rig.base}/Show") is True
    held = await landed(qb, info_hash)
    assert (held.files, held.complete) == ((), False)
    with pytest.raises(Conflict409Error):
        await qb.original_names(info_hash)
    assert await qb.add_torrents([MAGNET + info_hash], f"{rig.base}/Show") is False


async def test_a_link_that_is_none_is_refused(rig, qb):
    assert await qb.add_torrents(["not a link"], f"{rig.base}/Show") is False


async def test_a_rename_is_done_when_it_answers_and_can_run_again(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    info_hash = await rig.hold(episode(), season)

    for _ in range(2):
        outcome = await qb.torrents_rename_file(as_info(info_hash), "[G] Show - 01.mkv", "Show S01E01.mkv")
        assert outcome is RenameOutcome.OK
        assert [f.name for f in (await qb.held([info_hash]))[info_hash].files] == ["Show S01E01.mkv"]
    assert rig.disk(season) == {"Show S01E01.mkv": info_hash}


async def test_a_rename_never_overwrites_another_torrents_file(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    old = await rig.hold(episode("Show S01E01.mkv"), season)
    new = await rig.hold(episode("[G] Show - 01v2.mkv"), season)

    outcome = await qb.torrents_rename_file(as_info(new), "[G] Show - 01v2.mkv", "Show S01E01.mkv")

    assert outcome is RenameOutcome.CONFLICT
    assert rig.disk(season) == {"Show S01E01.mkv": old, "[G] Show - 01v2.mkv": new}


async def test_from_5_0_on_the_owners_own_file_is_seen_and_kept(rig, qb):
    if not sees_the_disk(rig):
        pytest.skip("qBittorrent 4 cannot list a folder")
    season = f"{rig.base}/Show/Season 1"
    info_hash = await rig.hold(episode(), season)
    rig.put(season, "Show S01E01.mkv")

    listed = await qb.list_folder(season)
    renamed = await qb.torrents_rename_file(as_info(info_hash), "[G] Show - 01.mkv", "Show S01E01.mkv")
    elsewhere = await rig.hold(episode("Show S01E01.mkv"), f"{rig.base}/Elsewhere")
    moved = await qb.move_torrent([elsewhere], season)

    assert {(f.name, f.owner_hash) for f in listed} == {("[G] Show - 01.mkv", info_hash), ("Show S01E01.mkv", None)}
    assert (renamed, moved) == (RenameOutcome.CONFLICT, False)
    assert rig.disk(season) == {"[G] Show - 01.mkv": info_hash, "Show S01E01.mkv": FOREIGN}


async def test_a_name_another_file_of_the_pack_has_is_a_conflict(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    pack = await rig.hold([("01.mkv", os.urandom(20000)), ("02.mkv", os.urandom(20000))], season, root="Pack")

    assert await qb.torrents_rename_file(as_info(pack), "02.mkv", "01.mkv") is RenameOutcome.CONFLICT


async def test_a_file_that_is_not_there_is_an_error_not_a_conflict(rig, qb):
    info_hash = await rig.hold(episode(), f"{rig.base}/Show/Season 1")

    assert await qb.torrents_rename_file(as_info(info_hash), "gone.mkv", "Show S01E01.mkv") is RenameOutcome.ERROR
    assert await qb.torrents_rename_file(as_info("0" * 40), "gone.mkv", "Show S01E01.mkv") is RenameOutcome.ERROR


async def test_a_move_lands_with_the_same_file_names(rig, qb):
    old, new = f"{rig.base}/Show/Season 1", f"{rig.base}/New Show/Season 1"
    info_hash = await rig.hold(episode("Show S01E01.mkv"), old)

    assert await qb.move_torrent([info_hash], new) is True

    held = await landed(qb, info_hash, new)
    assert [f.name for f in held.files] == ["Show S01E01.mkv"]
    assert (rig.disk(new), rig.disk(old)) == ({"Show S01E01.mkv": info_hash}, {})


async def test_a_move_leaves_a_torrent_whose_name_is_taken_there(rig, qb):
    old, new = f"{rig.base}/Show/Season 1", f"{rig.base}/New Show/Season 1"
    there = await rig.hold(episode("Show S01E01.mkv"), new)
    blocked = await rig.hold(episode("Show S01E01.mkv"), old)
    free = await rig.hold(episode("Show S01E02.mkv"), old)

    assert await qb.move_torrent([blocked, free], new) is False

    await landed(qb, free, new)
    assert (await qb.held([blocked]))[blocked].folder == old
    assert rig.disk(old) == {"Show S01E01.mkv": blocked}
    assert rig.disk(new) == {"Show S01E01.mkv": there, "Show S01E02.mkv": free}


async def test_of_two_moved_torrents_with_one_name_only_the_first_moves(rig, qb):
    new = f"{rig.base}/New Show/Season 1"
    first = await rig.hold(episode("Show S01E01.mkv"), f"{rig.base}/A")
    second = await rig.hold(episode("Show S01E01.mkv"), f"{rig.base}/B")

    assert await qb.move_torrent([first, second], new) is False

    on_disk = {h for f in (new, f"{rig.base}/A", f"{rig.base}/B") for h in rig.disk(f).values()}
    assert on_disk == {first, second}


async def test_a_folder_that_cannot_be_made_raises(rig, qb):
    info_hash = await rig.hold(episode(), f"{rig.base}/Show")

    with pytest.raises(Conflict409Error):
        await qb.move_torrent([info_hash], "/proc/nope")


async def test_the_release_groups_names_survive_renames_and_padding(rig, qb):
    pack = await rig.hold([("[G] Show - 01.mkv", os.urandom(20000)), ("[G] Show - 02.mkv", os.urandom(20000))],
                          f"{rig.base}/Show/Season 1", root="Pack")
    await qb.torrents_rename_file(as_info(pack), "[G] Show - 02.mkv", "Show S01E02.mkv")

    names = await qb.original_names(pack)

    now = {f.index: f.name for f in (await qb.held([pack]))[pack].files}
    assert names == {0: "Pack/[G] Show - 01.mkv", 1: "Pack/[G] Show - 02.mkv"}
    assert now == {0: "[G] Show - 01.mkv", 1: "Show S01E02.mkv"}


async def test_a_name_that_is_no_utf8_still_tells_its_episode(rig, qb):
    """qBittorrent swallows the 0 of 第01话 and lists ``__1__.mkv``."""
    pack = await rig.hold([("第01话.mkv".encode("gbk"), os.urandom(20000)),
                           ("[G] Show - 02.mkv", os.urandom(20000))], f"{rig.base}/Show/Season 1", root="Pack")

    assert (await qb.held([pack]))[pack].files[0].name == "__1__.mkv"
    assert await qb.original_names(pack) == {0: "Pack/\ufffd\ufffd01\ufffd\ufffd.mkv", 1: "Pack/[G] Show - 02.mkv"}


async def test_a_retired_file_is_gone_when_it_answers(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    old = await rig.hold(episode("Show S01E01.mkv"), season)

    outcome = await retire(rig, qb, old, season, "Show S01E01.mkv", 20000)

    assert outcome == (RetireOutcome.RETIRED, old)
    assert await qb.list_folder(season) == [] and rig.disk(season) == {}
    assert await retire(rig, qb, old, season, "Show S01E01.mkv") == (RetireOutcome.ALREADY_GONE, None)


async def test_nothing_is_retired_for_a_file_that_is_not_seen_on_the_disk(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    old = await rig.hold(episode("Show S01E01.mkv"), season)
    new = await rig.hold(episode("[G] Show - 01v2.mkv"), season)
    if sees_the_disk(rig):
        rig.lose(season, "[G] Show - 01v2.mkv")

    with pytest.raises(DownloaderRefused):
        await qb.retire_file(TrackedTorrent(old, season), FileIdentity(season, "Show S01E01.mkv", old), "delete",
                             FileIdentity(season, "[G] Show - 01v2.mkv", new))

    assert rig.disk(season)["Show S01E01.mkv"] == old


# A file somebody deletes on the disk


async def test_a_file_deleted_on_the_disk_is_gone_although_its_torrent_says_whole(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    pack = await rig.hold([("01.mkv", os.urandom(20000)), ("02.mkv", os.urandom(20000))], season, root="Pack")
    rig.lose(season, "01.mkv")

    held = (await qb.held([pack]))[pack]
    listed = {f.name: f.presence for f in await qb.list_folder(season)}

    assert held.complete
    if sees_the_disk(rig):
        assert [f.presence for f in held.files] == [Presence.GONE, Presence.THERE]
        assert listed == {"02.mkv": Presence.THERE}
        assert await qb.torrents_rename_file(as_info(pack), "01.mkv", "Show S01E01.mkv") is RenameOutcome.ERROR
    else:
        assert [f.presence for f in held.files] == [Presence.UNSEEN] * 2
        assert listed == dict.fromkeys(("01.mkv", "02.mkv"), Presence.UNSEEN)


async def test_the_last_file_of_a_folder_deleted_with_it_is_gone(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    info_hash = await rig.hold(episode(), season)
    rig.lose(season, "[G] Show - 01.mkv")

    [file] = (await qb.held([info_hash]))[info_hash].files

    assert file.presence is (Presence.GONE if sees_the_disk(rig) else Presence.UNSEEN)


async def test_a_file_just_renamed_is_never_taken_for_gone(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    info_hash = await rig.hold(episode(), season)
    for number in range(4):
        [now] = (await qb.held([info_hash]))[info_hash].files
        # As a rename whose answer was lost: nobody waited for it to land.
        rig.client.torrents_rename_file(torrent_hash=info_hash, old_path=now.name, new_path=f"{number}.mkv")
        with patch("module.services.downloader.qbittorrent._last_rename", time.monotonic()):
            [file] = (await qb.held([info_hash]))[info_hash].files
        assert file.presence is (Presence.THERE if sees_the_disk(rig) else Presence.UNSEEN)
        await asyncio.sleep(0.5)


async def test_the_name_of_a_file_that_is_gone_is_free_for_another_release(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    old = await rig.hold(episode("Show S01E01.mkv"), season)
    new = await rig.hold(episode("[G] Show - 01v2.mkv"), season)
    rig.lose(season, "Show S01E01.mkv")

    outcome = await qb.torrents_rename_file(as_info(new), "[G] Show - 01v2.mkv", "Show S01E01.mkv")

    if not sees_the_disk(rig):
        assert outcome is RenameOutcome.CONFLICT
        return
    assert outcome is RenameOutcome.OK
    assert rig.disk(season) == {"Show S01E01.mkv": new}
    # The old torrent has another name for it, or it would delete the new file.
    assert await delete(qb, old) == Deleted()
    assert rig.disk(season) == {"Show S01E01.mkv": new}


async def test_it_is_free_for_another_file_of_the_same_torrent(rig, qb):
    if not sees_the_disk(rig):
        pytest.skip("qBittorrent 4 cannot list a folder")
    season = f"{rig.base}/Show/Season 1"
    pack = await rig.hold([("01.mkv", os.urandom(20000)), ("02.mkv", os.urandom(20000))], season, root="Pack")
    rig.lose(season, "02.mkv")

    assert await qb.torrents_rename_file(as_info(pack), "01.mkv", "02.mkv") is RenameOutcome.OK

    assert rig.disk(season) == {"02.mkv": pack}


async def test_a_move_into_a_folder_where_a_file_of_that_name_is_gone_lands(rig, qb):
    if not sees_the_disk(rig):
        pytest.skip("qBittorrent 4 cannot list a folder")
    old, new = f"{rig.base}/Show/Season 1", f"{rig.base}/New Show/Season 1"
    lost = await rig.hold(episode("Show S01E01.mkv"), new)
    moved = await rig.hold(episode("Show S01E01.mkv"), old)
    rig.lose(new, "Show S01E01.mkv")

    assert await qb.move_torrent([moved], new) is True

    await landed(qb, moved, new)
    assert rig.disk(new) == {"Show S01E01.mkv": moved}
    assert [f.name for f in (await qb.held([lost]))[lost].files] != ["Show S01E01.mkv"]


async def test_a_torrent_whose_file_is_gone_moves_and_stays_gone(rig, qb):
    old, new = f"{rig.base}/Show/Season 1", f"{rig.base}/New Show/Season 1"
    info_hash = await rig.hold(episode("Show S01E01.mkv"), old)
    rig.lose(old, "Show S01E01.mkv")

    assert await qb.move_torrent([info_hash], new) is True

    held = await landed(qb, info_hash, new)
    assert held.complete
    assert [f.presence for f in held.files] == [Presence.GONE if sees_the_disk(rig) else Presence.UNSEEN]
    assert rig.disk(new) == {}


async def test_the_next_file_of_that_name_outlives_a_retired_one_that_was_gone(rig, qb):
    """Up to 5.1 a delete takes what has the name a moment later."""
    for number in range(3):
        season = f"{rig.base}/Show {number}/Season 1"
        old = await rig.hold(episode("Show S01E01.mkv"), season)
        new = await rig.hold(episode("[G] Show - 01v2.mkv"), season)
        rig.lose(season, "Show S01E01.mkv")

        assert await retire(rig, qb, old, season, "Show S01E01.mkv") == (RetireOutcome.RETIRED, old)
        renamed = await qb.torrents_rename_file(as_info(new), "[G] Show - 01v2.mkv", "Show S01E01.mkv")

        assert renamed is RenameOutcome.OK
        assert rig.disk(season) == {"Show S01E01.mkv": new}


async def test_a_release_whose_video_is_gone_is_retired_with_what_is_left_of_it(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    old = await rig.hold(with_subtitles(), season, root="Pack")
    rig.lose(season, "Show S01E01.mkv")

    assert await retire(rig, qb, old, season, "Show S01E01.mkv", 20000) == (RetireOutcome.RETIRED, old)

    assert rig.disk(season) == {} and await qb.held_hashes([old]) == set()


async def test_the_next_file_of_that_name_outlives_the_retired_one(rig, qb):
    for number in range(3):
        season = f"{rig.base}/Show {number}/Season 1"
        old = await rig.hold(episode("Show S01E01.mkv"), season)
        new = await rig.hold(episode("[G] Show - 01v2.mkv"), season)

        await retire(rig, qb, old, season, "Show S01E01.mkv")
        renamed = await qb.torrents_rename_file(as_info(new), "[G] Show - 01v2.mkv", "Show S01E01.mkv")

        assert renamed is RenameOutcome.OK
        assert rig.disk(season) == {"Show S01E01.mkv": new}


async def test_a_file_deleted_right_after_its_rename_leaves_nothing(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    info_hash = await rig.hold(episode(), season)
    await qb.torrents_rename_file(as_info(info_hash), "[G] Show - 01.mkv", "Show S01E01.mkv")

    assert await delete(qb, info_hash) == Deleted()

    assert rig.disk(season) == {}


async def test_a_file_in_a_subfolder_deleted_right_after_its_rename_leaves_nothing(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    info_hash = await rig.hold(
        [("Extras/[G] Show - 01.mkv", os.urandom(20000)), ("[G] Show - 02.mkv", os.urandom(20000))], season,
        root="Pack")
    await qb.torrents_rename_file(as_info(info_hash), "Extras/[G] Show - 01.mkv", "Extras/Show S01E01.mkv")

    assert await delete(qb, info_hash) == Deleted()

    assert rig.disk(season) == {}


async def test_a_file_two_torrents_name_goes_with_the_last_of_them(rig, qb):
    season, name = f"{rig.base}/Show/Season 1", "Show S01E01.mkv"
    first = await rig.hold(episode(name), season)
    second = await rig.hold(episode(name), season)

    if sees_the_disk(rig):
        assert await retire(rig, qb, first, season, name) == (RetireOutcome.REFUSED, None)
    assert await delete(qb, first) == Deleted(shared=frozenset({f"{season}/{name}"}))
    assert await qb.held_hashes([first, second]) == {second}
    assert rig.disk(season) == {name: second}

    assert await delete(qb, second) == Deleted()
    assert rig.disk(season) == {}


async def test_a_file_two_torrents_name_goes_when_both_go(rig, qb):
    season, name = f"{rig.base}/Show/Season 1", "Show S01E01.mkv"
    both = [await rig.hold(episode(name), season) for _ in range(2)]

    assert await delete(qb, *both) == Deleted()

    assert await qb.held_hashes(both) == set() and rig.disk(season) == {}


async def test_the_files_left_are_those_on_the_disk_no_torrent_has(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    await rig.hold(episode("Show S01E01.mkv"), season)
    rig.put(season, "Show S01E02.mkv")
    paths = [f"{season}/Show S01E0{n}.mkv" for n in (1, 2, 3)]

    left = await qb.files_left(paths, going=False)

    assert left == (None if rig.version.startswith("4.") else {paths[1]})


async def test_a_folder_below_the_default_one_is_read_by_its_relative_path(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    info_hash = await rig.hold(episode("Show S01E01.mkv"), season)
    rig.put(season, "Show S01E02.mkv")

    listed = await qb.list_folder(season.removeprefix("/downloads/"))

    assert {f.name: f.owner_hash for f in listed} == {
        "Show S01E01.mkv": info_hash, **({} if rig.version.startswith("4.") else {"Show S01E02.mkv": None})}


def with_subtitles() -> Files:
    return [("Show S01E01.mkv", os.urandom(20000)), ("Show S01E01.zh.ass", os.urandom(20000)),
            ("Fonts/a.ttf", os.urandom(20000))]


async def test_a_release_with_its_own_subtitles_goes_as_a_whole(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    old = await rig.hold(with_subtitles(), season, root="Pack")
    rig.put(season, "Show S01E01.en.ass")

    assert await retire(rig, qb, old, season, "Show S01E01.mkv", 20000) == (RetireOutcome.RETIRED, old)

    assert rig.disk(season) == {"Show S01E01.en.ass": FOREIGN}
    assert await qb.held_hashes([old]) == set()


async def test_the_next_releases_files_of_those_names_outlive_it(rig, qb):
    for number in range(3):
        season = f"{rig.base}/Show {number}/Season 1"
        old = await rig.hold(with_subtitles(), season, root="Pack")
        new = await rig.hold([("v2.mkv", os.urandom(20000)), ("v2.zh.ass", os.urandom(20000))], season, root="v2")

        await retire(rig, qb, old, season, "Show S01E01.mkv")
        for end in (".mkv", ".zh.ass"):
            renamed = await qb.torrents_rename_file(as_info(new), f"v2{end}", f"Show S01E01{end}")
            assert renamed is RenameOutcome.OK

        assert rig.disk(season) == {"Show S01E01.mkv": new, "Show S01E01.zh.ass": new}


@pytest.mark.parametrize("target", ["01.mkv", "01.ass"])
async def test_a_torrent_with_two_videos_is_never_retired(rig, qb, target):
    season = f"{rig.base}/Show/Season 1"
    pack = await rig.hold([(name, os.urandom(20000)) for name in ("01.mkv", "01.ass", "02.mkv")], season, root="Pack")

    assert await retire(rig, qb, pack, season, target) == (RetireOutcome.UNSUPPORTED, None)
    assert rig.disk(season) == {"01.mkv": pack, "01.ass": pack, "02.mkv": pack}


async def test_a_subtitle_alone_never_takes_its_release_along(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    old = await rig.hold(with_subtitles(), season, root="Pack")

    assert await retire(rig, qb, old, season, "Show S01E01.zh.ass") == (RetireOutcome.REFUSED, None)
    assert len(rig.disk(season)) == 3


async def test_the_same_torrent_added_right_after_its_delete_keeps_its_file(rig, qb):
    season = f"{rig.base}/Show/Season 1"
    files = episode()
    info_hash = await rig.hold(files, season)

    assert await delete(qb, info_hash) == Deleted()

    assert await rig.hold(files, season) == info_hash
    assert rig.disk(season) == {"[G] Show - 01.mkv": info_hash}


async def test_an_unknown_hash_is_not_held(rig, qb):
    assert await qb.held(["0" * 40]) == {}
    assert await qb.held_hashes(["0" * 40]) == set()


async def test_a_move_reads_as_moving_from_the_old_folder_until_it_lands():
    rig = FakeRig("5.1.4")
    rig.client.slow_moves = True
    with patch("module.services.downloader.qbittorrent.Client", return_value=rig.client):
        qb = QBittorrentDownloader("http://qb", "u", "p", False)
    info_hash = await rig.hold(episode(), "/downloads/Old")

    assert await qb.move_torrent([info_hash], "/downloads/New") is True

    moving = (await qb.held([info_hash]))[info_hash]
    assert (moving.folder, moving.moving) == ("/downloads/Old", True)
    rig.client.finish_moves()
    assert (await landed(qb, info_hash)).folder == "/downloads/New"
