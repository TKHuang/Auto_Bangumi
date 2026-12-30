"""The owner's answers to a pack: keep what plays and not this pack, replace
episodes with it, or download it again, each leaving every other episode and
pack as it was."""

from __future__ import annotations

import json
from typing import Optional

import httpx
import pytest
from fastapi import FastAPI

from module.api.middleware.auth import get_current_user
from module.api.v1 import ledger as ledger_api
from module.conf import settings
from module.database.engine import get_db_session
from module.domain.ledger_states import AttemptState, Placement, Seen
from module.domain.models.ledger import DownloadAttempt
from module.repositories.torrent import TorrentRepository
from module.scheduler.jobs import rss_refresh
from module.services import torrent_status
from module.services.bangumi_download import redownload_torrent
from module.services.downloader.cloud_drive import DriveError
from module.services.pack_actions import PackItem
from module.services.pack_view import PackAction
from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.ledger_ops_helpers import MKV
from tests.pack_helpers import NAME, SIZES, Packs, episode_file
from tests.test_ledger.test_u5a_api import _Checked
from tests.tidy_helpers import SEASON

VERSIONS = f"{SEASON}/.versions"


@pytest.fixture
async def ow(tmp_path):
    async with ledger_session(tmp_path / "packs.db") as session:
        yield Packs(session)


@pytest.fixture
def woken(monkeypatch) -> list[int]:
    sent: list[int] = []
    monkeypatch.setattr(rss_refresh, "wake_inbox_dispatch", sent.extend)
    return sent


async def _stopped_short(ow, **kwargs):
    """Four old episodes and a pack of which PikPak gave one hash-named file."""
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.partial(torrent, **kwargs)
    return torrent, attempt_id


async def _root(ow, attempt_id: int):
    attempt = await ow.attempt(attempt_id)
    return ow.drive.nodes[attempt.root_file_id]


async def _waiting_to_send(ow) -> list[int]:
    found = await TorrentRepository(ow.session).get_downloadable()
    await ow.session.commit()
    return [t.id for t in found]


async def test_drop_trashes_the_download_and_excludes_the_pack(ow):
    torrent, attempt_id = await _stopped_short(ow)
    assert await ow.card() == (4, 4)

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.trashed) == ("done", 1)
    assert (await _root(ow, attempt_id)).trashed
    assert (await ow.attempt(attempt_id)).state is AttemptState.ABANDONED
    assert await ow.excluded(torrent.id)
    assert await _waiting_to_send(ow) == []
    assert await ow.card() == (4, 4)
    assert (await ow.the_pack()).status == "unwanted"


async def test_a_trash_that_does_not_read_back_changes_nothing_and_can_be_asked_again(ow):
    torrent, attempt_id = await _stopped_short(ow)
    ow.drive.fail_next_write("refuse")

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.code) == ("waiting", "trash_unconfirmed")
    assert not (await _root(ow, attempt_id)).trashed
    assert (await ow.attempt(attempt_id)).state is AttemptState.INVENTORYING
    assert not await ow.excluded(torrent.id)

    again = await ow.one("drop", await ow.the_pack())
    assert again.result.value == "done"
    assert await ow.excluded(torrent.id)
    assert (await _root(ow, attempt_id)).trashed


async def test_a_folder_not_proven_to_be_this_download_is_left_and_said(ow):
    torrent, attempt_id = await _stopped_short(ow)
    attempt = await ow.attempt(attempt_id)
    ow.drive.nodes[attempt.inbox_folder_id].name = "mine"

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.code) == ("needs_owner", "files_left")
    assert await ow.excluded(torrent.id)
    assert "renamed" in reply.detail
    assert not (await _root(ow, attempt_id)).trashed


async def test_drop_without_trash_keeps_the_files(ow):
    torrent, attempt_id = await _stopped_short(ow)

    reply = await ow.one("drop", await ow.the_pack(), trash=False)

    assert reply.result.value == "done"
    assert await ow.excluded(torrent.id)
    assert not (await _root(ow, attempt_id)).trashed


async def test_drop_of_a_complete_pack_trashes_its_videos_and_leaves_what_plays(ow):
    old = await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.full(torrent)

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.trashed) == ("done", 4)
    assert await ow.excluded(torrent.id)
    assert all(Placement(f.placement) is Placement.TRASH for f in await ow.ledger(attempt_id))
    assert all(not ow.drive.nodes[e.file_id].trashed for e in old.values())
    assert await ow.card() == (4, 4)


async def test_a_dropped_pack_kept_in_the_inbox_is_wanted_again_once_a_version_is_taken(ow):
    await ow.old_season()
    torrent = await ow.pack()
    await ow.full(torrent)
    await ow.one("drop", await ow.the_pack(), trash=False)
    assert await ow.excluded(torrent.id)
    slot = await ow.slot("E01")
    (member,) = [m for m in await ow.members() if m.slot_id == slot.id and m.torrent_id == torrent.id]
    # the old episode 1 is bound first, as the version shelf does before a replace
    await ow.run(ow.tidy.legacy, "audit", slot.id)
    view = next(e for e in (await ow.the_pack()).episodes if e.number == 1)
    bound = await ow.run(ow.tidy.legacy, "confirm", slot.id, view.bind["member_id"], view.bind["file_id"],
                         view.bind["fingerprint"], (await ow.slot("E01")).version)
    assert bound.result.value == "done"

    replaced = await ow.op("replace", slot.id, member.id, None)

    assert replaced.result.value == "done"
    assert not await ow.excluded(torrent.id)
    assert await ow.card() == (4, 4)


async def test_a_pack_that_filled_missing_episodes_is_not_excluded_when_dropped(ow):
    await ow.old_season((1, 2))
    torrent = await ow.pack()
    await ow.full(torrent)

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.trashed) == ("done", 2)
    assert not await ow.excluded(torrent.id)
    assert await ow.card() == (4, 4)
    assert await ow.packs() == []


async def test_replace_of_picked_episodes_binds_their_old_files_and_trashes_the_rest(ow):
    old = await ow.old_season()
    torrent = await ow.pack()
    await ow.full(torrent)
    pack = await ow.the_pack()

    reply = await ow.one("replace", pack, episodes=ow.picks(pack, (1, 3)))

    assert (reply.result.value, reply.trashed) == ("done", 2)
    assert {ow.drive.path_of(old[n].file_id) for n in (1, 3)} == {
        f"{VERSIONS}/Show S01E01 - Previous.mkv", f"{VERSIONS}/Show S01E03 - Previous.mkv"}
    assert [ow.drive.path_of(old[n].file_id) for n in (2, 4)] == [
        f"{SEASON}/Show S01E02.mkv", f"{SEASON}/Show S01E04.mkv"]
    assert sorted(ow.names(SEASON)) == [
        ".versions", "Show S01E01.mkv", "Show S01E02.mkv", "Show S01E03.mkv", "Show S01E04.mkv"]
    assert await ow.packs() == []
    assert not await ow.excluded(torrent.id)
    assert await ow.card() == (4, 4)


async def test_an_old_file_that_changed_stops_only_its_episode(ow):
    old = await ow.old_season()
    torrent = await ow.pack()
    await ow.full(torrent)
    pack = await ow.the_pack()
    picks = ow.picks(pack, (1, 2, 3, 4))
    ow.drive.nodes[old[1].file_id].name = "Show S01E01 mine.mkv"

    reply = await ow.one("replace", pack, episodes=picks)

    assert (reply.result.value, reply.code) == ("needs_owner", "partial")
    stopped = [d for d in reply.followups if d["result"] != "done"]
    assert [d["slot_id"] for d in stopped] == [(await ow.slot("E01")).id]
    assert ow.drive.path_of(old[1].file_id) == f"{SEASON}/Show S01E01 mine.mkv"
    assert ow.drive.path_of(old[2].file_id) == f"{VERSIONS}/Show S01E02 - Previous.mkv"
    left = await ow.the_pack()
    assert [(e.number, e.state) for e in left.episodes] == [
        (1, "waiting"), (2, "official"), (3, "official"), (4, "official")]


async def test_an_unbound_episode_sent_without_its_file_is_skipped_and_keeps_its_video(ow):
    old = await ow.old_season()
    torrent = await ow.pack()
    await ow.full(torrent)
    pack = await ow.the_pack()

    reply = await ow.one("replace", pack, episodes=ow.picks(pack, (1,), bind=False))

    assert [d["code"] for d in reply.followups if d["action"] == "replace"] == ["not_bound"]
    assert ow.drive.path_of(old[1].file_id) == f"{SEASON}/Show S01E01.mkv"
    assert [(e.number, e.state) for e in (await ow.the_pack()).episodes][0] == (1, "waiting")


async def test_redownload_gives_up_the_old_download_and_queues_the_pack_once(ow, woken):
    torrent, attempt_id = await _stopped_short(ow)
    pack = await ow.the_pack()

    reply = await ow.one("redownload", pack)

    assert (reply.result.value, woken) == ("done", [torrent.id])
    assert (await ow.attempt(attempt_id)).state is AttemptState.ABANDONED
    assert await _waiting_to_send(ow) == [torrent.id]
    queued = await ow.the_pack()
    # Nothing of the download given up shows as the queued one's.
    assert (queued.status, queued.received, queued.received_files) == ("downloading", 0, [])
    assert not any(e.received or e.guessed for e in queued.episodes)
    again = await ow.one("redownload", pack)
    assert (again.result.value, again.code) == ("done", "already_queued")
    assert await _waiting_to_send(ow) == [torrent.id]

    second = await ow.full(torrent)
    found = await ow.the_pack()
    assert (found.status, found.attempt.id, len(found.history)) == ("waiting", second, 2)
    assert [h["received"] for h in found.history] == [1, 4]


async def test_a_redownload_whose_send_is_refused_can_be_pressed_again(ow, woken):
    torrent, first = await _stopped_short(ow)
    await ow.one("redownload", await ow.the_pack())

    def refuse_submit(name, call):
        if name == "submit":
            ow.drive.on_call = None
            ow.drive.fail_next_write("rejected")

    async def still_wanted():
        return True

    ow.drive.on_call = refuse_submit
    second = await ow.call("submit", torrent.id, owner_wants=still_wanted)
    assert (await ow.attempt(second)).state is AttemptState.FAILED
    failed = await ow.the_pack()
    assert (failed.status, failed.attempt.id, failed.received) == ("incomplete", second, 0)

    reply = await ow.one("redownload", failed)

    assert reply.result.value == "done"
    assert (await ow.attempt(second)).state is AttemptState.ABANDONED
    assert (await ow.attempt(first)).state is AttemptState.ABANDONED
    assert await _waiting_to_send(ow) == [torrent.id]
    third = await ow.full(torrent)
    found = await ow.the_pack()
    assert (found.status, found.attempt.id, len(found.history)) == ("waiting", third, 3)


async def test_redownload_of_an_unwanted_pack_lifts_the_exclusion(ow, woken):
    torrent, _ = await _stopped_short(ow)
    await ow.one("drop", await ow.the_pack())

    reply = await ow.one("redownload", await ow.the_pack())

    assert (reply.result.value, woken) == ("done", [torrent.id])
    assert not await ow.excluded(torrent.id)
    assert await _waiting_to_send(ow) == [torrent.id]


async def test_redownload_after_dropping_a_pack_that_had_arrived_queues_it(ow, woken):
    await ow.old_season()
    torrent = await ow.pack()
    await ow.full(torrent)
    await ow.one("drop", await ow.the_pack())
    assert await ow.excluded(torrent.id)

    reply = await ow.one("redownload", await ow.the_pack())

    assert reply.result.value == "done"
    assert not await ow.excluded(torrent.id)
    assert await _waiting_to_send(ow) == [torrent.id]


@pytest.mark.parametrize("emptied", [False, True])
async def test_the_folder_of_a_download_that_still_runs_is_left(ow, woken, emptied):
    torrent, first = await _stopped_short(ow)
    task_id = (await ow.attempt(first)).pikpak_task_id
    task = ow.drive.tasks[task_id]
    await ow.one("redownload", await ow.the_pack())
    await ow.partial(torrent)
    task.phase = "running"
    ow.drive.tasks[task_id] = task
    folder = (await ow.attempt(first)).inbox_folder_id
    held = [e.file_id for _, e in (await ow.drive.walk(folder)).files()]
    assert held
    if emptied:  # nothing in it yet, but the task may write
        for file_id in held:
            await ow.drive.trash(file_id)
        held = []

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.code) == ("needs_owner", "files_left")
    assert f"a/{first}: its task still runs" in reply.detail
    assert [e.file_id for _, e in (await ow.drive.walk(folder)).files()] == held


async def test_a_redownload_its_rule_refuses_changes_nothing(ow, woken):
    torrent, attempt_id = await _stopped_short(ow)
    torrent_id = torrent.id
    rule = await ow.rule()
    rule.filter = "HEVC"
    await ow.session.commit()

    reply = await ow.one("redownload", await ow.the_pack())

    assert (reply.result.value, reply.code, woken) == ("refused", "filtered", [])
    assert (await ow.attempt(attempt_id)).state is AttemptState.INVENTORYING
    assert await _waiting_to_send(ow) == []

    rule = await ow.rule()
    rule.filter = ""
    await ow.session.commit()
    again = await ow.one("redownload", await ow.the_pack())
    assert again.result.value == "done"
    assert await _waiting_to_send(ow) == [torrent_id]


async def test_one_request_answers_each_pack_on_its_own(ow, woken):
    torrent, _ = await _stopped_short(ow)
    other = await ow.another_pack("[B] Show [01-02][AVC]", {"[B] Show - 01.mkv": 50, "[B] Show - 02.mkv": 60})
    await ow.partial(other, {other.hash: (50, MKV)})
    packs = {p.torrent.id: p for p in await ow.packs()}
    stale = PackItem(torrent.id, packs[torrent.id].attempt.id - 100, PackAction.DROP)

    first, second = await ow.decide(stale, PackItem(other.id, packs[other.id].attempt.id, PackAction.DROP))

    assert (first.result.value, first.code) == ("conflict", "changed")
    assert second.result.value == "done"
    assert not await ow.excluded(torrent.id)
    assert await ow.excluded(other.id)


async def test_the_page_reads_the_pack_and_sends_its_answer_back(ow, monkeypatch):
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)
    monkeypatch.setattr(ledger_api, "_drive", lambda: ow.drive)
    torrent, _ = await _stopped_short(ow)
    app = FastAPI()
    app.include_router(ledger_api.router, prefix="/api/v1")
    app.add_middleware(_Checked)

    async def user():
        return "owner"

    async def db():
        yield ow.session

    app.dependency_overrides[get_current_user] = user
    app.dependency_overrides[get_db_session] = db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ab") as api:
        (shown,) = (await api.get("/api/v1/ledger/versions")).json()["collections"]
        assert (shown["status"], shown["received"], shown["promised"], len(shown["inbox"])) == (
            "incomplete", 1, 4, 1)
        item = {"kind": "pack", "id": shown["torrent_id"], "attempt_id": shown["attempt_id"], "action": "pack_drop",
                "files": [f["id"] for f in shown["inbox"]]}
        answer = await api.post("/api/v1/ledger/answers", json={"items": [item]})
        assert answer.status_code == 200
        (result,) = answer.json()["results"]
        assert (result["action"], result["result"], result["trashed"]) == ("pack_drop", "done", 1)
        assert await ow.excluded(torrent.id)
        (listed,) = (await api.get("/api/v1/ledger/versions")).json()["collections"]
        assert listed["status"] == "unwanted" and listed["excluded_at"]


async def test_a_pack_still_downloading_is_not_dropped(ow):
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.partial(torrent)
    attempt = await ow.attempt(attempt_id)
    ow.drive.start_task(attempt.pikpak_task_id)

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.code) == ("refused", "still_downloading")
    assert not (await _root(ow, attempt_id)).trashed


# What a download folder holds that the download cannot prove


async def _named_short(ow):
    """Four old episodes and a pack of which PikPak gave episode 2, named."""
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.partial(torrent, ow.arrived((2,)), root_name=torrent.name)
    (recorded,) = await ow.ledger(attempt_id)
    return torrent, attempt_id, recorded


async def test_a_file_in_the_download_folder_that_is_not_the_download_is_kept(ow):
    torrent, attempt_id, recorded = await _named_short(ow)
    root_id = (await ow.attempt(attempt_id)).root_file_id
    mine = ow.drive.put_file(root_id, "my-episode.mkv", 7781, MKV)
    pack = await ow.the_pack()
    assert len(pack.inbox) == 1  # what the drop would trash

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "files_left", 1)
    assert "my-episode.mkv" in reply.detail
    assert not ow.drive.nodes[mine].trashed and not ow.drive.nodes[root_id].trashed
    assert ow.drive.nodes[recorded.file_id].trashed
    assert [Placement(f.placement) for f in await ow.ledger(attempt_id)] == [Placement.GONE]
    assert await ow.excluded(torrent.id)
    assert (await ow.the_pack()).inbox == []


@pytest.mark.parametrize("name, size", [("Show.torrent", 24_000), (None, 7)])
async def test_a_lone_download_file_the_manifest_cannot_prove_is_kept(ow, name, size):
    """Neither a .torrent PikPak saved for the download nor a hash-named file
    of a size no entry has."""
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.partial(torrent, {name or torrent.hash: (size, MKV)})

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "files_left", 0)
    assert not (await _root(ow, attempt_id)).trashed
    assert await ow.excluded(torrent.id)


async def test_a_hash_named_file_two_entries_could_be_is_kept(ow):
    files = {"[B] Show - 01.mkv": 50, "[B] Show - 02.mkv": 50}
    torrent = await ow.torrent("[B] Show [01-02][AVC]", files, group="B")
    attempt_id = await ow.partial(torrent, {torrent.hash: (50, MKV)})

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.code, reply.trashed) == ("files_left", 0)
    assert not (await _root(ow, attempt_id)).trashed


# Files the ledger recorded that a listing leaves out


@pytest.mark.parametrize("unreadable", [False, True])
async def test_a_recorded_file_the_listing_leaves_out_stops_the_drop(ow, unreadable):
    torrent, attempt_id, recorded = await _named_short(ow)
    ow.drive.omit(recorded.file_id)
    if unreadable:
        ow.drive.blind(recorded.file_id)
    writes = len(ow.drive.write_calls)

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.code) == ("waiting", "file_unlisted")
    assert len(ow.drive.write_calls) == writes and not await ow.excluded(torrent.id)
    assert (await ow.attempt(attempt_id)).state is AttemptState.INVENTORYING

    ow.drive.unomit(recorded.file_id)
    again = await ow.one("drop", await ow.the_pack())
    assert (again.result.value, again.trashed) == ("done", 1)
    assert ow.drive.nodes[recorded.file_id].trashed or (await _root(ow, attempt_id)).trashed


@pytest.mark.parametrize("how", ["deleted", "moved"])
async def test_a_recorded_file_no_longer_in_the_download_lets_the_drop_finish(ow, how):
    torrent, attempt_id, recorded = await _named_short(ow)
    if how == "deleted":
        ow.drive.vanish(recorded.file_id)
    else:
        await ow.drive.move(recorded.file_id, ow.make("Elsewhere"))

    reply = await ow.one("drop", await ow.the_pack())

    assert reply.result.value == "done"
    assert await ow.excluded(torrent.id)
    assert [Placement(f.placement) for f in await ow.ledger(attempt_id)] == [Placement.GONE]
    if how == "moved":
        assert not ow.drive.nodes[recorded.file_id].trashed


# Known files a listing leaves out may still be there


async def _hash_named_short(ow, *, in_folder: bool):
    """Four old episodes and a pack of which PikPak gave one hash-named file,
    as the task's root or in the task's folder. The ledger records neither."""
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.partial(torrent, root_name=torrent.name if in_folder else None)
    (file_id,) = [n.file_id for n in ow.drive.nodes.values() if n.name == torrent.hash and not n.is_folder]
    assert await ow.ledger(attempt_id) == []
    return torrent, attempt_id, file_id


async def _dropped_nothing(ow, torrent, attempt_id: int, reply, writes: int) -> None:
    assert (reply.result.value, reply.code, reply.trashed) == ("waiting", "file_unlisted", 0)
    assert len(ow.drive.write_calls) == writes
    assert not await ow.excluded(torrent.id)
    assert (await ow.attempt(attempt_id)).state is AttemptState.INVENTORYING


@pytest.mark.parametrize("in_folder", [False, True])
@pytest.mark.parametrize("inventoried", [False, True])
async def test_a_hash_named_file_the_listing_leaves_out_stops_the_drop(ow, in_folder, inventoried):
    torrent, attempt_id, file_id = await _hash_named_short(ow, in_folder=in_folder)
    ow.drive.omit(file_id)
    if inventoried:  # a later inventory listed the folder without it too
        await ow.run(ow.actions().attempts, "recheck", attempt_id)
    writes = len(ow.drive.write_calls)

    reply = await ow.one("drop", await ow.the_pack())

    await _dropped_nothing(ow, torrent, attempt_id, reply, writes)
    ow.drive.unomit(file_id)
    again = await ow.one("drop", await ow.the_pack())
    assert (again.result.value, again.trashed) == ("done", 1)
    assert (await ow.drive.stat(file_id)).seen is Seen.TRASHED


@pytest.mark.parametrize("how", ["trashed", "deleted", "moved"])
async def test_a_hash_named_file_the_owner_took_lets_the_drop_finish(ow, how):
    torrent, _, file_id = await _hash_named_short(ow, in_folder=True)
    if how == "trashed":
        await ow.drive.trash(file_id)
    elif how == "deleted":
        ow.drive.vanish(file_id)
    else:
        await ow.drive.move(file_id, ow.make("Elsewhere"))

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.trashed) == ("done", 1 if how == "trashed" else 0)
    assert await ow.excluded(torrent.id)
    if how == "moved":
        assert (await ow.drive.stat(file_id)).seen is Seen.LIVE


async def test_a_download_root_no_listing_ever_showed_stops_the_drop(ow):
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.call("submit", torrent.id)
    await ow.sent(torrent.id)
    root = ow.drive.finish_task((await ow.attempt(attempt_id)).pikpak_task_id, {torrent.hash: (SIZES[3], MKV)})
    ow.drive.omit(root)
    for _ in range(4):
        assert await ow.call("advance", attempt_id) is AttemptState.INVENTORYING
        ow.clock.tick(hours=1)
    writes = len(ow.drive.write_calls)

    reply = await ow.one("drop", await ow.the_pack())

    await _dropped_nothing(ow, torrent, attempt_id, reply, writes)


async def test_a_file_no_listing_shows_never_goes_with_the_folder(ow):
    """The owner's file is in the download's folder, and every listing that
    calls itself complete leaves it out."""
    _, attempt_id, recorded = await _named_short(ow)
    mine = ow.drive.put_file((await ow.attempt(attempt_id)).root_file_id, "my-episode.mkv", 7781, MKV)
    ow.drive.omit(mine)

    reply = await ow.one("drop", await ow.the_pack())

    assert reply.trashed == 1
    assert (await ow.drive.stat(recorded.file_id)).seen is Seen.TRASHED
    assert (await ow.drive.stat(mine)).seen is Seen.LIVE


async def test_an_owners_file_seen_once_and_then_left_out_stops_the_drop(ow):
    torrent, attempt_id, _ = await _named_short(ow)
    mine = ow.drive.put_file((await ow.attempt(attempt_id)).root_file_id, "my-episode.mkv", 7781, MKV)
    await ow.run(ow.actions().attempts, "recheck", attempt_id)
    ow.drive.omit(mine)
    writes = len(ow.drive.write_calls)

    reply = await ow.one("drop", await ow.the_pack())

    await _dropped_nothing(ow, torrent, attempt_id, reply, writes)
    ow.drive.unomit(mine)
    again = await ow.one("drop", await ow.the_pack())
    assert (again.result.value, again.code, again.trashed) == ("needs_owner", "files_left", 1)
    assert "my-episode.mkv" in again.detail
    assert (await ow.drive.stat(mine)).seen is Seen.LIVE


async def test_the_folder_cleanup_keeps_a_kept_file_its_listings_leave_out(ow):
    _, attempt_id, _ = await _named_short(ow)
    mine = ow.drive.put_file((await ow.attempt(attempt_id)).root_file_id, "my-episode.mkv", 7781, MKV)
    await ow.run(ow.actions().attempts, "recheck", attempt_id)
    assert (await ow.one("drop", await ow.the_pack())).code == "files_left"
    ow.drive.omit(mine)

    for _ in range(4):
        await ow.call("clean_inbox_folders")
        ow.clock.tick(hours=25)

    assert (await ow.drive.stat(mine)).seen is Seen.LIVE


async def test_a_task_the_list_leaves_out_may_still_write(ow):
    torrent, attempt_id, _ = await _named_short(ow)
    task_id = (await ow.attempt(attempt_id)).pikpak_task_id
    ow.drive.start_task(task_id)  # PikPak took it up again
    await ow.run(ow.actions().attempts, "recheck", attempt_id)
    ow.drive.tasks.pop(task_id)
    writes = len(ow.drive.write_calls)

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.code) == ("waiting", "task_unlisted")
    assert len(ow.drive.write_calls) == writes and not await ow.excluded(torrent.id)
    ow.clock.tick(hours=1)  # missing for longer than the list lags
    again = await ow.one("drop", await ow.the_pack())
    assert (again.result.value, again.trashed) == ("done", 1)


async def test_dropping_a_pack_and_keeping_its_files_waits_on_no_read(ow):
    torrent, attempt_id, file_id = await _hash_named_short(ow, in_folder=True)
    ow.drive.start_task((await ow.attempt(attempt_id)).pikpak_task_id)
    await ow.run(ow.actions().attempts, "recheck", attempt_id)
    ow.drive.tasks.clear()
    ow.drive.omit(file_id)

    reply = await ow.one("drop", await ow.the_pack(), trash=False)

    assert (reply.result.value, reply.trashed) == ("done", 0)
    assert await ow.excluded(torrent.id)
    assert (await ow.drive.stat(file_id)).seen is Seen.LIVE


async def test_a_file_seen_before_its_download_failed_is_still_counted_and_trashed(ow):
    _, attempt_id, file_id = await _hash_named_short(ow, in_folder=True)
    ow.drive.fail_task((await ow.attempt(attempt_id)).pikpak_task_id)
    await ow.run(ow.actions().attempts, "recheck", attempt_id)
    assert (await ow.attempt(attempt_id)).state is AttemptState.FAILED
    pack = await ow.the_pack()
    assert [f.file_id for f in pack.inbox] == [file_id]

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.trashed) == ("done", 1)
    assert (await ow.drive.stat(file_id)).seen is Seen.TRASHED


async def test_a_task_that_ended_and_left_the_list_stops_nothing(ow):
    _, attempt_id, _ = await _named_short(ow)
    ow.drive.tasks.pop((await ow.attempt(attempt_id)).pikpak_task_id)

    reply = await ow.one("drop", await ow.the_pack())

    assert (reply.result.value, reply.trashed) == ("done", 1)


# A replace trashes what its confirmation counted


async def test_replacing_one_episode_leaves_what_an_earlier_download_kept(ow, woken):
    await ow.old_season()
    torrent = await ow.pack()
    first = await ow.full(torrent)
    await ow.one("drop", await ow.the_pack(), trash=False)
    await ow.one("redownload", await ow.the_pack())
    second = await ow.full(torrent)
    pack = await ow.the_pack()

    reply = await ow.one("replace", pack, episodes=ow.picks(pack, (1,)))

    assert (reply.result.value, reply.trashed) == ("done", 3)
    assert [Placement(f.placement).value for f in await ow.ledger(first)] == ["inbox"] * 4
    assert [Placement(f.placement).value for f in await ow.ledger(second)] == ["official"] + ["trash"] * 3


def _numbers(files) -> tuple[int, int]:
    return len(files), sum(f.size for f in files)


async def _trashed(ow, *attempt_ids: int) -> tuple[int, int]:
    """Of these downloads, the files the ledger put in the trash and the
    cloud shows there: how many, and their bytes."""
    found = [f for a in attempt_ids for f in await ow.ledger(a) if Placement(f.placement) is Placement.TRASH]
    for f in found:
        assert (await ow.drive.stat(f.file_id)).seen is Seen.TRASHED
    return _numbers(found)


async def _two_cuts(ow):
    """Old E01 and E02, and a whole pack with one cut of E01 and two of E02,
    each with its subtitle."""
    await ow.old_season((1, 2))
    files = {"[V] Show - 01.mkv": 500, "[V] Show - 01.ass": 5, "[V] Show - 02 [TV].mkv": 600,
             "[V] Show - 02 [TV].ass": 6, "[V] Show - 02 [Uncensored].mkv": 550, "[V] Show - 02 [Uncensored].ass": 7}
    torrent = await ow.torrent("[V] Show [01-02]", files, group="V")
    attempt_id = await ow.complete(
        torrent, {p: (s, MKV if p.endswith("mkv") else "text/x-ssa") for p, s in files.items()}, root_name=torrent.name)
    await ow.sent(torrent.id)
    await ow.tidy_attempt(attempt_id)
    return attempt_id


async def test_a_replace_counts_and_trashes_every_cut_and_subtitle_it_leaves_unused(ow):
    attempt_id = await _two_cuts(ow)
    pack = await ow.the_pack()
    picks = ow.picks(pack, (1,))
    counted = [f for f in pack.inbox if f.id in ow.confirmed(pack, "replace", picks)]
    assert _numbers(counted) == (4, 600 + 6 + 550 + 7)

    reply = await ow.one("replace", pack, episodes=picks)

    assert (reply.result.value, reply.trashed) == ("done", 4)
    assert await _trashed(ow, attempt_id) == _numbers(counted)


async def test_the_page_shows_the_size_of_the_cut_a_replace_takes(ow):
    await _two_cuts(ow)

    episodes = {e.number: e for e in (await ow.the_pack()).episodes}

    assert (episodes[1].pack["size"], episodes[2].pack["size"]) == (500, 550)


async def test_a_drop_of_a_whole_pack_trashes_the_files_the_page_counts(ow):
    attempt_id = await _two_cuts(ow)
    pack = await ow.the_pack()
    assert _numbers(pack.inbox) == (6, 500 + 5 + 600 + 6 + 550 + 7)

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.trashed) == ("done", 6)
    assert await _trashed(ow, attempt_id) == _numbers(pack.inbox)


async def test_a_drop_after_two_downloads_trashes_the_files_the_page_counts(ow, woken):
    await ow.old_season()
    torrent = await ow.pack()
    first = await ow.full(torrent)
    await ow.one("drop", await ow.the_pack(), trash=False)
    await ow.one("redownload", await ow.the_pack())
    second = await ow.full(torrent)
    pack = await ow.the_pack()
    assert _numbers(pack.inbox) == (8, 2 * sum(SIZES.values()))

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.trashed) == ("done", 8)
    assert await _trashed(ow, first, second) == _numbers(pack.inbox)


async def test_only_the_files_the_confirmation_counted_are_trashed(ow):
    """The page was read before one more file of the pack arrived."""
    torrent, attempt_id, recorded = await _named_short(ow)
    pack = await ow.the_pack()
    late = ow.drive.put_file((await ow.attempt(attempt_id)).root_file_id, episode_file(3), SIZES[3], MKV)

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "files_left", 1)
    assert episode_file(3) in reply.detail
    assert (await ow.drive.stat(recorded.file_id)).seen is Seen.TRASHED
    assert (await ow.drive.stat(late)).seen is Seen.LIVE


async def test_an_answer_that_names_no_files_trashes_none(ow):
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.full(torrent)
    pack = await ow.the_pack()

    (reply,) = await ow.decide(PackItem(torrent.id, pack.attempt.id, PackAction.REPLACE,
                                        episodes=tuple(ow.picks(pack, (1,)))))

    assert (reply.result.value, reply.trashed) == ("done", 0)
    assert await _trashed(ow, attempt_id) == (0, 0)
    assert await ow.packs() == []


SRT = "application/x-subrip"


async def _arrives(ow, torrent, files) -> int:
    attempt_id = await ow.complete(torrent, files, root_name=torrent.name)
    await ow.sent(torrent.id)
    await ow.tidy_attempt(attempt_id)
    return attempt_id


async def _filled_then_downloaded_again(ow, *, dropped_first: bool = False, subtitles: bool = False):
    """Old E01 and E02, a whole pack that filled E03 and E04, and the same
    pack downloaded again from the Torrents list, whole too."""
    await ow.old_season((1, 2))
    files = ow.arrived((1, 2, 3, 4))
    if subtitles:
        files |= {episode_file(n).replace(".mkv", ".eng.srt"): (20 + n, SRT) for n in (1, 2, 3, 4)}
    torrent = await ow.torrent(NAME, {path: size for path, (size, _) in files.items()}, group="P")
    first = await _arrives(ow, torrent, files)
    if dropped_first:
        assert (await ow.one("drop", await ow.the_pack())).result.value == "done"
    assert (await redownload_torrent(ow.session, torrent.id)).status_code == 200
    return torrent, first, await _arrives(ow, torrent, files)


async def _where(ow, attempt_id: int, *placements: Placement) -> dict[str, str]:
    """The files of a download in one of ``placements``, by where the cloud
    shows them."""
    return {f.file_id: ow.drive.path_of(f.file_id) for f in await ow.ledger(attempt_id)
            if Placement(f.placement) in placements}


@pytest.mark.parametrize("dropped_first, subtitles", [(False, False), (True, False), (False, True)])
async def test_a_replace_trashes_the_second_copies_of_episodes_the_pack_already_filled(
        ow, dispatch, dropped_first, subtitles):
    _, first, second = await _filled_then_downloaded_again(ow, dropped_first=dropped_first, subtitles=subtitles)
    stays = await _where(ow, first, Placement.OFFICIAL, Placement.INBOX)
    assert len(await _where(ow, first, Placement.OFFICIAL)) == (4 if subtitles else 2)
    pack = await ow.the_pack()
    assert [(e.number, e.state) for e in pack.episodes] == [
        (1, "waiting"), (2, "waiting"), (3, "official"), (4, "official")]
    picks = ow.picks(pack, (1,))
    confirmed = ow.confirmed(pack, "replace", picks)
    assert len(confirmed) == (6 if subtitles else 3)

    reply = await ow.one("replace", pack, episodes=picks)

    assert (reply.result.value, reply.code, reply.trashed) == ("done", None, len(confirmed))
    assert set(await _where(ow, second, Placement.TRASH)) == confirmed
    assert await _trashed(ow, second) == _numbers([f for f in pack.inbox if f.id in confirmed])
    assert {i: ow.drive.path_of(i) for i in stays} == stays
    assert all([(await ow.drive.stat(i)).seen is Seen.LIVE for i in stays])


async def test_a_replace_that_keeps_the_files_sets_every_second_copy_aside(ow, dispatch):
    _, first, second = await _filled_then_downloaded_again(ow)
    pack = await ow.the_pack()

    reply = await ow.one("replace", pack, trash=False, episodes=ow.picks(pack, (1,)))

    assert (reply.result.value, reply.trashed) == ("done", 0)
    assert len(await _where(ow, second, Placement.INBOX)) == 3
    assert len(await _where(ow, first, Placement.OFFICIAL)) == 2
    assert await ow.packs() == []
    refs = {f.id for f in await ow.ledger(second) if Placement(f.placement) is Placement.INBOX}
    assert all(m.kept_current_at is not None for m in await ow.members() if m.file_ref in refs)


@pytest.mark.parametrize("number", [2, 3])
async def test_a_replace_names_a_confirmed_file_it_did_not_trash(ow, dispatch, number):
    """The owner set that copy aside in another tab after this page was read."""
    _, _, second = await _filled_then_downloaded_again(ow)
    pack = await ow.the_pack()
    episode = next(e for e in pack.episodes if e.number == number)
    await ow.op("keep", episode.slot.id, episode.member_id, None)

    reply = await ow.one("replace", pack, episodes=ow.picks(pack, (1,)))

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "not_trashed", 2)
    assert episode_file(number) in reply.detail
    (left,) = (await _where(ow, second, Placement.INBOX)).values()
    assert left.endswith(episode_file(number))


async def test_a_drop_names_a_confirmed_file_that_plays_now(ow):
    await ow.old_season((1, 2))
    torrent = await ow.pack()
    attempt_id = await ow.full(torrent)
    pack = await ow.the_pack()
    await ow.one("replace", pack, trash=False, episodes=ow.picks(pack, (1,)))
    # E02 waits again, so the pack still asks.
    slot = await ow.slot("E02")
    (member,) = [m for m in await ow.members() if m.slot_id == slot.id and m.torrent_id == torrent.id]
    await ow.op("reject", slot.id, member.id, None)
    await ow.op("take_back", slot.id, member.id, None)

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "not_trashed", 1)
    assert episode_file(1) in reply.detail and episode_file(2) not in reply.detail
    assert len(await _where(ow, attempt_id, Placement.OFFICIAL)) == 3


async def test_a_drop_of_a_pack_dropped_in_another_tab_names_the_files_that_stay(ow):
    torrent, attempt_id = await _stopped_short(ow)
    pack = await ow.the_pack()
    await ow.one("drop", pack, trash=False)

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "not_trashed", 0)
    assert torrent.hash in reply.detail
    assert not (await _root(ow, attempt_id)).trashed


async def test_the_same_drop_sent_twice_is_done_twice(ow):
    await _stopped_short(ow)
    pack = await ow.the_pack()
    assert (await ow.one("drop", pack)).result.value == "done"

    assert (await ow.one("drop", pack)).result.value == "done"


@pytest.mark.parametrize("read, trash, answer", [
    ("error", False, ("done", None)), ("error", True, ("waiting", "drive_error")),
    ("running", False, ("refused", "still_downloading"))])
async def test_only_a_task_read_as_running_stops_a_drop_that_keeps_the_files(ow, monkeypatch, read, trash, answer):
    torrent, attempt_id = await _stopped_short(ow)
    pack = await ow.the_pack()
    if read == "running":
        ow.drive.start_task((await ow.attempt(attempt_id)).pikpak_task_id)
    else:
        async def unread(_task_id):
            raise DriveError("the task list timed out")

        monkeypatch.setattr(ow.drive, "task", unread)
    writes = len(ow.drive.write_calls)

    reply = await ow.one("drop", pack, trash=trash)

    dropped = answer[0] == "done"
    assert (reply.result.value, reply.code) == answer
    assert len(ow.drive.write_calls) == writes and not (await _root(ow, attempt_id)).trashed
    assert await ow.excluded(torrent.id) is dropped
    assert ((await ow.attempt(attempt_id)).state is AttemptState.ABANDONED) is dropped


@pytest.mark.parametrize("in_folder", [False, True])
async def test_a_download_noted_before_file_ids_were_kept(ow, in_folder):
    torrent, attempt_id, file_id = await _hash_named_short(ow, in_folder=in_folder)
    attempt = await ow.session.get(DownloadAttempt, attempt_id, populate_existing=True)
    note = json.loads(attempt.problem_detail)
    del note["foreign_ids"], note["task_ended"]
    attempt.problem_detail = json.dumps(note)
    await ow.session.commit()
    ow.drive.omit(file_id)
    writes = len(ow.drive.write_calls)

    reply = await ow.one("drop", await ow.the_pack())

    await _dropped_nothing(ow, torrent, attempt_id, reply, writes)
    ow.drive.unomit(file_id)
    again = await ow.one("drop", await ow.the_pack())
    assert (again.result.value, again.trashed) == ("done", 1)
    assert (await ow.drive.stat(file_id)).seen is Seen.TRASHED


# What the page counts and what a lost reply leaves


@pytest.mark.parametrize("files", [None, "named"])
async def test_a_trash_whose_reply_was_lost_is_recorded_on_the_next_press(ow, files):
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.partial(torrent, *([ow.arrived((2,))] if files else []),
                                  root_name=torrent.name if files else None)
    ow.drive.ghost_after_trash = (20, "not_visible")

    first = await ow.one("drop", await ow.the_pack())
    assert (first.result.value, first.code) == ("waiting", "trash_unconfirmed")
    assert not await ow.excluded(torrent.id)

    # It still reads as nothing: it may be there, so the pack is not dropped.
    second = await ow.one("drop", await ow.the_pack())
    assert (second.result.value, second.code) == ("waiting", "file_unlisted")
    assert not await ow.excluded(torrent.id)

    ow.drive.ghosts_end()
    third = await ow.one("drop", await ow.the_pack())

    assert (third.result.value, third.trashed) == ("done", 1) and await ow.excluded(torrent.id)
    assert all(Placement(f.placement) is Placement.GONE for f in await ow.ledger(attempt_id))
    assert (await ow.the_pack()).inbox == []


async def test_the_count_to_trash_leaves_out_what_is_already_trashed(ow, woken):
    await _stopped_short(ow)
    torrent = (await ow.the_pack()).torrent
    await ow.one("drop", await ow.the_pack())
    assert (await ow.the_pack()).inbox == []
    await ow.one("redownload", await ow.the_pack())
    await ow.partial(torrent)

    pack = await ow.the_pack()

    assert len(pack.inbox) == 1
    assert [h["received"] for h in pack.history] == [1, 1]


async def test_dropping_again_trashes_the_videos_an_earlier_download_left_waiting(ow, woken):
    await ow.old_season()
    torrent = await ow.pack()
    first = await ow.full(torrent)
    await ow.one("drop", await ow.the_pack(), trash=False)
    await ow.one("redownload", await ow.the_pack())
    await ow.partial(torrent)
    pack = await ow.the_pack()
    assert len(pack.inbox) == 5

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.trashed) == ("done", 5)
    assert all(Placement(f.placement) is Placement.TRASH for f in await ow.ledger(first))
    assert (await ow.the_pack()).inbox == []


# A pack adds no episode to its card


async def test_a_pack_that_is_coming_or_waits_adds_no_episode_to_the_card(ow, woken):
    await ow.old_season()
    torrent = await ow.pack()
    attempt_id = await ow.call("submit", torrent.id)
    await ow.sent(torrent.id)
    assert await ow.card() == (4, 4)  # downloading

    attempt = await ow.attempt(attempt_id)
    ow.drive.finish_task(attempt.pikpak_task_id, ow.arrived((2,)), root_name=torrent.name)
    for _ in range(4):
        assert await ow.call("advance", attempt_id) is AttemptState.INVENTORYING
        ow.clock.tick(hours=1)
    assert await ow.card() == (4, 4)  # stopped short

    await ow.one("redownload", await ow.the_pack())
    assert await ow.card() == (4, 4)  # queued

    second = await ow.complete(torrent, ow.arrived((1, 2, 3, 4)), root_name=torrent.name)
    await ow.sent(torrent.id)
    assert await ow.card() == (4, 4)  # arrived, not tidied

    await ow.tidy_attempt(second)
    assert await ow.card() == (4, 4)  # waiting for the owner


async def test_a_torrent_of_one_episode_still_counts_while_it_downloads(ow):
    await ow.old_season((1, 2))
    files = {"[A] Show - 03 [TV].mkv": 10, "[A] Show - 03 [Uncensored].mkv": 20}
    cuts = await ow.torrent("[A] Show - 03 [TV+Uncensored]", files, group="V")
    await ow.call("submit", cuts.id)
    await ow.sent(cuts.id)

    assert await ow.card() == (3, 2)


# A pack's files never replace an episode by themselves


async def test_a_pack_with_newer_marks_waits_for_the_owner(ow):
    for number in (1, 2):
        name = f"[A] Show - {number:02d} [1080P HEVC-10bit].mkv"
        single = await ow.torrent(name, length=SIZES[number], group="A")
        arrived = await ow.complete(single, {name: (SIZES[number], MKV)})
        await ow.sent(single.id)
        await ow.tidy_attempt(arrived)
    files = {f"[A] Show - {n:02d}v2 [1080P HEVC-10bit].mkv": SIZES[n] + 10 for n in (1, 2)}
    pack = await ow.torrent("[A] Show [01-02][1080P HEVC-10bit]", files, group="A")
    attempt_id = await ow.complete(pack, {path: (size, MKV) for path, size in files.items()}, root_name=pack.name)
    await ow.sent(pack.id)

    result = await ow.tidy_attempt(attempt_id)

    assert result.upgrades == []
    found = await ow.the_pack()
    assert (found.status, [e.state for e in found.episodes]) == ("waiting", ["waiting", "waiting"])
    for key in ("E01", "E02"):
        active = (await ow.slot(key)).active_member_id
        (member,) = [m for m in await ow.members() if m.id == active]
        assert member.torrent_id != pack.id


# A pack's download the owner asked for, refused


def _refusing(ow, reason: str) -> None:
    """Every send is refused until ``ow.drive.on_call`` is cleared."""

    def on_call(name, call):
        if name == "submit":
            ow.drive.fail_next_write(reason)

    ow.drive.on_call = on_call


def _submits(ow) -> int:
    return sum(name == "submit" for name, _ in ow.drive.write_calls)


@pytest.fixture
def dispatch(ow, monkeypatch):
    """The scheduled refresh's send to the inbox, on the fake drive."""
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)
    monkeypatch.setattr(rss_refresh, "inbox_service", lambda *_: ow.service)

    async def send(wanted=None):
        await rss_refresh._submit_to_inbox(ow.session, wanted)

    return send


@pytest.mark.parametrize("reason", ["rejected", "throttled", "duplicate"])
async def test_a_refused_download_again_of_a_pack_waits_for_the_owner(ow, woken, dispatch, monkeypatch, reason):
    torrent, _ = await _stopped_short(ow)
    await ow.one("redownload", await ow.the_pack())
    _refusing(ow, reason)
    await dispatch({torrent.id})
    ow.drive.on_call = None
    refused = await ow.the_pack()
    assert AttemptState(refused.attempt.state) is AttemptState.FAILED
    assert refused.json()["refused"]
    sends = _submits(ow)

    for _ in range(3):
        ow.clock.tick(hours=1)
        await dispatch()  # the scheduled refresh
        await ow.call("run_once")  # recovery

    assert _submits(ow) == sends
    assert (await ow.the_pack()).attempt.id == refused.attempt.id
    assert await _waiting_to_send(ow) == []

    class _NoTasks:
        async def torrents_info(self, *args, **kwargs):
            return []

    monkeypatch.setattr(torrent_status, "create_downloader", lambda _: _NoTasks())
    rows = await torrent_status.bangumi_torrent_status(ow.session, ow.rule_id)
    assert next(r["status"] for r in rows if r["id"] == torrent.id) == "refused"

    woken.clear()
    again = await ow.one("redownload", await ow.the_pack())
    assert again.result.value == "done" and woken == [torrent.id]
    await dispatch(set(woken))
    assert AttemptState((await ow.the_pack()).attempt.state) is AttemptState.DOWNLOADING


async def test_a_refused_download_from_the_torrents_list_of_a_pack_waits_too(ow, woken, dispatch):
    torrent, attempt_id = await _stopped_short(ow)
    await ow.run(ow.actions().attempts, "abandon", attempt_id)
    reply = await redownload_torrent(ow.session, torrent.id)
    assert reply.status_code == 200
    _refusing(ow, "rejected")
    await dispatch({torrent.id})
    ow.drive.on_call = None
    sends = _submits(ow)

    await dispatch()

    assert _submits(ow) == sends


async def test_a_packs_first_send_refused_is_sent_again_by_the_refresh(ow, dispatch):
    await ow.old_season()
    torrent = await ow.pack()
    _refusing(ow, "rejected")
    await dispatch()
    ow.drive.on_call = None
    sends = _submits(ow)

    await dispatch()

    assert _submits(ow) == sends + 1
    assert await _waiting_to_send(ow) == []
    assert (await ow.attempt((await ow.the_pack()).attempt.id)).torrent_id == torrent.id


async def test_a_refused_download_again_of_one_episode_is_still_retried(ow, woken, dispatch):
    name = "[A] Show - 01 [1080P HEVC-10bit].mkv"
    single = await ow.torrent(name, length=SIZES[1], group="A")
    attempt_id = await ow.complete(single, {name: (SIZES[1], MKV)})
    await ow.sent(single.id)
    await ow.tidy_attempt(attempt_id)
    assert (await redownload_torrent(ow.session, single.id)).status_code == 200
    _refusing(ow, "rejected")
    await dispatch({single.id})
    ow.drive.on_call = None
    sends = _submits(ow)

    await dispatch()

    assert _submits(ow) == sends + 1


@pytest.mark.parametrize("action,numbers,trashed", [("drop", (), 3), ("replace", (1,), 2), ("replace", (1, 3, 4), 0)],
                         ids=["drop", "replace_one", "replace_the_others"])
async def test_the_kept_file_of_an_episode_whose_old_video_went_can_fill_it_later(ow, action, numbers, trashed):
    old = await ow.old_season()
    ow.drive.vanish(old[2].file_id)
    torrent = await ow.pack()
    attempt_id = await ow.full(torrent)
    pack = await ow.the_pack()
    (e02,) = [f for f in pack.inbox if f.slot_id == old[2].slot_id]

    reply = await ow.one(action, pack, episodes=ow.picks(pack, numbers))

    assert (reply.result.value, reply.trashed) == ("done", trashed)
    assert "waiting" not in [p.status for p in await ow.packs()]
    shown = await ow.view(old[2].slot_id)
    (kept,) = shown["set_aside"]
    assert (kept["member_id"], kept["in_pack"]) == (e02.member_id, False)
    filled = await _fill(ow, old[2], shown)
    assert filled.result.value == "done"
    for _ in range(2):
        assert ow.drive.path_of(e02.file_id) == f"{SEASON}/Show S01E02.mkv"
        assert not await ow.excluded(torrent.id)
        assert await ow.card() == (4, 4)
        assert (await _waiting_to_send(ow), await ow.packs()) == ([], [])
        await ow.tidy_attempt(attempt_id)


async def _fill(ow, old, shown: dict, *, fingerprint: Optional[str] = None):
    """The Shelf's "fill with this one" of the only video set aside."""
    (kept,) = shown["set_aside"]
    return await ow.run(ow.tidy.legacy, "fill", old.slot_id, kept["member_id"], old.member_id,
                        fingerprint or shown["legacy_binding"]["audit"]["fingerprint"], shown["slot_version"])


async def _dropped_but_for_e02(ow):
    """A whole pack dropped; its E02 is kept, for the old one went."""
    old = await ow.old_season()
    ow.drive.vanish(old[2].file_id)
    torrent = await ow.pack()
    torrent_id = torrent.id
    await ow.full(torrent)
    assert (await ow.one("drop", await ow.the_pack())).trashed == 3
    assert await ow.excluded(torrent_id)
    shown = await ow.view(old[2].slot_id)
    return torrent_id, old[2], shown, shown["set_aside"][0]["file"]["file_id"]


async def test_a_fill_finished_after_a_crash_makes_the_dropped_pack_wanted_again(ow):
    torrent_id, old, shown, file_id = await _dropped_but_for_e02(ow)
    season = ow.folder(SEASON)

    def crash_on_the_season_move(name: str, args: tuple) -> None:
        if name == "move" and args[1] == season:
            ow.drive.crash_after(1)

    ow.drive.on_call = crash_on_the_season_move
    with pytest.raises(Crash):
        await _fill(ow, old, shown)
    ow.drive.on_call = None
    await ow.session.rollback()
    assert await ow.excluded(torrent_id)

    await ow.settle()

    assert ow.drive.path_of(file_id) == f"{SEASON}/Show S01E02.mkv"
    assert not await ow.excluded(torrent_id)
    assert await ow.card() == (4, 4)
    assert (await _waiting_to_send(ow), await ow.packs()) == ([], [])


@pytest.mark.parametrize("why, answer", [
    ("a later audit", ("conflict", "listing_changed")),
    ("the old video is back", ("conflict", "listing_changed")),
    ("the name is taken meanwhile", ("needs_owner", "name_taken")),
])
async def test_a_fill_that_does_not_finish_leaves_the_dropped_pack_excluded(ow, why, answer):
    torrent_id, old, shown, file_id = await _dropped_but_for_e02(ow)

    def back() -> None:
        ow.drive.put_file(ow.folder(SEASON), "Show S01E02.mkv", size=902, mime_type=MKV)

    def taken(name: str, args: tuple) -> None:
        if name in ("move", "rename"):
            ow.drive.on_call = None
            back()

    if why == "the old video is back":
        back()
    if why == "the name is taken meanwhile":
        ow.drive.on_call = taken

    reply = await _fill(ow, old, shown, fingerprint="another" if why == "a later audit" else None)

    assert (reply.result.value, reply.code) == answer
    await ow.settle()
    assert ow.drive.path_of(file_id).startswith(f"{INBOX}/")
    assert (await ow.slot("E02")).active_member_id == old.member_id
    assert await ow.excluded(torrent_id)
    assert await ow.card() == (4, 4)


async def test_a_stopped_pack_dropped_keeps_its_file_of_an_episode_whose_old_video_went(ow):
    old = await ow.old_season()
    ow.drive.vanish(old[2].file_id)
    torrent = await ow.pack()
    await ow.partial(torrent, {episode_file(n): (SIZES[n], MKV) for n in (1, 2)}, root_name=torrent.name)
    await ow.audit(old[2].slot_id)
    pack = await ow.the_pack()
    ids = {f.slot_id: f.file_id for f in pack.inbox}

    reply = await ow.one("drop", pack)

    assert (reply.code, reply.trashed) == ("files_left", 1)
    assert ow.drive.nodes[ids[old[1].slot_id]].trashed
    assert not ow.drive.nodes[ids[old[2].slot_id]].trashed
    assert episode_file(2) in reply.detail


# The file of an episode whose old video is not found, counted by the answer


def _counting_all(pack, action: PackAction = PackAction.DROP) -> PackItem:
    """An answer that counts every file of the pack in the inbox, held or not."""
    return PackItem(pack.torrent.id, pack.attempt.id, action, frozenset(f.id for f in pack.inbox))


@pytest.mark.parametrize("status, extra", [("incomplete", {}), ("mismatched", {"x.mkv": (7, MKV), "y.mkv": (8, MKV)})])
async def test_a_stopped_pack_keeps_the_counted_file_of_an_episode_whose_old_video_went(ow, status, extra):
    old = await ow.old_season()
    ow.drive.vanish(old[2].file_id)
    torrent = await ow.pack()
    await ow.partial(torrent, ow.arrived((1, 2)) | extra, root_name=torrent.name)
    await ow.audit(old[2].slot_id)
    pack = await ow.the_pack()
    assert pack.status == status
    ids = {f.slot_id: f.file_id for f in pack.inbox}

    (reply,) = await ow.decide(_counting_all(pack))

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "files_left", 1)
    assert episode_file(2) in reply.detail and episode_file(1) not in reply.detail
    assert (await ow.drive.stat(ids[old[1].slot_id])).seen is Seen.TRASHED
    assert (await ow.drive.stat(ids[old[2].slot_id])).seen is Seen.LIVE


async def _stopped_after_e02_went(ow, *more: str):
    """A stopped pack of E01, E03, E04 and ``more`` that E04 never arrived of,
    and nothing under the name of the old E02. Answers it and its file IDs."""
    old = await ow.old_season()
    ow.drive.vanish(old[2].file_id)
    sizes = {name: 1000 + i for i, name in enumerate([*(episode_file(n) for n in (1, 3, 4)), *more])}
    torrent = await ow.torrent(NAME, sizes, group="P")
    await ow.partial(torrent, {name: (size, MKV) for name, size in sizes.items() if name != episode_file(4)},
                     root_name=torrent.name)
    await ow.audit(old[2].slot_id)
    ids = {name: next(i for i in ow.drive.nodes if ow.drive.path_of(i).endswith(f"/{NAME}/{name}"))
           for name in sizes if name != episode_file(4)}
    return await ow.the_pack(), ids


@pytest.mark.parametrize("copies", [
    [episode_file(2), "[A] Show - 02v2 [1080P HEVC-10bit].mkv"],
    [episode_file(2), f"alt/{episode_file(2)}"],
    ["Show S02E02.mkv"],
    [episode_file(2), "Subs/02.ass", "Subs/Show_02_chs.ass"],
], ids=["two versions", "two folders", "another season", "subtitles of no episode"])
async def test_a_dropped_pack_keeps_every_file_that_may_be_of_a_lost_episode(ow, copies):
    pack, ids = await _stopped_after_e02_went(ow, *copies)
    assert sorted(f["name"] for f in pack.json()["inbox"]) == [episode_file(1), episode_file(3)]

    (reply,) = await ow.decide(_counting_all(pack))

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "files_left", 2)
    assert {(await ow.drive.stat(ids[name])).seen for name in copies} == {Seen.LIVE}


async def test_a_dropped_pack_with_a_lost_episode_trashes_what_cannot_be_of_it(ow):
    others = ["[A] Show - 03v2 [1080P HEVC-10bit].mkv", "[A] Show NCOP [1080P HEVC-10bit].mkv", "Fonts/a.ttf"]
    pack, ids = await _stopped_after_e02_went(ow, episode_file(2), *others)

    (reply,) = await ow.decide(_counting_all(pack))

    assert {(await ow.drive.stat(ids[name])).seen for name in others} == {Seen.TRASHED}
    assert (await ow.drive.stat(ids[episode_file(2)])).seen is Seen.LIVE
    assert reply.trashed == 5


@pytest.mark.parametrize("name, trashed", [(episode_file(2), 0), ("x.mkv", 0), ("x.ttf", 1)],
                         ids=["another order", "no entry", "an attachment"])
async def test_the_file_of_a_lost_episode_is_kept_when_the_owner_confirmed_the_listing(
        ow, monkeypatch, name, trashed):
    """The owner confirmed the download's files before its ``.torrent`` could
    be read, which numbers them otherwise; a listing then leaves one out."""
    old = await ow.old_season()
    ow.drive.vanish(old[2].file_id)
    torrent = await ow.pack((2, 1, 3, 4))
    ow.fail_fetch = True
    attempt_id = await ow.partial(torrent, {episode_file(1): (SIZES[1], MKV), name: (SIZES[2], MKV)},
                                  root_name=torrent.name)
    ids = {n.name: n.file_id for n in ow.drive.nodes.values() if n.name in (episode_file(1), name)}
    with monkeypatch.context() as patched:
        async def stopped(*_args, **_kwargs):
            """The app stops right after the confirmation is saved."""
        patched.setattr(ow.service, "advance", stopped)
        assert await ow.confirm(attempt_id)
    ow.drive.omit(ids[episode_file(1)])
    assert await ow.call("advance", attempt_id, force=True) is AttemptState.INVENTORYING
    ow.fail_fetch = False
    assert await ow.call("_ensure_manifest", torrent.hash, torrent.url)
    await ow.audit(old[2].slot_id)
    pack = await ow.the_pack()
    assert [f.file_id for f in pack.inbox] == [ids[name]]

    (reply,) = await ow.decide(_counting_all(pack))

    assert (reply.trashed, name in reply.detail) == (trashed, not trashed)
    assert (await ow.drive.stat(ids[name])).seen is (Seen.TRASHED if trashed else Seen.LIVE)


async def test_a_file_of_a_lost_episode_that_took_the_path_of_a_counted_one_is_kept(ow):
    """A download noted before file IDs were kept counts its files by path."""
    torrent, attempt_id, file_id = await _hash_named_short(ow, in_folder=True)
    slot = await ow.slot("E02")
    (old,) = [f for f in ow.drive.nodes.values() if f.name == "Show S01E02.mkv"]
    ow.drive.vanish(old.file_id)
    await ow.audit(slot.id)
    attempt = await ow.session.get(DownloadAttempt, attempt_id, populate_existing=True)
    note = json.loads(attempt.problem_detail)
    del note["foreign_ids"], note["task_ended"]
    attempt.problem_detail = json.dumps(note)
    await ow.session.commit()
    pack = await ow.the_pack()
    ow.drive.vanish(file_id)
    other = ow.drive.put_file(ow.drive.nodes[file_id].parent_id, torrent.hash, SIZES[2], MKV)

    reply = await ow.one("drop", pack)

    assert (reply.result.value, reply.trashed) == ("needs_owner", 0)
    assert (await ow.drive.stat(other)).seen is Seen.LIVE


async def test_a_waiting_pack_sets_aside_the_counted_file_of_an_episode_whose_old_video_went(ow):
    old = await ow.old_season()
    ow.drive.vanish(old[2].file_id)
    torrent = await ow.pack()
    await ow.full(torrent)
    pack = await ow.the_pack()
    (e02,) = [f for f in pack.inbox if f.slot_id == old[2].slot_id]

    (reply,) = await ow.decide(_counting_all(pack))

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "not_trashed", 3)
    assert episode_file(2) in reply.detail and episode_file(1) not in reply.detail
    assert (await ow.drive.stat(e02.file_id)).seen is Seen.LIVE
    shown = await ow.view(old[2].slot_id)
    assert ([m["member_id"] for m in shown["set_aside"]], shown["rejected"]) == ([e02.member_id], [])


async def test_a_replace_keeps_the_counted_spare_file_of_an_episode_whose_old_video_went(ow):
    old = await ow.old_season()
    ow.drive.vanish(old[2].file_id)
    torrent = await ow.pack()
    await ow.full(torrent)
    pack = await ow.the_pack()
    (e02,) = [f for f in pack.inbox if f.slot_id == old[2].slot_id]
    assert e02.spare
    picks = ow.picks(pack, (1,))
    counted = ow.confirmed(pack, "replace", picks) | {e02.id}

    (reply,) = await ow.decide(PackItem(torrent.id, pack.attempt.id, PackAction.REPLACE, counted, tuple(picks)))

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "not_trashed", 2)
    assert episode_file(2) in reply.detail and episode_file(3) not in reply.detail
    assert (await ow.drive.stat(e02.file_id)).seen is Seen.LIVE


@pytest.mark.parametrize("whole", [True, False], ids=["waiting", "stopped"])
async def test_the_subtitle_of_an_episode_whose_old_video_went_stays_with_its_video(ow, whole):
    old = await ow.old_season()
    ow.drive.vanish(old[2].file_id)
    files = ow.arrived((1, 2, 3, 4)) | {
        episode_file(n).replace(".mkv", ".eng.srt"): (20 + n, SRT) for n in (1, 2, 3, 4)}
    torrent = await ow.torrent(NAME, {path: size for path, (size, _) in files.items()}, group="P")
    if whole:
        attempt_id = await _arrives(ow, torrent, files)
    else:
        some = {path: file for path, file in files.items() if "- 01 " in path or "- 02 " in path}
        attempt_id = await ow.partial(torrent, some, root_name=torrent.name)
        await ow.audit(old[2].slot_id)
    names = {f.file_id: f.seen_name for f in await ow.ledger(attempt_id)}

    (reply,) = await ow.decide(_counting_all(await ow.the_pack()))

    live = {name for file_id, name in names.items() if (await ow.drive.stat(file_id)).seen is Seen.LIVE}
    assert live == {episode_file(2), episode_file(2).replace(".mkv", ".eng.srt")}
    assert reply.result.value == "needs_owner"
    assert all(name in reply.detail for name in live)


@pytest.mark.parametrize("whole", [True, False], ids=["waiting", "stopped"])
async def test_a_second_drop_still_names_the_file_the_first_one_kept(ow, whole):
    old = await ow.old_season()
    ow.drive.vanish(old[2].file_id)
    torrent = await ow.pack()
    if whole:
        await ow.full(torrent)
    else:
        await ow.partial(torrent, ow.arrived((1, 2)), root_name=torrent.name)
        await ow.audit(old[2].slot_id)
    item = _counting_all(await ow.the_pack())
    await ow.decide(item)
    assert (await ow.the_pack()).status == "unwanted"

    (reply,) = await ow.decide(item)

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "not_trashed", 0)
    assert episode_file(2) in reply.detail and episode_file(1) not in reply.detail


@pytest.mark.parametrize("action, numbers, trashed", [("drop", (), 3), ("replace", (1,), 2)])
async def test_an_old_video_that_went_after_the_page_was_read_keeps_the_packs_file(ow, action, numbers, trashed):
    old = await ow.old_season()
    torrent = await ow.pack()
    await ow.full(torrent)
    pack = await ow.the_pack()
    (e02,) = [f for f in pack.inbox if f.slot_id == old[2].slot_id]
    ow.drive.vanish(old[2].file_id)
    await ow.audit(old[2].slot_id)

    reply = await ow.one(action, pack, episodes=ow.picks(pack, numbers))

    assert (reply.result.value, reply.code, reply.trashed) == ("needs_owner", "not_trashed", trashed)
    assert episode_file(2) in reply.detail
    assert (await ow.drive.stat(e02.file_id)).seen is Seen.LIVE


async def test_a_waiting_pack_is_not_downloaded_again(ow, woken):
    await ow.old_season()
    await ow.full(await ow.pack())

    reply = await ow.one("redownload", await ow.the_pack())

    assert (reply.result.value, reply.code, woken) == ("refused", "not_stopped", [])
