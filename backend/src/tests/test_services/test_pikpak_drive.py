"""PikPakDrive against PikPak's drive API, offline: each request's shape
and how each answer is read.

The answers follow what PikPak sent on 2026-11-30 (dev probe recorded in
``test_pikpak_single_files.py``): a live file is 200 with ``trashed`` false,
a trashed one 400 ``file_in_recycle_bin`` (``error_code`` 9), a deleted one
404 ``file_not_found`` (``error_code`` 5). No test reaches the network.
"""

from __future__ import annotations

import json

import httpx
import pytest

from module.domain.ledger_states import Seen
from module.services.downloader.cloud_drive import CloudDrive, DriveError, FileStat
from module.services.downloader.pikpak.drive import (
    PikPakDrive,
    pikpak_account_key,
    task_state,
)

HOST = "api-drive.mypikpak.com"
INBOX = "VOinbox0000000000000001"


def file_json(file_id, parent_id, name, *, folder=False, size="1000", mime="video/x-matroska",
              phase="PHASE_TYPE_COMPLETE", trashed=False):
    return {
        "kind": "drive#folder" if folder else "drive#file",
        "id": file_id,
        "parent_id": parent_id,
        "name": name,
        "user_id": "U0",
        "size": "0" if folder else size,
        "revision": "1",
        "file_extension": "" if folder else ".mkv",
        "mime_type": "" if folder else mime,
        "starred": False,
        "web_content_link": "",
        "created_time": "2026-12-03T05:00:00.000+08:00",
        "modified_time": "2026-12-03T05:00:00.000+08:00",
        "phase": phase,
        "audit": {"status": "STATUS_OK", "message": "", "title": ""},
        "trashed": trashed,
        "params": {},
    }


GONE = (404, {"error": "file_not_found", "error_code": 5, "error_description": "File not found"})
IN_BIN = (400, {"error": "file_in_recycle_bin", "error_code": 9, "error_description": "File in recycle bin"})


class Response:
    def __init__(self, status: int, body):
        self.status_code = status
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


class Wire:
    """pikpakapi's client as PikPakDrive uses it: the host, the headers and
    httpx. Each route answers from a list (one answer per call) or a
    function of the request; an Exception answer is raised."""

    PIKPAK_API_HOST = HOST

    def __init__(self):
        self.requests: list[tuple[str, str, dict | None, dict | None]] = []
        self.routes: dict[tuple[str, str], object] = {}

    @property
    def httpx_client(self):
        return self

    def get_headers(self):
        return {"Authorization": "Bearer test", "X-Device-Id": "device"}

    def on(self, method: str, path: str, *answers):
        self.routes[(method, path)] = list(answers)

    def answer(self, method: str, path: str, fn):
        self.routes[(method, path)] = fn

    async def request(self, method, url, params=None, json=None, headers=None):
        prefix = f"https://{HOST}/drive/v1/"
        assert url.startswith(prefix), url
        path = url[len(prefix):]
        self.requests.append((method, path, params, json))
        route = self.routes.get((method, path))
        if route is None:
            raise AssertionError(f"unexpected request {method} {path} {params} {json}")
        answer = route.pop(0) if isinstance(route, list) else route(params, json)
        if isinstance(answer, Exception):
            raise answer
        return Response(*answer)

    def writes(self):
        return [r for r in self.requests if r[0] != "GET"]


class Session:
    def __init__(self, wire: Wire):
        self.client = wire
        self.token_checks = 0
        self.recoveries: list[str] = []

    async def ensure_valid_token(self):
        self.token_checks += 1

    async def recover_revoked_session(self, error):
        self.recoveries.append(str(error))


@pytest.fixture
def wire():
    return Wire()


@pytest.fixture
def drive(wire):
    return PikPakDrive(Session(wire), pikpak_account_key("someone@example.com"))


def test_it_is_a_cloud_drive_and_its_account_key_hides_the_name(drive):
    assert isinstance(drive, CloudDrive)
    assert drive.account_key.startswith("pikpak:") and len(drive.account_key) == len("pikpak:") + 16
    assert "someone" not in drive.account_key
    assert pikpak_account_key("someone@example.com") == drive.account_key != pikpak_account_key("other")


class TestStat:
    async def test_a_live_file_is_read_back_by_its_own_id(self, wire, drive):
        wire.on("GET", "files/F1", (200, file_json("F1", INBOX, "Show - 11.mkv")))
        found = await drive.stat("F1")
        assert found.seen is Seen.LIVE
        assert found.position == (INBOX, "Show - 11.mkv")
        assert (found.entry.size, found.entry.mime_type, found.entry.complete) == (1000, "video/x-matroska", True)
        assert wire.requests == [("GET", "files/F1", None, None)]

    async def test_another_id_in_the_answer_is_not_visible(self, wire, drive):
        wire.on("GET", "files/F1", (200, file_json("F2", INBOX, "other.mkv")))
        assert (await drive.stat("F1")).seen is Seen.NOT_VISIBLE

    async def test_the_recycle_bin_is_trashed(self, wire, drive):
        wire.on("GET", "files/F1", IN_BIN, (200, file_json("F1", INBOX, "a.mkv", trashed=True)))
        assert await drive.stat("F1") == FileStat(Seen.TRASHED)
        described = await drive.stat("F1")
        assert described.seen is Seen.TRASHED and described.position == (INBOX, "a.mkv")

    async def test_only_file_not_found_is_confirmed_gone(self, wire, drive):
        wire.on("GET", "files/F1", GONE)
        assert (await drive.stat("F1")).seen is Seen.CONFIRMED_GONE

    @pytest.mark.parametrize("answer", [
        (404, None),
        (404, {}),
        (404, {"error": "not_found_route"}),
        (429, {"error": "too_many_requests", "error_description": "Your operation is too frequent"}),
        (500, {"error": "internal"}),
        (502, None),
        (401, {"error": "unauthenticated", "error_code": 16}),
        (400, {"error": "invalid_argument", "error_code": 3}),
        (200, {"error": "file_not_found"}),
        (200, {"id": "F1"}),
        (200, []),
        (200, None),
        (200, file_json("F1", INBOX, "a.mkv") | {"trashed": "maybe"}),
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("connection reset"),
        RuntimeError("PikPak login on cooldown"),
    ])
    async def test_anything_else_is_not_visible(self, wire, drive, answer):
        session = drive._session
        wire.on("GET", "files/F1", answer, answer)
        found = await drive.stat("F1")
        assert found.seen is Seen.NOT_VISIBLE and found.entry is None
        assert len(session.recoveries) <= 1

    async def test_a_revoked_session_is_recovered_once_and_read_again(self, wire, drive):
        revoked = (400, {"error": "invalid_grant", "error_description": "invalid refresh token"})
        wire.on("GET", "files/F1", revoked, (200, file_json("F1", INBOX, "a.mkv")))
        assert (await drive.stat("F1")).seen is Seen.LIVE
        assert len(drive._session.recoveries) == 1
        wire.on("GET", "files/F1", revoked, revoked)
        assert (await drive.stat("F1")).seen is Seen.NOT_VISIBLE
        assert len(drive._session.recoveries) == 2

    async def test_an_id_that_is_a_path_or_empty_is_refused_before_any_call(self, wire, drive):
        for bad in ("", "a/b", " F1"):
            with pytest.raises(ValueError):
                await drive.stat(bad)
        assert wire.requests == []


def listing(*files, token=""):
    return 200, {"kind": "drive#fileList", "next_page_token": token, "files": list(files)}


class TestListings:
    def tree(self, wire):
        wire.on("GET", f"files/{INBOX}", (200, file_json(INBOX, "VOroot", "1", folder=True)))
        wire.answer("GET", "files/D1", lambda _p, _b: (200, file_json("D1", INBOX, "Show", folder=True)))

        def files(params, _):
            pages = {
                (INBOX, ""): listing(file_json("D1", INBOX, "Show", folder=True),
                                     file_json("F9", INBOX, "readme.txt", mime="text/plain"), token="p2"),
                (INBOX, "p2"): listing(file_json("F8", INBOX, "zz.mkv", phase="PHASE_TYPE_RUNNING")),
                ("D1", ""): listing(file_json("F1", "D1", "Show - 11.mkv"), file_json("F2", "D1", "Show - 11.ass")),
            }
            assert json.loads(params["filters"]) == {"trashed": {"eq": False}}
            assert params["limit"] == 100
            return pages[(params["parent_id"], params["page_token"] or "")]

        wire.answer("GET", "files", files)

    async def test_a_walk_reads_every_page_of_every_folder_by_id(self, wire, drive):
        self.tree(wire)
        walk = await drive.walk(INBOX)
        assert walk.exhaustive and walk.root_id == INBOX
        assert [(path, e.file_id, e.is_folder, e.complete) for path, e in walk.entries] == [
            ("Show", "D1", True, True),
            ("Show/Show - 11.ass", "F2", False, True),
            ("Show/Show - 11.mkv", "F1", False, True),
            ("readme.txt", "F9", False, True),
            ("zz.mkv", "F8", False, False),
        ]
        assert [path for path, _ in walk.files()] == ["Show/Show - 11.ass", "Show/Show - 11.mkv", "readme.txt",
                                                      "zz.mkv"]
        assert all(r[0] == "GET" for r in wire.requests)
        assert [r[1] for r in wire.requests if r[1] != "files"] == [f"files/{INBOX}", "files/D1"]

    async def test_children_reads_one_level(self, wire, drive):
        self.tree(wire)
        walk = await drive.children(INBOX)
        assert walk.exhaustive and [path for path, _ in walk.entries] == ["Show", "readme.txt", "zz.mkv"]

    @pytest.mark.parametrize("broken", ["page", "timeout", "token_loop", "bad_entry", "wrong_parent", "slash",
                                        "trashed_entry", "no_files_key", "error_code", "error_code_page_2",
                                        "files_not_a_list"])
    async def test_any_flaw_in_a_listing_is_not_exhaustive(self, wire, drive, broken):
        wire.on("GET", f"files/{INBOX}", (200, file_json(INBOX, "VOroot", "1", folder=True)))
        good = file_json("F1", INBOX, "a.mkv")
        answers = {
            "page": [listing(good, token="p2"), (500, {"error": "internal"})],
            "timeout": [listing(good, token="p2"), httpx.ReadTimeout("t")],
            "token_loop": [listing(good, token="p2"), listing(token="p2"), listing(token="p2")],
            "bad_entry": [listing(good, {"kind": "drive#file", "name": "x"})],
            "wrong_parent": [listing(good, file_json("F2", "elsewhere", "b.mkv"))],
            "slash": [listing(good, file_json("F2", INBOX, "a/b.mkv"))],
            "trashed_entry": [listing(good, file_json("F2", INBOX, "b.mkv", trashed=True))],
            "no_files_key": [(200, {"next_page_token": ""})],
            "error_code": [(200, {"error_code": 16, "next_page_token": "", "files": []})],
            "error_code_page_2": [listing(good, token="p2"),
                                  (200, {"error_code": 16, "next_page_token": "", "files": []})],
            "files_not_a_list": [(200, {"next_page_token": "", "files": None})],
        }[broken]
        wire.on("GET", "files", *answers)
        walk = await drive.children(INBOX)
        assert not walk.exhaustive
        assert {e.file_id for _, e in walk.entries} <= {"F1"}

    @pytest.mark.parametrize("root", [GONE, IN_BIN, (404, None), (200, file_json(INBOX, "VOroot", "1.mkv"))])
    async def test_a_folder_that_is_not_a_live_folder_is_never_listed_as_empty(self, wire, drive, root):
        wire.on("GET", f"files/{INBOX}", root, root)
        wire.on("GET", "files", listing())
        for walk in (await drive.walk(INBOX), await drive.children(INBOX)):
            assert walk.entries == () and not walk.exhaustive
        assert [r[1] for r in wire.requests] == [f"files/{INBOX}", f"files/{INBOX}"]

    async def test_a_loop_or_a_folder_deeper_than_the_limit_is_not_exhaustive(self, wire):
        drive = PikPakDrive(Session(wire), "pikpak:x", max_depth=1)
        folder = (200, file_json(INBOX, "VOroot", "1", folder=True))
        wire.on("GET", f"files/{INBOX}", folder, folder)
        wire.answer("GET", "files/D1", lambda _p, _b: (200, file_json("D1", INBOX, "a", folder=True)))
        wire.answer("GET", "files", lambda params, _: {
            INBOX: listing(file_json("D1", INBOX, "a", folder=True)),
            "D1": listing(file_json("D2", "D1", "b", folder=True)),
        }[params["parent_id"]])
        deep = await drive.walk(INBOX)
        assert not deep.exhaustive and [p for p, _ in deep.entries] == ["a", "a/b"]
        looped = PikPakDrive(Session(wire), "pikpak:x")
        wire.answer("GET", "files", lambda params, _: {
            INBOX: listing(file_json("D1", INBOX, "a", folder=True)),
            "D1": listing(file_json(INBOX, "D1", "back", folder=True)),
        }[params["parent_id"]])
        walk = await looped.walk(INBOX)
        assert not walk.exhaustive and [p for p, _ in walk.entries] == ["a"]


class TestAWalkOfAFolderOfSubfolders:
    """What the inbox cleanup reads (``check_empty_inbox_folder``): a
    multi-file torrent's attempt folder that holds only its torrent's folder,
    empty or nested, is exhaustive with no file; one file anywhere in it, done
    or not, is listed."""

    RELEASE = "[TV版&无修版] Show - EP05"

    def tree(self, wire, deepest: list) -> None:
        wire.on("GET", f"files/{INBOX}", (200, file_json(INBOX, "VOroot", "979", folder=True)))
        wire.answer("GET", "files/D1", lambda _p, _b: (200, file_json("D1", INBOX, self.RELEASE, folder=True)))
        wire.answer("GET", "files/D2", lambda _p, _b: (200, file_json("D2", "D1", "Extras", folder=True)))
        pages = {INBOX: listing(file_json("D1", INBOX, self.RELEASE, folder=True)),
                 "D1": listing(file_json("D2", "D1", "Extras", folder=True)),
                 "D2": listing(*deepest)}
        wire.answer("GET", "files", lambda params, _: pages[params["parent_id"]])

    async def test_only_empty_subfolders_is_exhaustive_with_no_file(self, wire, drive):
        self.tree(wire, [])
        walk = await drive.walk(INBOX)
        assert walk.exhaustive and walk.files() == ()
        assert [(p, e.is_folder) for p, e in walk.entries] == [(self.RELEASE, True), (f"{self.RELEASE}/Extras", True)]

    @pytest.mark.parametrize("entry", [
        file_json("F1", "D2", "Show - 05.mp4", phase="PHASE_TYPE_RUNNING"),
        file_json("F1", "D2", "Show - 05.torrent", mime="application/x-bittorrent"),
        file_json("F1", "D2", "Show - 05.ass", size="0", mime="text/plain"),
    ])
    async def test_one_file_in_a_subfolder_is_listed(self, wire, drive, entry):
        self.tree(wire, [entry])
        walk = await drive.walk(INBOX)
        assert walk.exhaustive
        assert [(p, e.file_id) for p, e in walk.files()] == [(f"{self.RELEASE}/Extras/{entry['name']}", "F1")]

    async def test_a_subfolder_whose_page_fails_is_not_exhaustive(self, wire, drive):
        self.tree(wire, [])
        good = wire.routes[("GET", "files")]
        wire.answer("GET", "files", lambda params, body: (500, {"error": "internal"})
                    if params["parent_id"] == "D2" else good(params, body))
        walk = await drive.walk(INBOX)
        assert not walk.exhaustive and walk.files() == ()

    async def test_a_subfolder_moved_away_while_walked_is_not_exhaustive(self, wire, drive):
        self.tree(wire, [])
        wire.answer("GET", "files/D2", lambda _p, _b: (200, file_json("D2", "elsewhere", "Extras", folder=True)))
        walk = await drive.walk(INBOX)
        assert not walk.exhaustive and walk.files() == ()

    async def test_a_subfolder_past_the_depth_limit_is_not_exhaustive(self, wire):
        self.tree(wire, [])
        walk = await PikPakDrive(Session(wire), "pikpak:x", max_depth=1).walk(INBOX)
        assert not walk.exhaustive and walk.files() == ()

    async def test_a_subfolder_page_with_an_error_code_is_not_an_empty_page(self, wire, drive):
        self.tree(wire, [])
        good = wire.routes[("GET", "files")]
        wire.answer("GET", "files", lambda params, body: (200, {"error_code": 16, "next_page_token": "",
                                                                "files": []})
                    if params["parent_id"] == "D2" else good(params, body))
        walk = await drive.walk(INBOX)
        assert not walk.exhaustive and walk.files() == ()

    @pytest.mark.parametrize("bad_id", [" D2", "D2 ", "D/2"])
    async def test_a_subfolder_with_a_malformed_id_is_not_walked_into(self, wire, drive, bad_id):
        self.tree(wire, [])
        pages = {INBOX: listing(file_json("D1", INBOX, self.RELEASE, folder=True)),
                 "D1": listing(file_json(bad_id, "D1", "Extras", folder=True))}
        wire.answer("GET", "files", lambda params, _: pages[params["parent_id"]])
        walk = await drive.walk(INBOX)
        assert not walk.exhaustive and walk.files() == ()
        assert all(r[1] != f"files/{bad_id}" for r in wire.requests)


def task_json(task_id, file_id, phase="PHASE_TYPE_COMPLETE", **extra):
    return {
        "kind": "drive#task", "id": task_id, "name": "[Group] Show - 11 [1080p].mkv", "type": "offline",
        "user_id": "U0", "statuses": [], "status_size": 1, "params": {"url": "magnet:?xt=urn:btih:" + "a" * 40},
        "file_id": file_id, "file_name": "[Group] Show - 11 [1080p].mkv", "file_size": "580000000",
        "message": "Saved", "created_time": "2026-12-03T05:00:00.000+08:00",
        "updated_time": "2026-12-03T05:00:00.000+08:00", "third_task_id": "", "phase": phase, "progress": 100,
        "icon_link": "", "callback": "", "space": "", **extra,
    }


class TestTasks:
    async def test_submit_sends_the_url_into_the_folder_and_reads_the_task(self, wire, drive):
        wire.on("POST", "files", (200, {"upload_type": "UPLOAD_TYPE_URL", "url": {"kind": "upload#url"},
                                        "file": None, "task": task_json("T1", "F1", "PHASE_TYPE_RUNNING")}))
        task = await drive.submit("magnet:?xt=urn:btih:" + "a" * 40, INBOX)
        assert (task.task_id, task.phase, task.root_file_id, task.file_size) == ("T1", "running", "F1", 580000000)
        [(_, _, _, body)] = wire.requests
        assert body["parent_id"] == INBOX and body["upload_type"] == "UPLOAD_TYPE_URL"
        assert body["url"] == {"url": "magnet:?xt=urn:btih:" + "a" * 40} and body["folder_type"] == ""

    async def test_submit_never_sends_a_download_to_my_pack(self, wire, drive):
        with pytest.raises(ValueError):
            await drive.submit("magnet:?", "")
        wire.on("POST", "files", (200, {"task": None}))
        with pytest.raises(DriveError, match="no task"):
            await drive.submit("magnet:?", INBOX)

    def test_task_phases_and_errors(self):
        assert task_state(task_json("T", "F", "PHASE_TYPE_PENDING")).phase == "pending"
        dead = task_state(task_json("T", "", "PHASE_TYPE_ERROR", params={"error_detail": "dead"}))
        assert dead.error_detail == "dead"
        failed = task_state(task_json("T", "", "PHASE_TYPE_ERROR"))
        assert (failed.phase, failed.root_file_id, failed.error_detail) == ("error", None, "Saved")
        assert task_state(task_json("T", "F", "PHASE_TYPE_SOMETHING")).phase == "pending"
        for bad in ({"file_id": "F", "phase": "PHASE_TYPE_RUNNING"}, task_json("", "F"), task_json("T", "F", ["x"]),
                    task_json("T", "F", None), task_json("T", 7), ["T"]):
            with pytest.raises(DriveError):
                task_state(bad)

    async def test_task_reads_every_page_of_every_phase(self, wire, drive):
        wire.on("GET", "tasks", (200, {"tasks": [task_json("T1", "F1")], "next_page_token": "n"}),
                (200, {"tasks": [task_json("T2", "F2", "PHASE_TYPE_ERROR")], "next_page_token": ""}))
        assert (await drive.task("T2")).phase == "error"
        params = wire.requests[0][2]
        assert params["type"] == "offline"
        assert json.loads(params["filters"])["phase"]["in"].split(",") == [
            "PHASE_TYPE_RUNNING", "PHASE_TYPE_ERROR", "PHASE_TYPE_COMPLETE", "PHASE_TYPE_PENDING"]
        wire.on("GET", "tasks", (200, {"tasks": [], "next_page_token": ""}))
        assert await drive.task("T9") is None
        wire.on("GET", "tasks", (500, {"error": "internal"}))
        with pytest.raises(DriveError):
            await drive.task("T1")

    async def test_tasks_in_are_the_tasks_whose_root_is_in_the_folder(self, wire, drive):
        folder = (200, file_json(INBOX, "VOroot", "1", folder=True))
        wire.on("GET", "tasks", (200, {"tasks": [task_json("T1", "F1"), task_json("T2", "F7"),
                                                 task_json("T3", "", "PHASE_TYPE_RUNNING")],
                                       "next_page_token": ""}))
        wire.on("GET", f"files/{INBOX}", folder)
        wire.on("GET", "files", listing(file_json("F1", INBOX, "a.mkv")))
        assert [t.task_id for t in await drive.tasks_in(INBOX)] == ["T1"]
        wire.on("GET", "tasks", (200, {"tasks": [task_json("T1", "F1")], "next_page_token": ""}))
        wire.on("GET", f"files/{INBOX}", folder)
        wire.on("GET", "files", (500, {}))
        with pytest.raises(DriveError, match="in full"):
            await drive.tasks_in(INBOX)

    async def test_forget_task_never_deletes_its_files(self, wire, drive):
        wire.on("DELETE", "tasks", (200, {}))
        assert await drive.forget_task("T1") is None
        assert wire.requests == [("DELETE", "tasks", {"task_ids": "T1", "delete_files": "false"}, None)]
        wire.on("DELETE", "tasks", (400, {"error": "task_not_found"}))
        with pytest.raises(DriveError):
            await drive.forget_task("T1")


class TestWrites:
    async def test_each_write_names_only_ids_and_returns_none(self, wire, drive):
        for route in (("POST", "files:batchMove"), ("PATCH", "files/F1"), ("POST", "files:batchTrash"),
                      ("POST", "files:batchUntrash")):
            wire.on(*route, (200, {"task_id": ""}))
        assert await drive.move("F1", "D2") is None
        assert await drive.rename("F1", "Show S01E11.mkv") is None
        assert await drive.trash("F1") is None
        assert await drive.untrash("F1") is None
        assert wire.writes() == [
            ("POST", "files:batchMove", None, {"ids": ["F1"], "to": {"parent_id": "D2"}}),
            ("PATCH", "files/F1", None, {"name": "Show S01E11.mkv"}),
            ("POST", "files:batchTrash", None, {"ids": ["F1"]}),
            ("POST", "files:batchUntrash", None, {"ids": ["F1"]}),
        ]

    async def test_a_move_never_goes_to_the_root(self, wire, drive):
        for bad in ("", None):
            with pytest.raises(ValueError):
                await drive.move("F1", bad)
        assert wire.requests == []

    @pytest.mark.parametrize("answer", [
        (400, {"error": "file_name_duplicated", "error_description": "The file name cannot be repeated"}),
        (500, None),
        httpx.ReadTimeout("timed out"),
    ])
    async def test_a_refused_or_unanswered_write_raises(self, wire, drive, answer):
        wire.on("POST", "files:batchMove", answer)
        with pytest.raises(DriveError):
            await drive.move("F1", "D2")

    async def test_a_rename_to_the_name_it_has_returns(self, wire, drive):
        wire.on("PATCH", "files/F1", (400, {"error": "invalid_argument", "error_description": "name not changed"}))
        assert await drive.rename("F1", "a.mkv") is None
        for bad in ("", "a/b.mkv", "..", " a.mkv"):
            with pytest.raises(ValueError):
                await drive.rename("F1", bad)

    def test_no_lookup_by_name_or_hash_and_no_permanent_delete(self):
        names = set(dir(PikPakDrive))
        for forbidden in ("find_file_or_folder_id_by_name", "resolve_file_id", "file_id_for", "delete_file_forever",
                          "delete_forever", "find_file_id_by_path"):
            assert forbidden not in names


class TestFolders:
    async def test_a_child_folder_is_made_by_parent_id(self, wire, drive):
        wire.on("POST", "files", (200, {"upload_type": "UPLOAD_TYPE_UNKNOWN",
                                        "file": file_json("D9", INBOX, "17", folder=True), "task": None}))
        wire.on("GET", "files/D9", (200, file_json("D9", INBOX, "17", folder=True)))
        assert await drive.create_child_folder(INBOX, "17") == "D9"
        assert wire.requests == [("POST", "files", None, {"kind": "drive#folder", "name": "17", "parent_id": INBOX}),
                                 ("GET", "files/D9", None, None)]

    async def test_a_taken_name_answers_the_one_folder_of_that_name(self, wire, drive):
        taken = (400, {"error": "file_duplicated_name", "error_description": "The file name cannot be repeated"})
        wire.on("POST", "files", taken)
        wire.on("GET", "files", listing(file_json("D9", INBOX, "17", folder=True), file_json("F1", INBOX, "17x")))
        wire.on("GET", "files/D9", (200, file_json("D9", INBOX, "17", folder=True)))
        assert await drive.create_child_folder(INBOX, "17") == "D9"
        wire.on("POST", "files", taken)
        wire.on("GET", "files", listing(file_json("F1", INBOX, "17")))
        with pytest.raises(DriveError, match="not one folder"):
            await drive.create_child_folder(INBOX, "17")
        wire.on("POST", "files", taken)
        wire.on("GET", "files", listing())
        with pytest.raises(DriveError, match="lists no such folder"):
            await drive.create_child_folder(INBOX, "17")

    async def test_a_folder_made_elsewhere_or_another_error_raises(self, wire, drive):
        wire.on("POST", "files", (200, {"file": file_json("D9", "VOroot", "17", folder=True)}))
        with pytest.raises(DriveError):
            await drive.create_child_folder(INBOX, "17")
        wire.on("POST", "files", (500, {"error": "internal"}))
        with pytest.raises(DriveError):
            await drive.create_child_folder(INBOX, "17")
        with pytest.raises(ValueError):
            await drive.create_child_folder("", "17")


class TestIsUnder:
    def chain(self, wire, links: dict):
        def answer(file_id):
            parent = links[file_id]
            if isinstance(parent, tuple):
                return parent
            return 200, file_json(file_id, parent, file_id, folder=file_id != "F1")
        for file_id in links:
            wire.answer("GET", f"files/{file_id}", lambda _p, _b, f=file_id: answer(f))

    async def test_the_parent_chain_reaches_the_inbox(self, wire, drive):
        self.chain(wire, {"F1": "D2", "D2": "D1", "D1": INBOX, INBOX: "VOroot"})
        assert await drive.is_under("F1", INBOX) is True
        assert await drive.is_under("F1", "D2") is True

    async def test_a_chain_that_reaches_the_root_elsewhere_is_false(self, wire, drive):
        self.chain(wire, {"F1": "D2", "D2": "SEASON", "SEASON": ""})
        assert await drive.is_under("F1", INBOX) is False

    async def test_a_link_not_live_or_a_loop_is_unknown(self, wire, drive):
        self.chain(wire, {"F1": "D2", "D2": (404, None)})
        assert await drive.is_under("F1", INBOX) is None
        self.chain(wire, {"F1": "D2", "D2": GONE})
        assert await drive.is_under("F1", INBOX) is None
        self.chain(wire, {"F1": "D2", "D2": "D3", "D3": "D2"})
        assert await drive.is_under("F1", INBOX) is None

    async def test_a_chain_deeper_than_the_limit_is_unknown(self, wire):
        drive = PikPakDrive(Session(wire), "pikpak:x", max_depth=2)
        self.chain(wire, {"F1": "D1", "D1": "D2", "D2": "D3", "D3": "D4", "D4": INBOX})
        assert await drive.is_under("F1", INBOX) is None
