"""Regressions of the first U2 review round (2026-12-03): PikPakDrive against
answers that are stale, incomplete or that contradict themselves.

Each test runs the real pikpakapi client over ``httpx.MockTransport``, so a
path cache in the SDK would show. ``Cloud`` is PikPak's drive API in memory;
a test changes it between calls the way the owner or PikPak would. No test
reaches the network.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from typing import Optional

import httpx
import pytest
from pikpakapi import PikPakApi

from module.domain.ledger_plan import LedgerFile, plan_reject
from module.domain.ledger_states import CloudOrigin, FileKind, OpState, Seen, StepState
from module.repositories.ledger import LedgerRepository
from module.services.downloader.cloud_drive import DriveError, SubmitRefused
from module.services.downloader.pikpak.drive import PikPakDrive
from tests.fake_drive import FakeDrive
from tests.test_repositories.test_ledger import world  # noqa: F401
from tests.test_services.test_cloud_drive_contract import Setup, session  # noqa: F401

GONE = (404, {"error": "file_not_found", "error_code": 5, "error_description": "File not found"})
IN_BIN = (400, {"error": "file_in_recycle_bin", "error_code": 9, "error_description": "File in recycle bin"})
TAKEN = (400, {"error": "file_duplicated_name", "error_description": "The file name cannot be repeated"})
THROTTLED = (429, {"error": "too_many_requests", "error_description": "Your operation is too frequent"})

Answer = tuple[int, object]


def node(file_id: str, parent_id: str, name: str, *, folder: bool = False, **extra) -> dict:
    return {
        "kind": "drive#folder" if folder else "drive#file", "id": file_id, "parent_id": parent_id, "name": name,
        "size": "0" if folder else "1000", "mime_type": "" if folder else "video/x-matroska",
        "phase": "PHASE_TYPE_COMPLETE", "trashed": False, **extra,
    }


def task_row(task_id: object, file_id: object, phase: object = "PHASE_TYPE_COMPLETE", **extra) -> dict:
    row = {"kind": "drive#task", "file_id": file_id, "phase": phase, "file_size": "1000", "type": "offline", **extra}
    if task_id is not None:
        row["id"] = task_id
    return row


class Cloud:
    """The drive API: ``GET files/<id>``, ``GET files`` (one page per
    folder, or the pages a test sets), ``POST files`` (make a folder) and
    ``GET tasks``. ``answer`` puts a function of the request's params and
    body before a route; when it returns None the route answers."""

    def __init__(self):
        self.nodes: dict[str, dict] = {}
        self.pages: dict[str, list[dict]] = {}
        self.tasks: list[list] = [[]]
        self.requests: list[tuple[str, str, dict, Optional[dict]]] = []
        self.routes: dict[tuple[str, str], Callable[[dict, Optional[dict]], Optional[Answer]]] = {}
        self._ids = itertools.count(1)

    def folder(self, file_id: str, parent_id: str, name: str) -> str:
        self.nodes[file_id] = node(file_id, parent_id, name, folder=True)
        return file_id

    def file(self, file_id: str, parent_id: str, name: str) -> str:
        self.nodes[file_id] = node(file_id, parent_id, name)
        return file_id

    def answer(self, method: str, path: str, fn: Callable[[dict, Optional[dict]], Optional[Answer]]) -> None:
        self.routes[(method, path)] = fn

    def paths(self, since: int = 0) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _, _ in self.requests[since:]]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path.removeprefix("/drive/v1/")
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else None
        self.requests.append((method, path, params, body))
        route = self.routes.get((method, path))
        answered = route(params, body) if route else None
        status, payload = answered if answered is not None else self._default(method, path, params, body)
        if isinstance(payload, bytes):
            return httpx.Response(status, content=payload, headers={"Content-Type": "text/html"})
        return httpx.Response(status, json=payload) if payload is not None else httpx.Response(status)

    def _default(self, method: str, path: str, params: dict, body: Optional[dict]) -> Answer:
        if method == "GET" and path.startswith("files/"):
            found = self.nodes.get(path.removeprefix("files/"))
            return (200, found) if found else GONE
        if method == "GET" and path == "files":
            parent = params.get("parent_id", "")
            pages = self.pages.get(parent)
            if pages is not None:
                return 200, pages[int(params.get("page_token") or 0)]
            kids = [n for n in self.nodes.values() if n["parent_id"] == parent and not n["trashed"]]
            return 200, {"kind": "drive#fileList", "next_page_token": "", "files": kids}
        if method == "POST" and path == "files" and body and body.get("kind") == "drive#folder":
            parent = body.get("parent_id") or ""
            if any(n["parent_id"] == parent and n["name"] == body["name"] for n in self.nodes.values()):
                return TAKEN
            made = self.folder(f"D_MADE{next(self._ids)}", parent, body["name"])
            return 200, {"upload_type": "UPLOAD_TYPE_UNKNOWN", "file": self.nodes[made], "task": None}
        if method == "GET" and path == "tasks":
            index = int(params.get("page_token") or 0)
            last = index + 1 == len(self.tasks)
            return 200, {"tasks": self.tasks[index], "next_page_token": "" if last else str(index + 1)}
        raise AssertionError(f"unexpected request {method} {path} {params} {body}")


class Relogin:
    """A session whose new login works, counted."""

    def __init__(self, client):
        self.client, self.logins = client, 0

    async def ensure_valid_token(self):
        pass

    async def recover_revoked_session(self, error):
        self.logins += 1


class Session:
    def __init__(self, client):
        self.client = client

    async def ensure_valid_token(self):
        pass

    async def recover_revoked_session(self, error):
        raise RuntimeError("offline: no login")


def pikpak_client(transport: Callable[[httpx.Request], httpx.Response]) -> PikPakApi:
    return PikPakApi(username="offline@example.invalid", password="offline",
                     httpx_client_args={"transport": httpx.MockTransport(transport)})


@pytest.fixture
def cloud():
    return Cloud()


@pytest.fixture
async def drive(cloud):
    client = pikpak_client(cloud)
    async with client.httpx_client:
        yield PikPakDrive(Session(client), "pikpak:offline")


class TestFindFolderNeverMakesOne:
    """``find_folder`` (the leftover swap's Season folder of a season only
    migration 0020 carried over) reads as ``ensure_folder`` and writes nothing."""

    async def test_the_one_folder_of_each_level_is_found_by_id(self, cloud, drive):
        cloud.folder("D_LIB", "", "Bangumi")
        cloud.folder("D_SHOW", "D_LIB", "Show")
        cloud.folder("D_S1", "D_SHOW", "Season 1")
        assert await drive.find_folder("/Bangumi/Show/Season 1") == "D_S1"
        assert all(method == "GET" for method, _ in cloud.paths())

    async def test_a_missing_level_is_none_and_nothing_is_made(self, cloud, drive):
        cloud.folder("D_LIB", "", "Bangumi")
        assert await drive.find_folder("/Bangumi/Show/Season 1") is None
        assert ("POST", "files") not in cloud.paths()

    async def test_two_folders_or_a_file_of_the_name_raise(self, cloud, drive):
        cloud.folder("D1", "", "Bangumi")
        cloud.folder("D2", "", "Bangumi")
        with pytest.raises(DriveError, match="not one folder"):
            await drive.find_folder("/Bangumi/Show")
        cloud.file("F1", "", "Library")
        with pytest.raises(DriveError):
            await drive.find_folder("/Library")
        assert ("POST", "files") not in cloud.paths()


class TestEnsureFolderReadsEveryLevelAfresh:
    async def test_an_inbox_moved_into_the_library_and_made_again_is_found_anew(self, cloud, drive):
        cloud.folder("D_LIBRARY", "", "Bangumi")
        cloud.folder("D_OLD", "", "Bangumi-inbox")
        assert await drive.ensure_folder("/Bangumi-inbox") == "D_OLD"
        cloud.nodes["D_OLD"].update(parent_id="D_LIBRARY", name="moved-inbox")
        cloud.folder("D_NEW", "", "Bangumi-inbox")
        before = len(cloud.requests)
        assert await drive.ensure_folder("/Bangumi-inbox") == "D_NEW"
        assert cloud.paths(before) == [("GET", "files"), ("GET", "files/D_NEW")]

    async def test_each_level_is_read_back_by_id_and_a_missing_one_is_made(self, cloud, drive):
        cloud.folder("D_IN", "", "Bangumi-dev-inbox")
        made = await drive.ensure_folder("/Bangumi-dev-inbox/ops/7")
        ops = cloud.nodes[made]["parent_id"]
        assert cloud.nodes[ops] == node(ops, "D_IN", "ops", folder=True)
        assert cloud.nodes[made] == node(made, ops, "7", folder=True)
        assert cloud.paths() == [
            ("GET", "files"), ("GET", "files/D_IN"),
            ("GET", "files"), ("GET", "files/D_IN"), ("POST", "files"), ("GET", f"files/{ops}"),
            ("GET", "files"), ("GET", "files/D_IN"), ("GET", f"files/{ops}"), ("POST", "files"),
            ("GET", f"files/{made}"),
            ("GET", "files/D_IN"), ("GET", f"files/{ops}"),
        ]
        assert cloud.requests[4][3] == {"kind": "drive#folder", "name": "ops", "parent_id": "D_IN"}

    async def test_a_folder_at_the_root_is_made_with_no_parent(self, cloud, drive):
        made = await drive.ensure_folder("Bangumi-dev-inbox")
        assert cloud.nodes[made]["parent_id"] == "" and cloud.requests[1][3]["parent_id"] is None

    async def test_two_folders_of_one_name_raise_and_nothing_is_made(self, cloud, drive):
        cloud.folder("D1", "", "Bangumi-inbox")
        cloud.folder("D2", "", "Bangumi-inbox")
        with pytest.raises(DriveError, match="not one folder"):
            await drive.ensure_folder("/Bangumi-inbox/a")
        assert ("POST", "files") not in cloud.paths()

    async def test_a_file_of_the_name_raises_and_its_id_is_never_answered(self, cloud, drive):
        cloud.file("F1", "", "Bangumi-inbox")
        with pytest.raises(DriveError):
            await drive.ensure_folder("/Bangumi-inbox")
        assert ("POST", "files") not in cloud.paths()

    async def test_a_make_answered_with_a_plain_file_raises(self, cloud, drive):
        cloud.answer("POST", "files", lambda _p, body: (200, {"file": node("F1", body["parent_id"] or "",
                                                                                body["name"])}))
        with pytest.raises(DriveError):
            await drive.ensure_folder("/Bangumi-inbox")
        cloud.folder("D_IN", "", "inbox")
        with pytest.raises(DriveError):
            await drive.create_child_folder("D_IN", "7")

    async def test_a_made_folder_that_does_not_read_back_live_raises(self, cloud, drive):
        cloud.answer("GET", "files/D_MADE1", lambda _p, _b: IN_BIN)
        with pytest.raises(DriveError, match="not the live folder"):
            await drive.ensure_folder("/Bangumi-inbox")

    async def test_a_listed_folder_that_reads_back_elsewhere_raises(self, cloud, drive):
        cloud.folder("D_OLD", "", "Bangumi-inbox")
        cloud.answer("GET", "files/D_OLD", lambda _p, _b: (200, node("D_OLD", "D_LIBRARY", "moved", folder=True)))
        with pytest.raises(DriveError, match="not the live folder"):
            await drive.ensure_folder("/Bangumi-inbox")

    @pytest.mark.parametrize("broken", ["next_page_fails", "token_object", "entry_without_name"])
    async def test_a_level_not_listed_in_full_raises(self, cloud, drive, broken):
        cloud.folder("D_IN", "", "Bangumi-dev-inbox")
        if broken == "next_page_fails":
            cloud.answer("GET", "files", lambda p, _b: THROTTLED if p.get("page_token") == "1" else None)
            cloud.pages[""] = [{"files": [cloud.nodes["D_IN"]], "next_page_token": "1"}]
        elif broken == "token_object":
            cloud.pages[""] = [{"files": [cloud.nodes["D_IN"]], "next_page_token": {"bad": 1}}]
        else:
            cloud.pages[""] = [{"files": [cloud.nodes["D_IN"], {"kind": "drive#folder", "id": "X", "parent_id": ""}],
                                "next_page_token": ""}]
        with pytest.raises(DriveError, match="in full"):
            await drive.ensure_folder("/Bangumi-dev-inbox/a")
        assert ("POST", "files") not in cloud.paths()

    async def test_a_name_taken_in_a_race_is_the_one_live_folder_read_back(self, cloud, drive):
        calls = itertools.count()

        def race(params, _body):
            if params.get("parent_id") == "" and next(calls) == 0:
                return 200, {"files": [], "next_page_token": ""}
            return None

        cloud.answer("GET", "files", race)
        cloud.folder("D_RACE", "", "Bangumi-inbox")
        assert await drive.ensure_folder("/Bangumi-inbox") == "D_RACE"
        assert cloud.paths() == [("GET", "files"), ("POST", "files"), ("GET", "files"), ("GET", "files/D_RACE")]

    async def test_a_name_taken_in_a_race_by_two_folders_raises(self, cloud, drive):
        cloud.answer("GET", "files", lambda p, _b: (200, {"files": [], "next_page_token": ""})
                     if p.get("parent_id") == "" and len(cloud.requests) == 1 else None)
        cloud.folder("D1", "", "Bangumi-inbox")
        cloud.folder("D2", "", "Bangumi-inbox")
        with pytest.raises(DriveError, match="not one folder"):
            await drive.ensure_folder("/Bangumi-inbox")

    async def test_create_child_folder_reads_the_folder_back(self, cloud, drive):
        cloud.folder("D_IN", "", "inbox")
        made = await drive.create_child_folder("D_IN", "7")
        assert cloud.paths() == [("POST", "files"), ("GET", f"files/{made}")]
        cloud.file("F7", "D_IN", "8")
        with pytest.raises(DriveError, match="not one folder"):
            await drive.create_child_folder("D_IN", "8")


def with_trashed(raw: dict, flag: object) -> dict:
    raw = dict(raw)
    if flag == "missing":
        del raw["trashed"]
    else:
        raw["trashed"] = flag
    return raw


class TestStatTrustsOnlyAPlainAnswer:
    @pytest.mark.parametrize("flag", ["missing", None, 0, 0.0, 1, "false", "true", []])
    async def test_a_trashed_flag_that_is_not_a_boolean_is_not_visible(self, cloud, drive, flag):
        raw = with_trashed(node("F1", "D1", "a.mkv"), flag)
        cloud.answer("GET", "files/F1", lambda _p, _b: (200, raw))
        found = await drive.stat("F1")
        assert found.seen is Seen.NOT_VISIBLE and found.entry is None

    async def test_a_missing_parent_is_not_visible(self, cloud, drive):
        raw = node("F1", "D1", "a.mkv")
        del raw["parent_id"]
        cloud.answer("GET", "files/F1", lambda _p, _b: (200, raw))
        assert (await drive.stat("F1")).seen is Seen.NOT_VISIBLE

    @pytest.mark.parametrize("answer,seen", [
        (GONE, Seen.CONFIRMED_GONE),
        ((404, {"error": "file_not_found"}), Seen.CONFIRMED_GONE),
        ((404, {"error": "file_not_found", "error_code": 16}), Seen.NOT_VISIBLE),
        ((404, {"error": "file_not_found", "error_code": 429}), Seen.NOT_VISIBLE),
        ((404, {"error": "file_not_found", "error_code": "5"}), Seen.NOT_VISIBLE),
        ((404, {"error": "file_not_found", "error_code": True}), Seen.NOT_VISIBLE),
        ((400, {"error": "file_not_found", "error_code": 5}), Seen.NOT_VISIBLE),
        ((400, {"error": "file_not_found"}), Seen.NOT_VISIBLE),
        ((410, {"error": "file_not_found", "error_code": 5}), Seen.NOT_VISIBLE),
        (IN_BIN, Seen.TRASHED),
        ((400, {"error": "file_in_recycle_bin"}), Seen.TRASHED),
        ((400, {"error": "file_in_recycle_bin", "error_code": 16}), Seen.NOT_VISIBLE),
        ((404, {"error": "file_in_recycle_bin", "error_code": 9}), Seen.NOT_VISIBLE),
        ((200, node("F1", "D1", "a.mkv", trashed=True)), Seen.TRASHED),
        ((200, node("F1", "D1", "a.mkv")), Seen.LIVE),
    ])
    async def test_only_a_known_answer_is_gone_or_trashed(self, cloud, drive, answer, seen):
        cloud.answer("GET", "files/F1", lambda _p, _b: answer)
        assert (await drive.stat("F1")).seen is seen


def drive_answering(answer: Answer) -> tuple[PikPakApi, PikPakDrive]:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", request
        status, payload = answer
        return httpx.Response(status, json=payload)

    client = pikpak_client(respond)
    return client, PikPakDrive(Session(client), "pikpak:offline")


@pytest.mark.integration
class TestTheLedgerNeverClosesOnAnUnclearStat:
    @pytest.mark.parametrize("flag", ["missing", None, 0, 0.0, "false"])
    async def test_a_place_read_back_without_a_plain_trashed_flag_is_not_verified(self, session, flag):  # noqa: F811
        setup = await Setup(FakeDrive(), LedgerRepository(session)).build(session)
        prepare, official = await setup.repo.steps(setup.op_id)
        assert await setup.run(prepare)
        client, drive = drive_answering((200, with_trashed(node(setup.source, setup.season, official.to_name), flag)))
        async with client.httpx_client:
            found = await drive.stat(setup.source)
        parent, name = found.position
        assert found.seen is Seen.NOT_VISIBLE
        assert not await setup.repo.verify_step(official, StepState.PENDING, parent_id=parent, name=name,
                                                seen=found.seen)
        assert not await setup.repo.advance(setup.op_id, OpState.RUNNING, OpState.COMMITTED)
        assert (await setup.repo.get_op(setup.op_id)).state is OpState.RUNNING

    async def test_the_same_place_read_back_plainly_is_verified(self, session):  # noqa: F811
        setup = await Setup(FakeDrive(), LedgerRepository(session)).build(session)
        prepare, official = await setup.repo.steps(setup.op_id)
        assert await setup.run(prepare)
        client, drive = drive_answering((200, node(setup.source, setup.season, official.to_name)))
        async with client.httpx_client:
            found = await drive.stat(setup.source)
        parent, name = found.position
        assert await setup.repo.verify_step(official, StepState.PENDING, parent_id=parent, name=name, seen=found.seen)
        assert await setup.repo.advance(setup.op_id, OpState.RUNNING, OpState.COMMITTED)

    @pytest.mark.parametrize("answer,closes", [
        ((404, {"error": "file_not_found", "error_code": 16}), False),
        ((400, {"error": "file_not_found"}), False),
        ((404, {"error": "file_not_found", "error_code": 429}), False),
        (GONE, True),
        ((404, {"error": "file_not_found"}), True),
    ])
    async def test_a_reject_closes_only_on_a_plain_file_not_found(self, session, world, answer, closes):  # noqa: F811
        torrent, _ = world
        repo = LedgerRepository(session)
        attempt = await repo.create_attempt(torrent_id=torrent.id, info_hash=torrent.hash,
                                            account_key="pikpak:offline")
        row = await repo.record_file(account_key="pikpak:offline", file_id="F_LIVE", origin=CloudOrigin.ATTEMPT,
                                     kind=FileKind.VIDEO, attempt_id=attempt.id, source_rel_path="a.mkv",
                                     parent_id="inbox", name="a.mkv")
        plan = plan_reject([LedgerFile(row.id, FileKind.VIDEO, "inbox", "a.mkv", attempt_id=attempt.id)])
        op = await repo.open_op(plan, account_key="pikpak:offline", positions={row.id: ("inbox", "a.mkv")})
        assert await repo.advance(op.id, OpState.PLANNED, OpState.RUNNING)
        [step] = await repo.steps(op.id)
        client, drive = drive_answering(answer)
        async with client.httpx_client:
            found = await drive.stat("F_LIVE")
        parent, name = found.position
        assert await repo.verify_step(step, StepState.PENDING, parent_id=parent, name=name, seen=found.seen) is closes
        assert await repo.advance(op.id, OpState.RUNNING, OpState.COMMITTED) is closes


class TestIsUnderReadsTheFolderItReaches:
    @pytest.fixture
    def chain(self, cloud):
        cloud.folder("D_ROOT", "", "Bangumi-inbox")
        cloud.folder("D_INBOX", "D_ROOT", "inbox")
        cloud.file("F1", "D_INBOX", "a.mkv")
        return cloud

    async def test_a_live_folder_reached_is_true(self, chain, drive):
        assert await drive.is_under("F1", "D_INBOX") is True
        assert chain.paths() == [("GET", "files/F1"), ("GET", "files/D_INBOX")]
        assert await drive.is_under("F1", "D_ROOT") is True

    @pytest.mark.parametrize("answer,expected", [
        (THROTTLED, None),
        ((503, None), None),
        ((404, {"error": "file_not_found", "error_code": 16}), None),
        (IN_BIN, False),
        (GONE, False),
        ((200, node("D_INBOX", "D_ROOT", "inbox")), False),
        ((200, node("D_INBOX", "D_INBOX", "inbox", folder=True)), None),
    ], ids=["429", "503", "contradictory", "trashed", "gone", "plain_file", "self_parent"])
    async def test_the_folder_reached_decides(self, chain, drive, answer, expected):
        chain.answer("GET", "files/D_INBOX", lambda _p, _b: answer)
        assert await drive.is_under("F1", "D_INBOX") is expected

    async def test_a_loop_is_found_before_the_folder_it_reaches(self, cloud, drive):
        cloud.file("F1", "F1", "a.mkv")
        assert await drive.is_under("F1", "F1") is None
        cloud.folder("D1", "D1", "loop")
        cloud.file("F2", "D1", "b.mkv")
        assert await drive.is_under("F2", "D1") is None


class TestFakeDriveIsUnderAsPikPak:
    async def test_the_folder_reached_decides(self):
        drive = FakeDrive()
        inbox = await drive.ensure_folder("/Bangumi-dev-inbox/a")
        file_id = drive.put_file(inbox, "a.mkv")
        assert await drive.is_under(file_id, inbox) is True
        drive.blind(inbox)
        assert await drive.is_under(file_id, inbox) is None
        drive.vanish(inbox)
        assert await drive.is_under(file_id, inbox) is False

    async def test_a_trashed_or_plain_file_ancestor_is_false(self):
        drive = FakeDrive()
        inbox = await drive.ensure_folder("/Bangumi-dev-inbox/a")
        file_id = drive.put_file(inbox, "a.mkv")
        drive.nodes[inbox].trashed = True
        drive._ghosts[file_id] = (9, Seen.LIVE, drive.nodes[file_id].entry())
        assert await drive.is_under(file_id, inbox) is False
        drive._ghosts.clear()
        drive.nodes[inbox].trashed = False
        plain = drive.put_file(await drive.ensure_folder("/Bangumi-dev-inbox/b"), "b.mkv")
        drive.nodes[file_id].parent_id = plain
        assert await drive.is_under(file_id, plain) is False

    async def test_a_loop_is_found_first(self):
        drive = FakeDrive()
        folder = await drive.ensure_folder("/Bangumi-dev-inbox/a")
        drive.nodes[folder].parent_id = folder
        assert await drive.is_under(folder, folder) is None


def page(*files: dict, token: object = "") -> dict:
    return {"kind": "drive#fileList", "next_page_token": token, "files": list(files)}


class TestListingsAreCompleteOnlyWhenWhole:
    @pytest.fixture
    def root(self, cloud):
        cloud.folder("R", "", "inbox")
        return cloud

    @pytest.mark.parametrize("method", ["walk", "children"])
    @pytest.mark.parametrize("token", [{"unexpected": "object"}, ["p2"], 0, 1, True, 0.0])
    async def test_a_page_token_that_is_not_a_string_is_not_exhaustive(self, root, drive, method, token):
        root.pages["R"] = [page(node("F1", "R", "a.mkv"), token=token)]
        assert not (await getattr(drive, method)("R")).exhaustive

    @pytest.mark.parametrize("method", ["walk", "children"])
    async def test_a_folder_listed_in_itself_is_not_exhaustive(self, root, drive, method):
        root.pages["R"] = [page(node("R", "R", "inbox", folder=True))]
        walk = await getattr(drive, method)("R")
        assert not walk.exhaustive and walk.entries == ()

    @pytest.mark.parametrize("method", ["walk", "children"])
    async def test_an_entry_listed_twice_is_not_exhaustive_and_kept_once(self, root, drive, method):
        root.pages["R"] = [page(node("F1", "R", "a.mkv"), token="1"), page(node("F1", "R", "a.mkv"))]
        walk = await getattr(drive, method)("R")
        assert not walk.exhaustive and [e.file_id for _, e in walk.entries] == ["F1"]
        root.pages["R"] = [page(node("F1", "R", "a.mkv"), node("F1", "R", "a.mkv"))]
        assert not (await getattr(drive, method)("R")).exhaustive

    @pytest.mark.parametrize("flag", ["true", 1, None, "missing"])
    async def test_an_entry_with_an_unclear_trashed_flag_is_not_exhaustive(self, root, drive, flag):
        root.pages["R"] = [page(with_trashed(node("F1", "R", "a.mkv"), flag))]
        walk = await drive.children("R")
        assert not walk.exhaustive and walk.entries == ()

    @pytest.mark.parametrize("child", [IN_BIN, GONE, THROTTLED, (200, node("D", "ELSEWHERE", "sub", folder=True)),
                                       (200, node("D", "R", "renamed", folder=True)), (200, node("D", "R", "sub"))],
                             ids=["trashed", "gone", "throttled", "moved", "renamed", "now_a_file"])
    async def test_a_subfolder_is_read_back_before_its_listing_is_believed(self, root, drive, child):
        root.folder("D", "R", "sub")
        root.answer("GET", "files/D", lambda _p, _b: child)
        root.pages["D"] = [page()]
        walk = await drive.walk("R")
        assert not walk.exhaustive
        assert ("GET", "files/D") in root.paths()
        assert not [r for r in root.requests if r[1] == "files" and r[2].get("parent_id") == "D"]

    async def test_a_whole_tree_is_exhaustive(self, root, drive):
        root.folder("D", "R", "sub")
        root.file("F1", "D", "a.mkv")
        walk = await drive.walk("R")
        assert walk.exhaustive and [p for p, _ in walk.entries] == ["sub", "sub/a.mkv"]


class TestTasksAreReadInFullOrRaise:
    @pytest.fixture
    def folder(self, cloud):
        cloud.folder("R", "", "inbox")
        cloud.file("F1", "R", "a.mkv")
        return cloud

    @pytest.mark.parametrize("row", [
        task_row(None, "F1"),
        task_row("", "F1"),
        task_row(7, "F1"),
        task_row("T1", "F1", ["PHASE_TYPE_COMPLETE"]),
        task_row("T1", "F1", {"phase": "x"}),
        task_row("T1", "F1", 3),
        task_row("T1", "F1", None),
        task_row("T1", 42),
        "T1",
        None,
    ], ids=["no_id", "empty_id", "int_id", "list_phase", "dict_phase", "int_phase", "null_phase", "int_root",
            "string_row", "null_row"])
    async def test_a_row_that_cannot_be_told_apart_raises(self, folder, drive, row):
        folder.tasks = [[task_row("T0", "F0"), row]]
        with pytest.raises(DriveError):
            await drive.tasks_in("R")
        with pytest.raises(DriveError):
            await drive.task("T0")

    @pytest.mark.parametrize("token", [{"bad": "cursor"}, ["p"], 0, 1, True])
    async def test_a_page_token_that_is_not_a_string_raises(self, folder, drive, token):
        folder.answer("GET", "tasks", lambda _p, _b: (200, {"tasks": [task_row("T1", "F1")], "next_page_token": token}))
        with pytest.raises(DriveError, match="page token"):
            await drive.tasks_in("R")

    @pytest.mark.parametrize("changed", [{"file_id": "F2"}, {"phase": "PHASE_TYPE_ERROR"}])
    async def test_one_task_listed_twice_differently_raises(self, folder, drive, changed):
        folder.tasks = [[task_row("T1", "F1")], [task_row("T1", "F1") | changed]]
        with pytest.raises(DriveError, match="twice"):
            await drive.tasks_in("R")

    async def test_one_task_listed_twice_alike_is_one_task(self, folder, drive):
        folder.tasks = [[task_row("T1", "F1")], [task_row("T1", "F1")]]
        assert [(t.task_id, t.root_file_id) for t in await drive.tasks_in("R")] == [("T1", "F1")]

    @pytest.mark.parametrize("pages", [
        [("T1", "F1", "PHASE_TYPE_RUNNING"), ("T1", "F1", "PHASE_TYPE_COMPLETE")],
        [("T1", "F1", "PHASE_TYPE_COMPLETE"), ("T1", "F1", "PHASE_TYPE_RUNNING")],
        [("T1", None, "PHASE_TYPE_PENDING"), ("T1", "F1", "PHASE_TYPE_COMPLETE")],
        [("T1", "F1", "PHASE_TYPE_COMPLETE"), ("T1", "", "PHASE_TYPE_RUNNING")],
    ], ids=["running_then_complete", "complete_then_running", "rootless_then_complete", "complete_then_rootless"])
    async def test_one_task_on_two_pages_read_at_different_times_is_kept_at_its_later_phase(
            self, folder, drive, pages):
        folder.tasks = [[task_row(*row)] for row in pages]
        assert [(t.task_id, t.phase, t.root_file_id) for t in await drive.tasks_in("R")] == [("T1", "complete", "F1")]

    async def test_one_running_task_with_and_without_its_root_is_one_task_with_it(self, folder, drive):
        folder.tasks = [[task_row("T1", None, "PHASE_TYPE_RUNNING")], [task_row("T1", "F1", "PHASE_TYPE_RUNNING")]]
        assert (await drive.task("T1")).root_file_id == "F1"

    @pytest.mark.parametrize("pages", [
        [("T1", "F1", "PHASE_TYPE_RUNNING"), ("T1", "F2", "PHASE_TYPE_COMPLETE")],
        [("T1", "F1", "PHASE_TYPE_ERROR"), ("T1", "F1", "PHASE_TYPE_COMPLETE")],
        [("T1", "F1", "PHASE_TYPE_RUNNING"), ("T1", "F2", "PHASE_TYPE_RUNNING")],
    ], ids=["two_roots_across_phases", "error_and_complete", "two_roots_running"])
    async def test_two_roots_or_two_finishing_phases_still_raise(self, folder, drive, pages):
        folder.tasks = [[task_row(*row)] for row in pages]
        with pytest.raises(DriveError, match="twice"):
            await drive.tasks_in("R")
        with pytest.raises(DriveError, match="twice"):
            await drive.task("T1")

    async def test_a_rootless_or_unknown_phase_task_is_still_read(self, folder, drive):
        folder.tasks = [[task_row("T1", "", "PHASE_TYPE_PENDING"), task_row("T2", "F1", "PHASE_TYPE_NEW")]]
        assert [(t.task_id, t.phase) for t in await drive.tasks_in("R")] == [("T2", "pending")]
        assert (await drive.task("T1")).root_file_id is None

    @pytest.mark.parametrize("pages,size", [
        ([("T1", "F1", "PHASE_TYPE_RUNNING", "1000"), ("T1", "F1", "PHASE_TYPE_COMPLETE", None)], 1000),
        ([("T1", "F1", "PHASE_TYPE_COMPLETE", None), ("T1", "F1", "PHASE_TYPE_RUNNING", "1000")], 1000),
        ([("T1", "F1", "PHASE_TYPE_RUNNING", None), ("T1", "F1", "PHASE_TYPE_RUNNING", "1000")], 1000),
        ([("T1", "F1", "PHASE_TYPE_RUNNING", "1000"), ("T1", "F1", "PHASE_TYPE_RUNNING", "1200")], 1200),
    ], ids=["sized_running_then_unsized_complete", "unsized_complete_then_sized_running",
            "unsized_then_sized", "resized"])
    async def test_a_size_one_page_lacks_or_updates_never_loses_it_or_the_list(self, folder, drive, pages, size):
        """Sol U3 review P2: ``running(1000)`` then ``complete(None)`` lost
        the size the owner's confirmation needs, and a new size at one
        phase made the whole task list raise."""
        folder.tasks = [[task_row(task, root, phase, file_size=bytes_)] for task, root, phase, bytes_ in pages]
        (task,) = await drive.tasks_in("R")
        assert task.file_size == size


class TestASubmitSaysWhetherItMadeATask:
    """Direction A U3 review P1-01: only an answer that made no task is
    ``SubmitRefused``; anything else leaves the outcome unknown."""

    TASK = {"id": "T9", "file_id": "F9", "phase": "PHASE_TYPE_RUNNING", "file_size": "700"}

    @pytest.mark.parametrize("answer,reason", [
        ((400, {"error": "task_duplicated", "error_description": "the task already exists"}), "duplicate"),
        (THROTTLED, "throttled"),
        ((403, {"error": "permission_denied"}), "rejected"),
        ((401, {"error": "unauthenticated", "error_description": "please re-login"}), "rejected"),
        ((403, {"error": "too_many_requests", "error_description": "too frequent"}), "throttled"),
        ((400, {"error": "task_daily_create_limit"}), "throttled"),
        ((400, {"error": "invalid_argument", "error_description": "url is not supported"}), "rejected"),
        ((404, {"error": "file_not_found", "error_code": 5}), "rejected"),
    ], ids=["duplicate", "429", "403", "401_login_failed", "403_rate_limit", "daily_limit", "bad_url",
            "no_parent"])
    async def test_an_answer_that_made_no_task_is_refused_with_its_reason(self, cloud, drive, answer, reason):
        cloud.answer("POST", "files", lambda _p, _b: answer)
        with pytest.raises(SubmitRefused) as refused:
            await drive.submit("https://mikan.invalid/a.torrent", "R")
        assert refused.value.reason == reason

    @pytest.mark.parametrize("answer", [
        (500, {"error": "internal"}),
        (502, None),
        (408, {"error": "timeout"}),
        (200, {"error": "unknown", "task": None}),
        (200, {"task": None}),
        (200, ["not", "an", "object"]),
        (429, b"<html>gateway</html>"),
        (403, b"<html>forbidden</html>"),
        (400, ["not", "an", "object"]),
        (200, {"error_code": 16, "task": TASK}),
        (200, {"error": "task_run_failed", "task": TASK}),
    ], ids=["500", "502_no_body", "408", "200_with_error", "200_no_task", "200_not_object", "429_html", "403_html",
            "400_not_object", "200_error_code_with_task", "200_error_with_task"])
    async def test_any_other_answer_leaves_the_outcome_unknown(self, cloud, drive, answer):
        cloud.answer("POST", "files", lambda _p, _b: answer)
        with pytest.raises(DriveError) as unknown:
            await drive.submit("https://mikan.invalid/a.torrent", "R")
        assert not isinstance(unknown.value, SubmitRefused)

    @pytest.mark.parametrize("status", [500, 502, 503])
    async def test_a_5xx_naming_a_lost_login_is_never_sent_again(self, cloud, status):
        """Verify R2 P1-01 / Sol R2-01: the first POST made the task, its
        answer was a 5xx saying the session is gone, and the old code
        logged in again and sent the same POST into the same folder."""
        posts = []

        def made(_p, body):
            posts.append(body["parent_id"])
            return status, {"error": "unauthenticated", "error_description": "please re-login"}

        cloud.answer("POST", "files", made)
        relogin = Relogin(pikpak_client(cloud))
        async with relogin.client.httpx_client:
            with pytest.raises(DriveError) as unknown:
                await PikPakDrive(relogin, "pikpak:offline").submit("https://mikan.invalid/a.torrent", "R")
        assert not isinstance(unknown.value, SubmitRefused)
        assert posts == ["R"] and relogin.logins == 0

    async def test_a_401_with_a_json_body_is_sent_again_once_after_a_new_login(self, cloud):
        posts = []

        def answer(_p, body):
            posts.append(body["parent_id"])
            if len(posts) == 1:
                return 401, {"error": "unauthenticated", "error_description": "please re-login"}
            return 200, {"task": self.TASK}

        cloud.answer("POST", "files", answer)
        relogin = Relogin(pikpak_client(cloud))
        async with relogin.client.httpx_client:
            task = await PikPakDrive(relogin, "pikpak:offline").submit("https://mikan.invalid/a.torrent", "R")
        assert task.task_id == "T9" and posts == ["R", "R"] and relogin.logins == 1

    async def test_a_401_that_is_not_json_is_never_sent_again(self, cloud):
        posts = []
        cloud.answer("POST", "files", lambda _p, body: posts.append(1) or (401, b"<html>unauthenticated</html>"))
        relogin = Relogin(pikpak_client(cloud))
        async with relogin.client.httpx_client:
            with pytest.raises(DriveError) as unknown:
                await PikPakDrive(relogin, "pikpak:offline").submit("https://mikan.invalid/a.torrent", "R")
        assert not isinstance(unknown.value, SubmitRefused) and posts == [1] and relogin.logins == 0

    async def test_a_dropped_connection_leaves_the_outcome_unknown(self, cloud, drive):
        def drop(_p, _b):
            raise httpx.ReadTimeout("the answer never came")

        cloud.answer("POST", "files", drop)
        with pytest.raises(DriveError) as unknown:
            await drive.submit("https://mikan.invalid/a.torrent", "R")
        assert not isinstance(unknown.value, SubmitRefused)

    async def test_a_made_task_is_read(self, cloud, drive):
        cloud.answer("POST", "files", lambda _p, _b: (200, {"task": self.TASK}))
        task = await drive.submit("https://mikan.invalid/a.torrent", "R")
        assert (task.task_id, task.root_file_id, task.phase, task.file_size) == ("T9", "F9", "running", 700)


class TestForgettingATask:
    """Sol U3 round-2 P2: only PikPak's word that the task is gone counts
    as forgotten, never an empty read of the lagging task list."""

    async def test_a_task_pikpak_answers_404_for_is_forgotten(self, cloud, drive):
        cloud.answer("DELETE", "tasks", lambda _p, _b: (404, {"error": "task_not_found", "error_code": 5}))
        await drive.forget_task("T1")

    @pytest.mark.parametrize("answer", [(500, {"error": "internal"}), (404, None), (403, {"error": "denied"})],
                             ids=["500", "404_no_body", "403"])
    async def test_any_other_failure_raises(self, cloud, drive, answer):
        cloud.answer("DELETE", "tasks", lambda _p, _b: answer)
        with pytest.raises(DriveError):
            await drive.forget_task("T1")

    async def test_a_plain_answer_is_forgotten(self, cloud, drive):
        cloud.answer("DELETE", "tasks", lambda _p, _b: (200, {}))
        await drive.forget_task("T1")
        assert cloud.requests[-1][2] == {"task_ids": "T1", "delete_files": "false"}

    @pytest.mark.parametrize("answer", [
        (200, {"error_code": 16}),
        (200, {"error_code": "16"}),
        (404, {"error": "route_not_found", "error_code": 16}),
        (404, {"error": "file_not_found"}),
        (404, {"error": "permission_denied"}),
        (404, {}),
        (403, {"error": "task_not_found"}),
    ], ids=["200_code", "200_text_code", "404_route", "404_file", "404_denied", "404_bare", "403_task"])
    async def test_only_a_plain_200_or_pikpaks_task_not_found_is_forgotten(self, cloud, drive, answer):
        """Verify R3 #4, sol R3 P2-4: a 200 with an ``error_code`` and a 404
        for a route, not the task, were taken as forgotten."""
        cloud.answer("DELETE", "tasks", lambda _p, _b: answer)
        with pytest.raises(DriveError):
            await drive.forget_task("T1")

    async def test_a_404_task_not_found_with_no_code_is_forgotten(self, cloud, drive):
        cloud.answer("DELETE", "tasks", lambda _p, _b: (404, {"error": "task_not_found"}))
        await drive.forget_task("T1")


class TestPikPakTaskAnswersAreChecked:
    """Sol R4 P1-2/P2-3, verify R4 #1, grok R4 P2: a 200 task list with a
    non-zero ``error_code`` was believed, and a 200 HTML page answering a
    task delete was taken for a forgotten task."""

    @pytest.mark.parametrize("page", [
        {"tasks": [], "error_code": 16},
        {"tasks": [task_row("T9", "F9")], "error_code": "16"},
        {"tasks": [task_row("T9", "F9")], "error_code": 16, "error": ""},
    ], ids=["empty_code", "rows_text_code", "rows_code"])
    async def test_a_task_list_with_an_error_code_raises(self, cloud, drive, page):
        cloud.answer("GET", "tasks", lambda _p, _b: (200, page))
        for read in (drive.list_tasks(), drive.task("T9")):
            with pytest.raises(DriveError):
                await read

    async def test_a_task_list_page_of_html_raises(self, cloud, drive):
        cloud.answer("GET", "tasks", lambda _p, _b: (200, b"<html>proxy</html>"))
        with pytest.raises(DriveError):
            await drive.list_tasks()

    async def test_a_plain_task_list_still_reads(self, cloud, drive):
        cloud.tasks = [[task_row("T9", "F9")]]
        assert [t.task_id for t in await drive.list_tasks()] == ["T9"]
        cloud.answer("GET", "tasks", lambda _p, _b: (200, {"tasks": [task_row("T9", "F9")], "error_code": 0}))
        assert (await drive.task("T9")).task_id == "T9"

    @pytest.mark.parametrize("payload", [b"<html>502 bad gateway</html>", b"not json", b"[1, 2]"],
                             ids=["html", "text", "json_list"])
    async def test_a_200_that_is_not_a_json_object_is_not_forgotten(self, cloud, drive, payload):
        cloud.answer("DELETE", "tasks", lambda _p, _b: (200, payload))
        with pytest.raises(DriveError):
            await drive.forget_task("T1")

    @pytest.mark.parametrize("payload", [None, b"", b"  \n", {}, {"error_code": 0}],
                             ids=["no_body", "empty", "blank", "object", "zero_code"])
    async def test_an_empty_or_plain_200_is_forgotten(self, cloud, drive, payload):
        cloud.answer("DELETE", "tasks", lambda _p, _b: (200, payload))
        await drive.forget_task("T1")
        assert cloud.requests[-1][2] == {"task_ids": "T1", "delete_files": "false"}
