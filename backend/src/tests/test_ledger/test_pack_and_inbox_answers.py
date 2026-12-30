"""What the page offers for a collection or an inbox leftover, what the answer
says, and what is in PikPak after it. Each test does what the owner does, reads
the page and looks into the cloud."""

from __future__ import annotations

import pytest

from module.domain.ledger_states import AttemptState, Placement
from module.domain.models.episode_version import SlotMember
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.repositories.ledger import LedgerRepository, LedgerWriteLost
from module.services.attempt_note import InventoryNote
from tests.ledger_ops_helpers import MKV
from tests.pack_helpers import SIZES, episode_file
from tests.test_ledger.test_one_ownership import (  # noqa: F401  (fixtures: ow, owned, quiet)
    _hash_named_left,
    _shelved_version,
    _stopped_reject,
    _waiting_version,
    again,
    crashes,
    drop,
    minutes,
    ow,
    owned,
    quiet,
)
from tests.test_ledger.test_pack_decision import (  # noqa: F401  (api: a fixture)
    _answer,
    _id,
    _left,
    _nth_trash,
    _short,
    _trash,
    _versions,
    api,
)
from tests.test_ledger.test_removal import (  # noqa: F401  (use: a fixture)
    act,
    trashed,
    use,
)


async def _packs(api) -> list[dict]:  # noqa: F811
    return (await _versions(api))["collections"]


async def _needs_you(api) -> list[dict]:  # noqa: F811
    return (await api.get("/api/v1/ledger/attention")).json()["ops"]


async def _redownload(api, pack: dict) -> dict:  # noqa: F811
    return await _answer(api, kind="pack", id=pack["torrent_id"], attempt_id=pack["attempt_id"],
                         action="pack_redownload")


async def _note(ow, attempt_id: int) -> InventoryNote:  # noqa: F811
    return InventoryNote.read((await ow.attempt(attempt_id)).problem_detail)


async def _rename_folder(ow, attempt_id: int, name: str = "my files") -> str:  # noqa: F811
    folder = (await ow.attempt(attempt_id)).inbox_folder_id
    ow.drive.nodes[folder].name = name
    return folder


async def _give_up(ow, attempt_id: int) -> None:  # noqa: F811
    assert (await ow.run(ow.actions().attempts, "abandon", attempt_id)).result.value == "done"


def _reads(ow, *ids: str) -> int:  # noqa: F811
    return sum(1 for _, args in ow.drive.calls if args and args[0] in ids)


# 1: an answer waits for the ops that hold the pack


class TestAPackAnOpStillHolds:
    async def _dropped_and_stopped(self, ow, api) -> dict:  # noqa: F811
        await ow.old_season((1, 2))
        torrent = await ow.pack((1, 2))
        await ow.full(torrent, (1, 2))
        _nth_trash(ow, 1, "refuse")
        assert (await drop(api))["code"] == "trash_stopped"
        ow.drive.on_call = None
        (pack,) = await _packs(api)
        return pack

    async def test_it_is_not_downloaded_again_until_the_stopped_reject_ends(self, ow, api):  # noqa: F811
        pack = await self._dropped_and_stopped(ow, api)
        (op,) = await _needs_you(api)

        assert (pack["status"], pack["answers"]) == ("unwanted", [])
        assert pack["busy"]
        said = await _redownload(api, pack)  # a page read before the drop still offers it

        assert (said["result"], said["code"]) == ("conflict", "op_in_flight")
        assert await ow.excluded(pack["torrent_id"])
        assert [p["status"] for p in await _packs(api)] == ["unwanted"]
        assert (await _answer(api, kind="op", id=op["op_id"], action="discard"))["result"] == "done"
        (pack,) = await _packs(api)
        assert (pack["answers"], pack["busy"]) == (["pack_redownload"], False)

    async def test_downloaded_again_it_stays_on_the_page_as_queued(self, ow, api):  # noqa: F811
        await ow.old_season((1, 2))
        torrent = await ow.pack((1, 2))
        await ow.full(torrent, (1, 2))
        assert (await drop(api))["result"] == "done"

        assert (await again(api))["result"] == "done"

        (queued,) = await _packs(api)
        assert (queued["status"], queued["answers"], queued["busy"]) == ("downloading", [], False)
        assert (queued["received"], queued["received_files"]) == (0, [])
        assert not any(e["received"] for e in queued["episodes"])
        assert (await _redownload(api, queued))["code"] == "already_queued"

    async def test_a_stopped_pack_offers_no_drop_while_an_earlier_file_moves(self, ow, api):  # noqa: F811
        """A replace of the first download's video stopped; the second one fell short."""
        await ow.old_season((1, 2))
        torrent = await ow.pack((1, 2))
        first = await ow.full(torrent, (1, 2))
        await ow.partial(torrent, ow.arrived((1,)), root_name=torrent.name)
        (file, _) = await ow.ledger(first)
        op = await self._moving(ow, file.id)
        (pack,) = await _packs(api)

        assert (pack["status"], pack["answers"]) == ("incomplete", [])
        assert pack["busy"]
        for action in ("pack_drop", "pack_redownload"):
            said = await _answer(api, kind="pack", id=pack["torrent_id"], attempt_id=pack["attempt_id"],
                                 action=action, **({"files": []} if action == "pack_drop" else {}))
            assert (said["result"], said["code"]) == ("conflict", "op_in_flight")
        assert (await ow.rows(CloudFile, CloudFile.id == file.id))[0].op_id == op

    async def test_the_other_episodes_of_a_whole_pack_can_still_be_replaced(self, ow, api):  # noqa: F811
        """The stopped episode is its op's: the answer neither counts nor touches it."""
        old = await ow.old_season((1, 2))
        torrent = await ow.pack((1, 2))
        (first, _) = await ow.ledger(await ow.full(torrent, (1, 2)))
        op = await self._moving(ow, first.id)
        await ow.audit(old[2].slot_id)
        (pack,) = await _packs(api)
        assert pack["answers"] == ["pack_replace"]
        assert pack["busy"]
        assert first.file_id not in [f["id"] for f in pack["inbox"]]
        now = await ow.the_pack()

        reply = await ow.one("replace", now, episodes=ow.picks(now, (2,)))

        assert (reply.result.value, reply.code, reply.stopped) == ("done", None, 0)
        assert (await ow.rows(CloudFile, CloudFile.id == first.id))[0].op_id == op

    @staticmethod
    async def _moving(ow, file_ref: int) -> int:  # noqa: F811
        """A REPLACE that stopped with this file in it."""
        slot_id = (await ow.rows(CloudFile, CloudFile.id == file_ref))[0].slot_id
        (member,) = await ow.members(SlotMember.file_ref == file_ref)
        await ow.audit(slot_id)
        slot = next(s for s in (await ow.the_pack()).episodes if s.slot and s.slot.id == slot_id)
        assert (await ow.bind(slot_id, slot.bind["file_id"])).result.value == "done"

        def on_call(name, _args):
            if name == "move":
                ow.drive.on_call = None
                ow.drive.fail_next_write("refuse")
        ow.drive.on_call = on_call
        said = await ow.op("replace", slot_id, member.id, None)
        assert said.result.value == "needs_owner"
        return said.op_id


# 2: an answer says each thing that happened


class TestADropSaysBothFacts:
    async def test_a_counted_file_that_stays_beside_one_never_counted(self, ow, api):  # noqa: F811
        _, attempt_id = await _short(ow, (1, 2))
        (pack,) = await _packs(api)
        root = (await ow.attempt(attempt_id)).root_file_id
        ow.drive.put_file(root, "mine.mkv", 7781, MKV)
        ow.drive.nodes[_id(ow, episode_file(2))].parent_id = ow.make("Personal")

        said = await _answer(api, kind="pack", id=pack["torrent_id"], attempt_id=pack["attempt_id"],
                             action="pack_drop", files=[f["id"] for f in pack["inbox"]])

        assert (said["result"], said["code"]) == ("needs_owner", "not_trashed")
        assert (said["trashed"], said["not_trashed"], said["uncounted"]) == (1, 1, 1)
        assert episode_file(2) in said["detail"] and "mine.mkv" in said["detail"]

    async def test_only_files_never_counted_stay(self, ow, api):  # noqa: F811
        _, attempt_id = await _short(ow, (1,))
        ow.drive.put_file((await ow.attempt(attempt_id)).root_file_id, "mine.mkv", 7781, MKV)

        said = await drop(api)

        assert (said["code"], said["trashed"], said["uncounted"]) == ("files_left", 1, 1)
        assert "not_trashed" not in said and "mine.mkv" in said["detail"]

    async def test_a_refused_trash_hides_neither(self, ow, api):  # noqa: F811
        _, attempt_id = await _short(ow, (1, 2))
        ow.drive.put_file((await ow.attempt(attempt_id)).root_file_id, "mine.mkv", 7781, MKV)
        _nth_trash(ow, 1, "refuse")

        said = await drop(api)

        assert (said["code"], said["uncounted"]) == ("trash_stopped", 1)
        assert said["stopped"] >= 1

    async def test_every_file_of_a_folder_the_owner_renamed_is_said_to_stay(self, ow, api):  # noqa: F811
        _, attempt_id = await _short(ow, (1,))
        await _rename_folder(ow, attempt_id)

        said = await drop(api)

        assert (said["result"], said["code"], said["not_trashed"], said["folders_left"]) == (
            "needs_owner", "not_trashed", 1, 1)
        assert "uncounted" not in said and episode_file(1) in said["detail"] and "renamed" in said["detail"]
        assert not trashed(ow, _id(ow, episode_file(1)))


# 3: what is left is told of an op that ended


class TestADeletionThatDidNotEnd:
    @pytest.mark.parametrize("version", [_waiting_version, _shelved_version], ids=["waiting", "shelved"])
    @pytest.mark.parametrize("then", ["discard", "retry"])
    async def test_names_no_file_until_it_ends(self, ow, api, monkeypatch, version, then):  # noqa: F811
        made = await version(ow)
        op_id = await _stopped_reject(ow, made)

        async def lost(_repo, _op_id):
            raise LedgerWriteLost("the claims were not freed")
        with monkeypatch.context() as broken:
            broken.setattr(LedgerRepository, "release_claims", lost)
            said = await _answer(api, kind="op", id=op_id, action="discard")

        assert (said["result"], said["code"]) == ("needs_owner", "ledger_write_lost")
        assert "left" not in said
        assert (await act(ow, "delete_rule", made["card"], False)).status_code == 409

        said = await _answer(api, kind="op", id=op_id, action=then)

        assert (said["result"], said["op_state"]) == ("done", "committed")
        (left,) = said["left"]
        assert (left["folder"], left["read"], left["may_go"]) == (made["place"], True, False)
        assert not trashed(ow, made["file"])

    async def test_a_request_that_may_still_run_is_said_once_it_ends(self, ow, api, monkeypatch):  # noqa: F811
        made = await _waiting_version(ow)
        op_id = await _stopped_reject(ow, made, "lost")

        async def lost(_repo, _op_id):
            raise LedgerWriteLost("the claims were not freed")
        with monkeypatch.context() as broken:
            broken.setattr(LedgerRepository, "release_claims", lost)
            assert "left" not in await _answer(api, kind="op", id=op_id, action="discard")

        (left,) = (await _answer(api, kind="op", id=op_id, action="discard"))["left"]

        assert left["may_go"]


# 4 and 6: one answer to whether a folder is still the download's


class TestAFolderTheOwnerTook:
    @pytest.mark.parametrize("recorded", [True, False])
    @pytest.mark.parametrize("how", ["renamed", "moved"])
    async def test_nothing_of_it_is_recorded_offered_or_looked_at(self, ow, api, recorded, how):  # noqa: F811
        if recorded:
            _, attempt_id = await _short(ow, (1,))
            own = _id(ow, episode_file(1))
        else:
            attempt_id, own = await _hash_named_left(ow)
        if how == "renamed":
            folder = await _rename_folder(ow, attempt_id)
        else:
            folder = (await ow.attempt(attempt_id)).inbox_folder_id
            ow.drive.nodes[folder].parent_id = ow.make("Personal")
        await _give_up(ow, attempt_id)

        await minutes(ow, 1)

        rows = await ow.rows(CloudFile, CloudFile.file_id == own)
        assert [r.placement for r in rows] == ([Placement.GONE] if recorded else [])
        assert await _left(api) == {}
        assert (await _note(ow, attempt_id)).folder_cleanup == {
            "renamed": "inbox_folder_renamed", "moved": "inbox_folder_relocated"}[how]
        looked = _reads(ow, folder, own)
        for _ in range(3):
            ow.clock.tick(hours=25)
            await minutes(ow, 1)
        assert _reads(ow, folder, own) == looked
        assert not trashed(ow, own) and not trashed(ow, folder)

    async def test_a_page_read_before_is_refused_once_and_offers_it_no_more(self, ow, api):  # noqa: F811
        attempt_id, own = await _hash_named_left(ow)
        await _give_up(ow, attempt_id)
        await minutes(ow, 1)
        (shown,) = (await _left(api)).values()
        assert shown["can_trash"]
        await _rename_folder(ow, attempt_id)

        assert (await _trash(api, shown))["code"] == "folder_untouchable"

        assert await _left(api) == {}
        assert (await _trash(api, shown))["result"] != "done"
        assert not trashed(ow, own)

    async def test_the_cleanup_finds_one_renamed_after_the_last_look(self, ow, api):  # noqa: F811
        attempt_id, own = await _hash_named_left(ow)
        await _give_up(ow, attempt_id)
        await minutes(ow, 1)
        assert (await _note(ow, attempt_id)).looked_over and len(await _left(api)) == 1
        await _rename_folder(ow, attempt_id)

        ow.clock.tick(hours=25)
        await minutes(ow, 1)

        assert await _left(api) == {}
        assert (await _note(ow, attempt_id)).folder_cleanup == "inbox_folder_renamed"
        assert not trashed(ow, own)

    async def test_the_files_kept_of_a_deleted_card_go_with_the_folder_too(self, ow, api):  # noqa: F811
        """The download is complete, so no look reads its folder: the cleanup does."""
        await ow.old_season((1,))
        torrent = await ow.pack((1, 2))
        attempt_id = await ow.full(torrent, (1, 2))
        await ow.one("drop", await ow.the_pack(), trash=False)
        assert (await act(ow, "delete_rule", torrent.bangumi_id, files=False)).status
        assert await _left(api) != {}
        await _rename_folder(ow, attempt_id)

        ow.clock.tick(hours=25)
        await minutes(ow, 1)

        assert await _left(api) == {}

    async def test_a_release_that_waits_in_a_renamed_folder_can_still_be_taken(self, ow, api):  # noqa: F811
        """Its episode still asks about it, and a move goes by the file's ID."""
        made = await _waiting_version(ow)
        await _rename_folder(ow, made["attempt"])
        for _ in range(3):
            ow.clock.tick(hours=25)
            await minutes(ow, 1)

        assert (await _note(ow, made["attempt"])).folder_cleanup == "inbox_folder_renamed"
        slot = await ow.slot()
        assert (await ow.op("replace", made["slot"], made["member"], slot.version)).result.value == "done"

    async def test_a_release_whose_rejection_was_given_up_goes_with_the_folder(self, ow, api):  # noqa: F811
        made = await _waiting_version(ow)
        op_id = await _stopped_reject(ow, made)
        assert (await _answer(api, kind="op", id=op_id, action="discard"))["result"] == "done"
        assert [f["file_id"] for f in (await _left(api)).values()] == [made["file"]]
        await _rename_folder(ow, made["attempt"])

        ow.clock.tick(hours=25)
        await minutes(ow, 1)

        assert await _left(api) == {}
        assert not trashed(ow, made["file"])

    async def test_a_folder_that_left_while_its_task_runs_is_looked_at_once(self, ow, api):  # noqa: F811
        await ow.old_season()
        torrent = await ow.pack()
        attempt_id = await ow.call("submit", torrent.id)
        await ow.sent(torrent.id)
        attempt = await ow.attempt(attempt_id)
        folder, task = attempt.inbox_folder_id, attempt.pikpak_task_id
        ow.drive.start_task(task)
        await _give_up(ow, attempt_id)
        ow.drive.nodes[folder].parent_id = ow.make("Personal")
        await minutes(ow, 1)

        looked = _reads(ow, folder, task)
        await minutes(ow, 6)

        assert _reads(ow, folder, task) == looked
        assert (await _note(ow, attempt_id)).folder_cleanup == "inbox_folder_relocated"

    async def test_a_crash_after_any_call_ends_the_same(self, tmp_path, owned):  # noqa: F811
        async def prepare(ow):  # noqa: F811
            attempt_id, own = await _hash_named_left(ow)
            await _give_up(ow, attempt_id)
            await _rename_folder(ow, attempt_id)
            return attempt_id, own

        async def after(ow, made, calls):  # noqa: F811
            ow.clock.tick(hours=25)
            await minutes(ow)
            assert (await _note(ow, made[0])).folder_cleanup == "inbox_folder_renamed", calls
            assert await ow.rows(CloudFile, CloudFile.file_id == made[1]) == [], calls
            assert not trashed(ow, made[1]), calls

        assert await crashes(tmp_path, owned, prepare, lambda o, _: minutes(o, 1), after) > 2


# 5: the root the task named


class TestADownloadGivenUpBeforeItsRootWasRead:
    async def _gone_task(self, ow) -> tuple[int, str, str]:  # noqa: F811
        """The task left PikPak's list while its root read ``not_visible``."""
        await ow.old_season((1,))
        torrent = await ow.pack((1, 2))
        attempt_id = await ow.call("submit", torrent.id)
        await ow.sent(torrent.id)
        attempt = await ow.attempt(attempt_id)
        task, root = attempt.pikpak_task_id, attempt.root_file_id
        ow.drive.finish_task(task, ow.arrived((1,)), root_name=torrent.name)
        ow.drive.tasks.pop(task)
        ow.drive.blind(root, times=2)
        await ow.call("advance", attempt_id)
        ow.clock.tick(minutes=31)
        await ow.call("advance", attempt_id)
        assert (await ow.attempt(attempt_id)).problem.value == "task_gone"
        await _give_up(ow, attempt_id)
        assert (await ow.attempt(attempt_id)).root_file_id is None
        return attempt_id, task, root

    async def test_its_files_are_its_own_once_a_look_reads_that_root(self, ow, api):  # noqa: F811
        attempt_id, task, root = await self._gone_task(ow)

        for _ in range(4):
            await minutes(ow, 1)

        shown = (await _left(api))[episode_file(1)]
        assert (shown["yours"], shown["can_trash"]) == (False, True)
        attempt, note = await ow.attempt(attempt_id), await _note(ow, attempt_id)
        assert (attempt.pikpak_task_id, attempt.root_file_id) == (task, root)
        assert (note.dropped_task, note.dropped_root, note.root_verified) == (None, None, True)
        assert (await _trash(api, shown))["trashed"] == 1
        assert trashed(ow, _id(ow, episode_file(1)))

    async def test_another_download_that_has_the_task_keeps_it(self, ow, api):  # noqa: F811
        attempt_id, task, root = await self._gone_task(ow)
        first = await ow.session.get(DownloadAttempt, attempt_id, populate_existing=True)
        ow.session.add(DownloadAttempt(info_hash=first.info_hash, account_key=first.account_key,
                                       state=AttemptState.ABANDONED, pikpak_task_id=task))
        await ow.session.commit()

        for _ in range(4):
            await minutes(ow, 1)

        assert (await _left(api))[episode_file(1)]["can_trash"]
        attempt = await ow.attempt(attempt_id)
        assert (attempt.pikpak_task_id, attempt.root_file_id) == (None, root)
        assert (await _note(ow, attempt_id)).dropped_task == task

    async def test_a_root_read_outside_the_folder_never_proves_anything(self, ow, api):  # noqa: F811
        """PikPak answered with a task of the owner's; they put its file in the folder later."""
        await ow.old_season()
        torrent = await ow.pack()
        attempt_id = await ow.call("submit", torrent.id)
        await ow.sent(torrent.id)
        attempt = await ow.attempt(attempt_id)
        folder, root = attempt.inbox_folder_id, attempt.root_file_id
        ow.drive.finish_task(attempt.pikpak_task_id, {episode_file(1): (SIZES[1], MKV)}, root_name=torrent.name)
        ow.drive.nodes[root].parent_id = ow.make("My Pack")
        await ow.call("advance", attempt_id)
        assert (await ow.attempt(attempt_id)).state is AttemptState.FAILED
        ow.drive.nodes[root].parent_id = folder
        await _give_up(ow, attempt_id)

        await minutes(ow, 4)

        shown = (await _left(api))[episode_file(1)]
        assert (shown["yours"], shown["can_trash"]) == (True, False)


# 7: an empty file


class TestAnEmptyFileOfTheTorrent:
    @pytest.mark.parametrize("named", [True, False])
    async def test_it_is_the_downloads_own(self, ow, api, named):  # noqa: F811
        """By the name it has in the torrent, or by the info-hash and its size."""
        await ow.old_season((1,))
        torrent = await ow.torrent("[A] Show [01-02]", {
            episode_file(1): SIZES[1], episode_file(2): SIZES[2], "empty.ass": 0}, salt="empty")
        name = "empty.ass" if named else torrent.hash
        attempt_id = await ow.call("submit", torrent.id)
        await ow.sent(torrent.id)
        ow.drive.finish_task((await ow.attempt(attempt_id)).pikpak_task_id, ow.arrived((1,)), root_name=torrent.name)
        await ow.call("advance", attempt_id)
        empty = ow.drive.put_file((await ow.attempt(attempt_id)).root_file_id, name, 0, "text/x-ssa")
        await _give_up(ow, attempt_id)

        await minutes(ow, 1)

        shown = (await _left(api))[name]
        assert (shown["file_id"], shown["size"], shown["yours"], shown["can_trash"]) == (empty, 0, False, True)
        assert (await _trash(api, shown))["trashed"] == 1
        assert trashed(ow, empty)
