"""Regressions of the sixth U3 review round (2026-12-03): the five groups
the three seats proved on the owner's exits (verify R6 #1-#2, sol R6 P1-1,
P1-2 and P2, grok R6 P1-1 and P1-2), against FakeDrive playing PikPak and,
for the task rows, the real ``PikPakDrive`` projection. Every inbox call
runs as a checked entry under AB_STRICT_MUTATIONS. No test reaches the
network."""

import pytest

from module.concurrency.mutation import mutation
from module.domain.ledger_states import AttemptProblem, AttemptState
from module.services.downloader.cloud_drive import CONFIRMED_GONE, DriveError, TaskState
from module.services.downloader.pikpak.drive import task_state
from module.services.inbox import (
    TASK_MATCHED,
    TASK_NAMED,
    TASK_OTHER_HASH,
    TASK_UNIDENTIFIABLE,
    InventoryNote,
    task_identity,
)
from tests.fake_drive import Task
from tests.inbox_helpers import Inbox, ledger_session
from tests.test_ledger.test_u3_review_round4 import (
    EP,
    duplicate_while,
    forgets,
    hand_back,
    note_of,
    own_early_failure,
    start,
)
from tests.test_ledger.test_u3_review_round5 import (
    drop_unproven,
    foreign_in_my_pack,
    lost_reply,
)

HASH = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
async def ib(tmp_path):
    async with ledger_session(tmp_path / "round6.db") as session:
        yield Inbox(session)


def root_404_after_first_read(ib, monkeypatch, root):
    """The root reads as the drive has it once, then 404 (PikPak's brief
    ``file_not_found``)."""
    real = ib.drive.stat
    reads = []

    async def stat(file_id):
        found = await real(file_id)
        if file_id == root:
            found = CONFIRMED_GONE if reads else found
            reads.append(found.seen)
        return found

    monkeypatch.setattr(ib.drive, "stat", stat)
    return reads


async def two_drops(ib, monkeypatch):
    """Two failed attempts that let go of one task before its root
    appeared (PikPak handed the task back to the second send), the root
    then live in the first attempt's folder."""
    torrent, first, task_id = await own_early_failure(ib)
    root = note_of(first).dropped_root
    hand_back(ib, task_id)
    second = await start(ib, torrent)
    assert await ib.call("advance", second.id) is AttemptState.FAILED
    second = await ib.attempt(second.id)
    assert note_of(second).dropped_task == task_id
    ib.drive._add(first.inbox_folder_id, EP, file_id=root, is_folder=False, size=700)
    bait = ib.drive.put_file(first.inbox_folder_id, "keep-me.mkv", size=50)
    return torrent, task_id, root, bait, first, second


class TestOneReadOutsideTheInboxIsProofForGood:
    """Verify R6 #1, grok R6 P1-2, sol R6 P2: the proof re-read the root
    and a 404 dropped it; another attempt's folder of ``<inbox>/a`` was
    taken for someone else's; a root trashed from the account's top level
    (``parent_id=""``) was taken for one with no parent given."""

    @pytest.mark.parametrize("where", ["live_at_top", "trashed_in_my_pack", "trashed_at_top"])
    async def test_a_404_after_the_proof_never_takes_it_back(self, ib, monkeypatch, where):
        _, failed, task_id = await own_early_failure(ib)
        root = note_of(failed).dropped_root
        parent = "" if where.endswith("top") else ib.drive.put_folder("", "My Pack")
        ib.drive._add(parent, EP, file_id=root, is_folder=False, size=700)
        if where.startswith("trashed"):
            await ib.drive.trash(root)
        reads = root_404_after_first_read(ib, monkeypatch, root)
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert len(reads) == 1
        note = note_of(await ib.attempt(failed.id))
        assert (note.proven_foreign, note.dropped_task, note.dropped_root) == (True, task_id, root)
        before = len(ib.drive.calls)
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert len(ib.drive.calls) == before
        assert await ib.call("list_forgettable_error_tasks") == []
        assert forgets(ib) == [] and task_id in ib.drive.tasks

    async def test_the_attempt_exit_marks_from_its_one_read(self, ib, monkeypatch):
        _, failed, task_id = await own_early_failure(ib)
        root = note_of(failed).dropped_root
        ib.drive._add("", EP, file_id=root, is_folder=False, size=700)
        reads = root_404_after_first_read(ib, monkeypatch, root)
        assert not await ib.call("forget_unverified_task", failed.id)
        assert len(reads) == 1 and note_of(await ib.attempt(failed.id)).proven_foreign
        assert not await ib.call("forget_unverified_task", failed.id)
        assert forgets(ib) == []

    async def test_another_attempts_folder_proves_nothing_and_the_owner_forgets(self, ib, monkeypatch):
        torrent, task_id, root, bait, first, second = await two_drops(ib, monkeypatch)
        assert [t.task_id for t in await ib.call("list_forgettable_error_tasks")] == [task_id]
        assert await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == [task_id]
        for attempt in (first, second):
            note = note_of(await ib.attempt(attempt.id))
            assert (note.proven_foreign, note.dropped_task, note.forgotten_task) == (False, None, task_id)
        assert ib.drive.live(root).parent_id == first.inbox_folder_id
        assert ib.drive.live(bait).parent_id == first.inbox_folder_id
        assert ib.drive.write_calls == [call for call in ib.drive.write_calls if call[0] != "trash"]
        assert (await start(ib, torrent)).state is AttemptState.DOWNLOADING

    async def test_the_attempt_exit_refuses_a_sibling_folder_without_proof(self, ib, monkeypatch):
        _, task_id, _, _, first, second = await two_drops(ib, monkeypatch)
        assert not await ib.call("forget_unverified_task", second.id)
        assert not note_of(await ib.attempt(second.id)).proven_foreign
        assert await ib.call("forget_unverified_task", first.id)
        assert forgets(ib) == [task_id]

    async def test_an_answer_rooted_in_another_attempts_folder_is_not_foreign(self, ib):
        torrent, first, task_id = await own_early_failure(ib)
        root = note_of(first).dropped_root
        ib.drive._add(first.inbox_folder_id, EP, file_id=root, is_folder=False, size=700)
        hand_back(ib, task_id)
        retry = await start(ib, torrent)
        note = note_of(retry)
        assert (retry.state, retry.problem) == (AttemptState.FAILED, AttemptProblem.UNMATCHED_FILES)
        assert (note.dropped_task, note.dropped_root, note.proven_foreign) == (task_id, root, False)

    async def test_a_root_found_in_another_attempts_folder_while_downloading_is_not_foreign(self, ib):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        task_id, root = attempt.pikpak_task_id, attempt.root_file_id
        other = await start(ib, await ib.torrent("[A] Show - 12 [1080p].mkv", length=800))
        ib.drive._add(other.inbox_folder_id, EP, file_id=root, is_folder=False, size=700)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        note = note_of(await ib.attempt(attempt.id))
        assert (note.dropped_task, note.dropped_root, note.proven_foreign) == (task_id, root, False)

    async def test_a_root_found_at_the_top_level_while_downloading_is_foreign(self, ib):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        ib.drive._add("", EP, file_id=attempt.root_file_id, is_folder=False, size=700)
        assert await ib.call("advance", attempt.id) is AttemptState.FAILED
        assert note_of(await ib.attempt(attempt.id)).proven_foreign


class TestTheIdExitChecksEveryKnownRoot:
    """Sol R6 P1-2, grok R6 P1-1: the ID exit skipped the root an attempt
    kept when the task list named none, and refused every live root, even
    one in the very folder the lost send went to."""

    async def test_a_kept_root_live_in_my_pack_is_read_and_proven(self, ib):
        _, failed, task_id = await own_early_failure(ib)
        root = note_of(failed).dropped_root
        ib.drive.tasks[task_id].root_file_id = None
        ib.drive._add(ib.drive.put_folder("", "My Pack"), EP, file_id=root, is_folder=False, size=700)
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert ("stat", (root,)) in ib.drive.calls
        assert note_of(await ib.attempt(failed.id)).proven_foreign
        assert forgets(ib) == [] and task_id in ib.drive.tasks

    async def test_roots_that_disagree_refuse(self, ib):
        _, failed, task_id = await own_early_failure(ib)
        ib.drive.tasks[task_id].root_file_id = ib.drive.new_id("F")
        assert note_of(failed).dropped_root != ib.drive.tasks[task_id].root_file_id
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == []

    async def test_a_kept_root_gone_is_forgotten(self, ib):
        _, failed, task_id = await own_early_failure(ib)
        ib.drive.tasks[task_id].root_file_id = None
        assert await ib.call("forget_error_task_by_id", task_id)
        assert note_of(await ib.attempt(failed.id)).forgotten_task == task_id

    async def test_a_lost_send_whose_root_lands_in_its_folder_is_forgotten_files_kept(self, ib, monkeypatch):
        torrent, first, task_id = await lost_reply(ib, monkeypatch)
        root = ib.drive.new_id("F")
        ib.drive.tasks[task_id].root_file_id = root
        ib.drive._add(first.inbox_folder_id, EP, file_id=root, is_folder=False, size=700)
        bait = ib.drive.put_file(first.inbox_folder_id, "keep-me.mkv", size=40)
        retry = await start(ib, torrent)
        assert "forget_error_task_by_id(task_id)" in note_of(retry).message
        assert [t.task_id for t in await ib.call("list_forgettable_error_tasks")] == [task_id]
        assert await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == [task_id]
        assert ib.drive.live(root).parent_id == ib.drive.live(bait).parent_id == first.inbox_folder_id
        assert (await start(ib, torrent)).state is AttemptState.DOWNLOADING
        assert not await ib.call("forget_error_task_by_id", task_id)

    @pytest.mark.parametrize("state", [AttemptState.DOWNLOADING, AttemptState.INVENTORYING, AttemptState.COMPLETE])
    async def test_a_root_in_the_folder_of_an_attempt_under_way_or_complete_refuses(self, ib, monkeypatch, state):
        _, first, task_id = await lost_reply(ib, monkeypatch)
        busy = await start(ib, await ib.torrent("[A] Show - 12 [1080p].mkv", length=800))
        async with mutation():
            row = await ib.repo.get_attempt(busy.id)
            row.state = state
        await ib.session.commit()
        root = ib.drive.new_id("F")
        ib.drive.tasks[task_id].root_file_id = root
        ib.drive._add(busy.inbox_folder_id, EP, file_id=root, is_folder=False, size=700)
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == [] and not note_of(await ib.attempt(first.id)).proven_foreign

    async def test_a_root_in_the_inbox_itself_refuses(self, ib, monkeypatch):
        _, first, task_id = await lost_reply(ib, monkeypatch)
        inbox_a = ib.drive.live(first.inbox_folder_id).parent_id
        root = ib.drive.new_id("F")
        ib.drive.tasks[task_id].root_file_id = root
        ib.drive._add(inbox_a, EP, file_id=root, is_folder=False, size=700)
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == []

    async def test_a_root_whose_folders_cannot_be_read_refuses(self, ib, monkeypatch):
        _, first, task_id = await lost_reply(ib, monkeypatch)
        root = ib.drive.new_id("F")
        ib.drive.tasks[task_id].root_file_id = root
        ib.drive._add(first.inbox_folder_id, EP, file_id=root, is_folder=False, size=700)
        ib.drive.blind(first.inbox_folder_id)
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == []


class TestTheOwnerCanTellTasksApart:
    """Sol R6 P1-1 and P2: the task rows lost their name and source, so two
    rootless failed tasks looked alike; and an old dropped task's hint hid
    the new exit."""

    def test_the_adapter_keeps_name_source_and_hash(self):
        base32 = "AERUKZ4JVPG66AJDIVTYTK6N54ASGRLH"
        rows = {
            "magnet": {"id": "VP1", "phase": "PHASE_TYPE_ERROR", "name": " Show 03 ", "file_name": "x",
                       "params": {"url": f"magnet:?xt=urn:btih:{HASH.upper()}&dn=Show"}},
            "base32": {"id": "VP2", "phase": "PHASE_TYPE_ERROR", "file_name": "Show 04.mkv",
                       "params": {"url": f"magnet:?xt=urn:btih:{base32}"}},
            "web": {"id": "VP3", "phase": "PHASE_TYPE_ERROR", "name": "",
                    "params": {"url": "https://user:pw@mikan.invalid/D/x.torrent?passkey=s3cret&a=1"}},
            "bare": {"id": "VP4", "phase": "PHASE_TYPE_ERROR", "params": {"url": 7}},
        }
        found = {key: task_state(row) for key, row in rows.items()}
        assert (found["magnet"].name, found["magnet"].info_hash) == ("Show 03", HASH)
        assert found["magnet"].source_url.startswith("magnet:?xt=urn:btih:")
        assert (found["base32"].name, found["base32"].info_hash) == ("Show 04.mkv", HASH)
        assert found["web"].source_url == "https://mikan.invalid/D/x.torrent?passkey=***&a=1"
        assert (found["web"].name, found["web"].info_hash) == (None, None)
        assert (found["bare"].name, found["bare"].source_url, found["bare"].info_hash) == (None, None, None)
        assert task_state({"id": "VP5", "phase": "PHASE_TYPE_ERROR"}) == TaskState("VP5", "error", None, None, "")

    async def test_the_list_puts_the_torrents_task_first_and_says_how_it_knows(self, ib, monkeypatch):
        torrent, _, task_id = await lost_reply(ib, monkeypatch)
        ib.drive.tasks["T_OTHER"] = Task("T_OTHER", "magnet:?xt=urn:btih:" + "b" * 40, "", phase="error")
        ib.drive.tasks["T_BARE"] = Task("T_BARE", "", "", phase="error")
        ib.drive.tasks["T_NAMED"] = Task("T_NAMED", "", "", phase="error", name="Unrelated archive")
        listed = await ib.call("list_forgettable_error_tasks", torrent.hash)
        assert listed[0].task_id == task_id and listed[0].source_url == torrent.url
        kinds = {task.task_id: await ib.call("error_task_identity", task, torrent.hash) for task in listed}
        assert kinds == {task_id: TASK_MATCHED, "T_OTHER": TASK_OTHER_HASH, "T_BARE": TASK_UNIDENTIFIABLE,
                         "T_NAMED": TASK_NAMED}
        assert {t.task_id for t in await ib.call("list_forgettable_error_tasks")} == set(kinds)

    def test_a_magnet_task_matches_by_its_hash(self):
        task = TaskState("T", "error", None, None, info_hash=HASH)
        assert task_identity(task, HASH.upper()) == TASK_MATCHED
        assert task_identity(task, None) == TASK_UNIDENTIFIABLE

    async def test_a_stale_dropped_task_never_hides_the_new_exit(self, ib, monkeypatch):
        torrent, failed, old = await own_early_failure(ib)
        del ib.drive.tasks[old]
        real = ib.drive.submit

        async def lost(url, folder_id):
            ib.drive.submit = real
            await real(url, folder_id)
            raise DriveError("PikPak POST files: the reply timed out")

        ib.drive.submit = lost
        unknown = await start(ib, torrent)
        new = next(t for t in ib.drive.tasks)
        ib.drive.tasks[new].root_file_id = None
        ib.drive.fail_task(new, "torrent has no seeds")
        ib.clock.tick(minutes=31)
        await ib.call("run_once")
        assert note_of(await ib.attempt(unknown.id)).message.startswith("submit_outcome_unknown")
        duplicate_while(ib, monkeypatch, new)
        message = note_of(await start(ib, torrent)).message
        assert f"forget_unverified_task({failed.id})" in message
        assert "list_forgettable_error_tasks()" in message and "forget_error_task_by_id(task_id)" in message
        assert message.index("forget_unverified_task") < message.index("list_forgettable_error_tasks")
        assert await ib.call("forget_error_task_by_id", new)
        assert (await start(ib, torrent)).state is AttemptState.DOWNLOADING


def rekey(ib, old, task_id):
    task = ib.drive.tasks.pop(old)
    task.task_id = task_id
    ib.drive.tasks[task_id] = task


class TestANoteIsFoundByItsJson:
    """Verify R6 #2, sol R6 P2: a task ID with ``\\`` or ``"`` is escaped in
    the note's JSON, so the account-wide lookup missed its own proof."""

    @pytest.mark.parametrize("task_id", ["T%_\\actual", 'VPraw"id', "VPrawéid", "T\u2028x"])
    async def test_the_proof_holds_for_every_exit(self, ib, monkeypatch, task_id):
        torrent, old, root = await foreign_in_my_pack(ib)
        rekey(ib, old, task_id)
        hand_back(ib, task_id)
        proven = await start(ib, torrent)
        assert (note_of(proven).dropped_task, note_of(proven).proven_foreign) == (task_id, True)
        async with mutation():
            hit = [a.id for a in await ib.repo.attempts_noting(ib.drive.account_key, task_id)]
        assert hit == [proven.id]
        alias = await drop_unproven(ib, torrent, task_id, root)
        ib.drive.vanish(root)
        duplicate_while(ib, monkeypatch, task_id)
        assert "unverified_dropped_task" not in note_of(await start(ib, torrent)).message
        assert await ib.call("list_forgettable_error_tasks") == []
        assert not await ib.call("forget_unverified_task", alias.id)
        assert not await ib.call("forget_error_task_by_id", task_id)
        assert forgets(ib) == [] and task_id in ib.drive.tasks

    async def test_a_like_wildcard_still_matches_only_itself(self, ib):
        torrent, old, root = await foreign_in_my_pack(ib)
        rekey(ib, old, "T%_actual")
        hand_back(ib, "T%_actual")
        proven = await start(ib, torrent)
        async with mutation():
            assert [a.id for a in await ib.repo.attempts_noting(ib.drive.account_key, "TXZactual")] == []
            assert [a.id for a in await ib.repo.attempts_noting(ib.drive.account_key, "%_actual")] == []
            assert [a.id for a in await ib.repo.attempts_noting(ib.drive.account_key, "T%_actual")] == [proven.id]

    async def test_an_ascii_escaped_note_is_found(self, ib):
        torrent = await ib.torrent(EP, length=700)
        attempt = await start(ib, torrent)
        note = InventoryNote(dropped_task="VPrawéid", proven_foreign=True)
        async with mutation():
            row = await ib.repo.get_attempt(attempt.id)
            row.problem_detail = note.text().replace("é", "\\u00e9")
        await ib.session.commit()
        async with mutation():
            assert [a.id for a in await ib.repo.attempts_noting(ib.drive.account_key, "VPrawéid")] == [attempt.id]
