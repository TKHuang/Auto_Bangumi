"""The owner's answers to a pack: keep what plays and not this pack, replace
episodes with it, or download it again, each leaving every other episode and
pack as it was."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from module.api.middleware.auth import get_current_user
from module.api.v1 import ledger as ledger_api
from module.conf import settings
from module.database.engine import get_db_session
from module.domain.ledger_states import AttemptState, Placement
from module.repositories.torrent import TorrentRepository
from module.scheduler.jobs import rss_refresh
from module.services.pack_actions import PackAction, PackItem
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.ledger_ops_helpers import MKV
from tests.pack_helpers import Packs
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


async def test_drop_trashes_the_download_and_the_card_no_longer_counts_the_pack(ow):
    torrent, attempt_id = await _stopped_short(ow)
    assert await ow.card() == (5, 4)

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
        assert (shown["status"], shown["received"], shown["promised"], shown["inbox"]["files"]) == (
            "incomplete", 1, 4, 1)
        item = {"kind": "pack", "id": shown["torrent_id"], "attempt_id": shown["attempt_id"], "action": "pack_drop"}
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
