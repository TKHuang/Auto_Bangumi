"""Regressions of the second U2 review round (2026-12-03): a two-node parent
loop, a finished task with no file, a parent moved away while
``ensure_folder`` runs, an unrelated odd name at the root, and ``stat``
answers that carry an error code they should not.

The real pikpakapi client over ``httpx.MockTransport``, as in
``test_pikpak_drive_guards.py``; no test reaches the network.
"""

from __future__ import annotations

import pytest

from module.domain.ledger_states import Seen
from module.services.downloader.cloud_drive import DriveError
from tests.fake_drive import FakeDrive
from tests.test_services import test_pikpak_drive_guards as guards
from tests.test_services.test_pikpak_drive_guards import Cloud, node, task_row

NBSP = "\u00a0"
cloud = guards.cloud
drive = guards.drive


class TestALoopThroughTheFolderReachedIsNone:
    async def test_a_file_and_folder_that_are_each_others_parent(self, cloud, drive):
        cloud.file("F", "D", "a.mkv")
        cloud.folder("D", "F", "loop")
        assert await drive.is_under("F", "D") is None

    async def test_a_loop_above_the_file(self, cloud, drive):
        cloud.file("F_CYCLE", "D_A", "a.mkv")
        cloud.folder("D_A", "D_B", "a")
        cloud.folder("D_B", "D_A", "b")
        assert await drive.is_under("F_CYCLE", "D_B") is None

    async def test_fake_drive_as_pikpak(self):
        fake = FakeDrive()
        folder = fake.put_folder("", "loop")
        file_id = fake.put_file(folder, "a.mkv")
        fake.nodes[folder].parent_id = file_id
        assert await fake.is_under(file_id, folder) is None


class TestAFinishedTaskNamesItsFile:
    @pytest.fixture
    def folder(self, cloud):
        cloud.folder("R", "", "inbox")
        cloud.file("F1", "R", "a.mkv")
        return cloud

    @pytest.mark.parametrize("root", [None, "", "missing"], ids=["null", "empty", "missing"])
    async def test_a_finished_task_without_a_file_raises(self, folder, drive, root):
        row = task_row("T1", root)
        if root == "missing":
            del row["file_id"]
        folder.tasks = [[task_row("T0", "F1"), row]]
        with pytest.raises(DriveError, match="finished task T1"):
            await drive.tasks_in("R")
        with pytest.raises(DriveError):
            await drive.task("T0")

    @pytest.mark.parametrize("phase", ["PHASE_TYPE_PENDING", "PHASE_TYPE_RUNNING", "PHASE_TYPE_ERROR"])
    async def test_an_unfinished_task_may_have_no_file(self, folder, drive, phase):
        folder.tasks = [[task_row("T0", "F1"), task_row("T1", None, phase)]]
        assert [t.task_id for t in await drive.tasks_in("R")] == ["T0"]
        assert (await drive.task("T1")).root_file_id is None
        folder.tasks = [[task_row("T1", 7, phase)]]
        with pytest.raises(DriveError):
            await drive.task("T1")


class TestEnsureFolderReadsTheChainAgain:
    @pytest.fixture
    def tree(self, cloud):
        cloud.folder("D_LIB", "", "Bangumi")
        cloud.folder("D_IN", "", "Bangumi-dev-inbox")
        cloud.folder("D_A", "D_IN", "a")
        return cloud

    def move_inbox_into_library(self, cloud: Cloud) -> None:
        cloud.nodes["D_IN"].update(parent_id="D_LIB", name="Relocated dev inbox")

    async def test_a_parent_moved_into_the_library_before_a_make_is_never_written_in(self, tree, drive):
        def move_then_list(params, _body):
            if params.get("parent_id") == "D_A":
                self.move_inbox_into_library(tree)
            return None

        tree.answer("GET", "files", move_then_list)
        with pytest.raises(DriveError, match="not the live folder"):
            await drive.ensure_folder("/Bangumi-dev-inbox/a/583")
        assert ("POST", "files") not in tree.paths()

    async def test_a_parent_moved_away_after_the_last_level_was_found_is_never_answered(self, tree, drive):
        def move_then_read(_params, _body):
            self.move_inbox_into_library(tree)
            return None

        tree.answer("GET", "files/D_A", move_then_read)
        with pytest.raises(DriveError, match="not the live folder"):
            await drive.ensure_folder("/Bangumi-dev-inbox/a")

    async def test_an_unmoved_chain_answers(self, tree, drive):
        assert await drive.ensure_folder("/Bangumi-dev-inbox/a") == "D_A"
        made = await drive.ensure_folder("/Bangumi-dev-inbox/a/583")
        assert tree.nodes[made]["parent_id"] == "D_A"


class TestAnUnrelatedOddNameDoesNotStopEnsureFolder:
    @pytest.mark.parametrize("odd", [f"Personal note{NBSP}", "Personal note ", " notes", "."])
    async def test_the_inbox_is_still_found(self, cloud, drive, odd):
        cloud.folder("D_IN", "", "Bangumi-dev-inbox")
        cloud.file("F_NOTE", "", odd)
        assert await drive.ensure_folder("/Bangumi-dev-inbox") == "D_IN"
        cloud.folder("D_ODD", "D_IN", odd)
        made = await drive.ensure_folder("/Bangumi-dev-inbox/7")
        assert cloud.nodes[made]["parent_id"] == "D_IN"

    @pytest.mark.parametrize("odd", [f"Bangumi-dev-inbox{NBSP}", " Bangumi-dev-inbox", "Bangumi-dev-inbox ",
                                     "a/b"])
    async def test_a_name_that_may_be_the_one_looked_for_still_raises(self, cloud, drive, odd):
        cloud.folder("D_IN", "", "Bangumi-dev-inbox")
        cloud.folder("D_ODD", "", odd)
        with pytest.raises(DriveError, match="in full"):
            await drive.ensure_folder("/Bangumi-dev-inbox/7")
        assert ("POST", "files") not in cloud.paths()

    @pytest.mark.parametrize("broken", ["no_id", "trashed", "no_trashed", "elsewhere"])
    async def test_an_odd_name_on_an_unclear_entry_still_raises(self, cloud, drive, broken):
        cloud.folder("D_IN", "", "Bangumi-dev-inbox")
        odd = node("F_NOTE", "", f"Personal note{NBSP}")
        if broken == "no_id":
            del odd["id"]
        elif broken == "trashed":
            odd["trashed"] = True
        elif broken == "no_trashed":
            del odd["trashed"]
        else:
            odd["parent_id"] = "D_ELSEWHERE"
        cloud.pages[""] = [{"files": [cloud.nodes["D_IN"], odd], "next_page_token": ""}]
        with pytest.raises(DriveError, match="in full"):
            await drive.ensure_folder("/Bangumi-dev-inbox")

    @pytest.mark.parametrize("method", ["walk", "children"])
    async def test_a_listing_with_an_odd_name_is_still_not_exhaustive(self, cloud, drive, method):
        cloud.folder("R", "", "inbox")
        cloud.file("F_NOTE", "R", f"Personal note{NBSP}")
        assert not (await getattr(drive, method)("R")).exhaustive


class TestStatWithAnErrorCodeIsNotBelieved:
    @pytest.mark.parametrize("answer,seen", [
        ((200, node("F1", "D1", "a.mkv", error_code=16)), Seen.NOT_VISIBLE),
        ((200, node("F1", "D1", "a.mkv", error_code="16")), Seen.NOT_VISIBLE),
        ((200, node("F1", "D1", "a.mkv", trashed=True, error_code=16)), Seen.NOT_VISIBLE),
        ((200, node("F1", "D1", "a.mkv", error_code=0)), Seen.LIVE),
        ((200, node("F1", "D1", "a.mkv", error_code=None)), Seen.LIVE),
        ((404, {"error": "file_not_found", "error_code": None}), Seen.NOT_VISIBLE),
        ((404, {"error": "file_not_found"}), Seen.CONFIRMED_GONE),
        ((404, {"error": "file_not_found", "error_code": 5}), Seen.CONFIRMED_GONE),
        ((400, {"error": "file_in_recycle_bin", "error_code": None}), Seen.NOT_VISIBLE),
        ((400, {"error": "file_in_recycle_bin"}), Seen.TRASHED),
    ], ids=["200_16", "200_str16", "200_trashed_16", "200_0", "200_null", "404_null", "404_none", "404_5",
            "400_null", "400_none"])
    async def test_only_a_plain_answer_decides(self, cloud, drive, answer, seen):
        cloud.answer("GET", "files/F1", lambda _p, _b: answer)
        assert (await drive.stat("F1")).seen is seen
