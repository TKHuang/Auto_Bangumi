"""A rejection the owner may take back keeps the download's inbox folder, and
the version center says what each stopped op is for: a take-back is never
told as the restore of an old swap."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from module.domain.ledger_states import OpState, Seen
from module.domain.models.episode_version import EpisodeSlot
from module.domain.models.ledger import CloudFile, DownloadAttempt, OfficialTarget
from module.repositories.ledger import LedgerRepository
from module.services.attempt_note import InventoryNote
from module.services.downloader.cloud_drive import DriveError, WriteOutcomeUnknown
from module.services.ledger_executor import LedgerExecutor
from tests.fake_drive import Crash
from tests.test_ledger import test_u5a_api
from tests.test_ledger.test_u5a_api import episodes, two_waiting
from tests.test_ledger.test_u5a_fix1 import act
from tests.test_ledger.test_u5a_legacy_swaps import leftover_swap

ow = test_u5a_api.ow
api = test_u5a_api.api


async def the_episode(api, key: str = "E03") -> dict:
    return (await episodes(api))[key]


async def rejected(ow, api) -> tuple[str, int, str]:
    """B's release of E03 rejected from the inbox: its video's file ID, its
    attempt and the folder it left, now empty."""
    await two_waiting(ow)
    e3 = await the_episode(api)
    assert (await act(api, e3, "reject", e3["awaiting"][0])).json()["result"] == "done"
    (member,) = (await the_episode(api))["rejected"]
    file_id, attempt_id = member["file"]["file_id"], member["file"]["attempt_id"]
    folder = ow.drive.nodes[file_id].parent_id
    return file_id, attempt_id, folder


async def cleanup_days(ow, days: int = 3) -> None:
    for _ in range(days):
        await ow.call("clean_inbox_folders")
        ow.clock.tick(hours=25)


async def take_back(api):
    e3 = await the_episode(api)
    return await act(api, e3, "take-back", e3["rejected"][0])


async def the_note(ow, attempt_id: int) -> InventoryNote:
    (row,) = await ow.rows(DownloadAttempt, DownloadAttempt.id == attempt_id)
    return InventoryNote.read(row.problem_detail)


async def stopped(api) -> dict:
    (item,) = (await api.get("/api/v1/ledger/attention")).json()["ops"]
    return item


class TestTheCleanupKeepsWhatCanComeBack:
    async def test_a_tick_after_a_rejection_leaves_the_folder_and_the_take_back_works(self, ow, api):
        file_id, attempt_id, folder = await rejected(ow, api)

        await cleanup_days(ow)

        assert ow.drive._stat(folder).seen is Seen.LIVE
        assert (await the_note(ow, attempt_id)).folder_cleanup == ""
        assert (await the_episode(api))["rejected"][0]["can_take_back"] is True
        answer = await take_back(api)
        assert (answer.status_code, answer.json()["result"]) == (200, "done"), answer.json()
        assert ow.drive._stat(file_id).seen is Seen.LIVE and ow.drive.nodes[file_id].parent_id == folder
        assert len((await the_episode(api))["awaiting"]) == 1

    async def test_a_release_rejected_from_the_shelf_does_not_keep_its_folder(self, ow, api):
        file_id, attempt_id, _ = await rejected(ow, api)
        assert (await take_back(api)).json()["result"] == "done"
        for action, group in (("replace", "awaiting"), ("switch", "shelf"), ("reject", "shelf")):
            current = await the_episode(api)
            answer = await act(api, current, action, current[group][0])
            assert answer.json()["result"] == "done", answer.json()
        folder = (await ow.attempt(attempt_id)).inbox_folder_id

        await cleanup_days(ow)

        assert ow.drive.nodes[file_id].trashed and ow.drive._stat(folder).seen is Seen.TRASHED


class TestAFolderThatIsGone:
    async def test_one_the_cleanup_trashed_before_is_not_offered_and_says_why(self, ow, api):
        _, attempt_id, folder = await rejected(ow, api)
        ow.drive.nodes[folder].trashed = True
        row = await ow.attempt(attempt_id)
        note = InventoryNote.read(row.problem_detail)
        note.folder_cleanup = "trashed"
        await LedgerRepository(ow.session).set_attempt_problem(attempt_id, row.problem, note.text(),
                                                               row.next_check_at)
        await ow.session.commit()

        (member,) = (await the_episode(api))["rejected"]
        assert (member["can_take_back"], member["folder_gone"]) == (False, True)
        before = list(ow.drive.write_calls)
        answer = await take_back(api)
        assert (answer.status_code, answer.json()["code"]) == (422, "download_folder_cleaned")
        assert ow.drive.write_calls == before

    async def test_one_the_owner_trashed_is_not_offered_once_the_cleanup_saw_it(self, ow, api):
        _, _, folder = await rejected(ow, api)
        ow.drive.nodes[folder].trashed = True

        await cleanup_days(ow, 1)

        (member,) = (await the_episode(api))["rejected"]
        assert (member["can_take_back"], member["folder_gone"]) == (False, True)


class TestATakeBackThatDoesNotFinish:
    async def test_a_folder_trashed_before_the_untrash_stops_it_for_the_owner(self, ow, api):
        file_id, _, folder = await rejected(ow, api)
        ow.drive.nodes[folder].trashed = True

        answer = await take_back(api)

        assert answer.json()["result"] == "needs_owner", answer.json()
        item = await stopped(api)
        assert (item["purpose"], item["error_code"]) == ("take_back", "download_folder_gone")
        assert not [name for name, _ in ow.drive.write_calls if name == "untrash"]
        ow.drive.nodes[folder].trashed = False
        retried = await api.post(f"/api/v1/ledger/ops/{item['op_id']}/retry")
        assert retried.json()["result"] == "done", retried.json()
        assert ow.drive._stat(file_id).seen is Seen.LIVE

    async def test_one_stopped_on_a_name_is_a_take_back_and_retry_finishes_it(self, ow, api):
        file_id, _, folder = await rejected(ow, api)
        mine = ow.drive.put_file(folder, ow.drive.nodes[file_id].name, size=1)

        answer = await take_back(api)

        assert answer.json()["result"] == "needs_owner", answer.json()
        item = await stopped(api)
        assert (item["purpose"], item["actions"], item["name_taken"]) == (
            "take_back", ["retry", "discard"], ow.drive.nodes[file_id].name)
        await cleanup_days(ow)
        assert ow.drive._stat(folder).seen is Seen.LIVE and ow.drive.nodes[file_id].trashed
        ow.drive.vanish(mine)
        retried = await api.post(f"/api/v1/ledger/ops/{item['op_id']}/retry")
        assert retried.json()["result"] == "done", retried.json()
        assert ow.drive._stat(file_id).seen is Seen.LIVE

    async def test_a_refused_untrash_is_a_take_back(self, ow, api):
        await rejected(ow, api)

        async def refuse(_file_id):
            raise DriveError("403")

        ow.drive.untrash = refuse
        assert (await take_back(api)).json()["result"] == "needs_owner"
        assert (await stopped(api))["purpose"] == "take_back"

    async def test_a_crash_after_the_untrash_is_read_back_not_sent_again(self, ow, api):
        file_id, _, folder = await rejected(ow, api)
        untrash = ow.drive.untrash

        async def crash(target):
            await untrash(target)
            raise Crash("the process stopped after PikPak untrashed the file")

        ow.drive.untrash = crash
        try:
            await take_back(api)
        except Crash:
            await ow.session.rollback()
        ow.drive.untrash = untrash
        await cleanup_days(ow, 1)
        await ow.tidy_pass()

        assert (await ow.ops())[-1].state is OpState.COMMITTED
        assert ow.drive.nodes[file_id].parent_id == folder and ow.drive._stat(file_id).seen is Seen.LIVE
        assert [name for name, _ in ow.drive.write_calls].count("untrash") == 1

    async def test_an_unanswered_untrash_keeps_the_folder_until_it_lands(self, ow, api):
        file_id, _, folder = await rejected(ow, api)
        untrash = ow.drive.untrash

        async def unanswered(_file_id):
            raise WriteOutcomeUnknown("PikPak timed out")

        ow.drive.untrash = unanswered
        assert (await take_back(api)).status_code == 202
        ow.drive.untrash = untrash
        await cleanup_days(ow)
        assert ow.drive._stat(folder).seen is Seen.LIVE
        await untrash(file_id)
        await ow.tidy_pass()
        assert (await ow.ops())[-1].state is OpState.COMMITTED


class TestAStoppedOneTheOwnerGivesUp:
    """A take-back that cannot finish ends when the owner says so: it holds
    no file any more, so the card can be changed or deleted."""

    async def test_a_download_folder_that_never_comes_back(self, ow, api):
        file_id, _, folder = await rejected(ow, api)
        ow.drive.nodes[folder].trashed = True
        await take_back(api)
        item = await stopped(api)
        before = list(ow.drive.write_calls)

        assert item["actions"] == ["retry", "discard"]
        answer = await api.post(f"/api/v1/ledger/ops/{item['op_id']}/discard")

        assert (answer.status_code, answer.json()["result"]) == (200, "done"), answer.json()
        assert (await ow.ops())[-1].state is OpState.ROLLED_BACK
        assert ow.drive.write_calls == before and ow.drive.nodes[file_id].trashed
        assert (await api.get("/api/v1/ledger/attention")).json()["ops"] == []
        episode = await the_episode(api)
        assert (len(episode["rejected"]), episode["awaiting"]) == (1, [])
        assert [f.op_id for f in await ow.rows(CloudFile, CloudFile.file_id == file_id)] == [None]

    async def test_a_name_that_stays_taken_and_a_later_take_back_works(self, ow, api):
        file_id, _, folder = await rejected(ow, api)
        mine = ow.drive.put_file(folder, ow.drive.nodes[file_id].name, size=1)
        await take_back(api)
        item = await stopped(api)

        assert (await api.post(f"/api/v1/ledger/ops/{item['op_id']}/discard")).json()["result"] == "done"
        ow.drive.vanish(mine)

        assert (await take_back(api)).json()["result"] == "done"
        assert ow.drive._stat(file_id).seen is Seen.LIVE

    async def test_never_while_its_request_may_still_run(self, ow, api):
        file_id, _, _ = await rejected(ow, api)
        untrash = ow.drive.untrash

        async def unanswered(_file_id):
            raise WriteOutcomeUnknown("PikPak timed out")

        ow.drive.untrash = unanswered
        await take_back(api)
        for _ in range(5):
            await ow.tidy_pass()
        item = await stopped(api)

        assert (item["error_code"], item["actions"]) == ("write_unconfirmed", ["retry"])
        answer = await api.post(f"/api/v1/ledger/ops/{item['op_id']}/discard")
        assert (answer.status_code, answer.json()["code"]) == (422, "cannot_discard")
        await untrash(file_id)
        assert (await ow.ops())[-1].state is OpState.NEEDS_OWNER

    async def test_a_crash_after_the_decision_ends_it_on_a_tick(self, ow, api, monkeypatch):
        _, _, folder = await rejected(ow, api)
        ow.drive.nodes[folder].trashed = True
        await take_back(api)
        item = await stopped(api)
        end = LedgerExecutor._rolled_back

        async def crash(*_):
            raise Crash("the process stopped before the op ended")

        monkeypatch.setattr(LedgerExecutor, "_rolled_back", crash)
        with pytest.raises(Crash):
            await api.post(f"/api/v1/ledger/ops/{item['op_id']}/discard")
        await ow.session.rollback()
        monkeypatch.setattr(LedgerExecutor, "_rolled_back", end)
        await ow.tidy_pass()

        assert (await ow.ops())[-1].state is OpState.ROLLED_BACK

    async def test_the_restore_of_an_old_swap_frees_the_episode_and_can_be_asked_again(self, ow, api):
        swap, slot_id, _, old = await leftover_swap(ow)
        untrash = ow.drive.untrash

        async def refuse(_file_id):
            raise DriveError("403")

        ow.drive.untrash = refuse
        await api.post(f"/api/v1/ledger/legacy-swaps/{swap}/restore")
        item = await stopped(api)
        assert (item["purpose"], item["actions"]) == ("legacy_restore", ["retry", "discard"])

        answer = await api.post(f"/api/v1/ledger/ops/{item['op_id']}/discard")

        assert (answer.status_code, answer.json()["result"]) == (200, "done"), answer.json()
        assert [s.op_id for s in await ow.rows(EpisodeSlot, EpisodeSlot.id == slot_id)] == [None]
        assert await ow.session.scalar(select(OfficialTarget).where(OfficialTarget.slot_id == slot_id)) is None
        await ow.session.commit()
        assert ow.drive.nodes[old].trashed
        ow.drive.untrash = untrash
        again = await api.post(f"/api/v1/ledger/legacy-swaps/{swap}/restore")
        assert again.json()["result"] == "done", again.json()


class TestEveryOpSaysWhatItIsFor:
    async def test_the_restore_of_an_old_swap_is_not_a_take_back(self, ow, api):
        swap, slot_id, _, _ = await leftover_swap(ow)

        async def unanswered(_file_id):
            raise WriteOutcomeUnknown("PikPak timed out")

        ow.drive.untrash = unanswered
        await api.post(f"/api/v1/ledger/legacy-swaps/{swap}/restore")
        for _ in range(5):
            await ow.tidy_pass()

        assert (await stopped(api))["purpose"] == "legacy_restore"
        detail = (await api.get(f"/api/v1/ledger/versions/{slot_id}")).json()
        assert [op["purpose"] for op in detail["ops"]] == ["legacy_restore"]
