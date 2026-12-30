"""Regressions of the second U5a review round (2026-12-04): six daily
problems one owner can run into, each proven by an independent probe.

P1-A a SWITCH of one episode of a multi-episode torrent never takes another
episode's subtitle; P1-B a release last rejected from the shelf is never
taken back, even after an earlier inbox rejection and take back; P1-C an old
cut's own subtitle a SWITCH could not shelve is listed and
``retry-subtitles`` shelves it before the new cut's takes the name; P1-D
``assign-episode`` answers ``done`` only for a committed place; P1-E a later
refusal never makes the op compensate while an earlier write of the official
move may still land; P1-F a swap from before the ledger is restored only into
a Season folder still under the library and only as a video."""

from __future__ import annotations

from sqlalchemy import update

from module.domain.ledger_states import FileKind, Placement, Seen, StepState
from module.domain.models.ledger import LedgerStep
from module.domain.stop_record import EVERY_WRITE_REFUSED, WRITE_UNCONFIRMED
from module.services.downloader.cloud_drive import (
    DriveError,
    FileStat,
    WriteOutcomeUnknown,
)
from module.services.ledger_executor import PASSES_FOR_OWNER
from tests.ledger_ops_helpers import MKV
from tests.test_ledger import test_u5a_api
from tests.test_ledger.test_rc01_rc14_u5a import (
    official_of,
    owner_moves,
    waiting_release,
)
from tests.test_ledger.test_u5a_api import episodes
from tests.test_ledger.test_u5a_fix1 import act, cold_season
from tests.test_ledger.test_u5a_legacy_swaps import leftover_swap
from tests.tidy_helpers import SEASON

ow = test_u5a_api.ow
api = test_u5a_api.api


def cuts(episode: int, lang: str = "tc", *, uncensored_subtitle: bool = False) -> dict:
    stem = f"[A] Show - {episode:02d}"
    files = {
        f"TV/{stem} [TV].mkv": (800, MKV),
        f"Uncensored/{stem} [Uncensored].mkv": (900, MKV),
        f"TV/{stem} [TV].{lang}.ass": (12, "text/plain"),
    }
    if uncensored_subtitle:
        files[f"Uncensored/{stem} [Uncensored].{lang}.ass"] = (13, "text/plain")
    return files


def row_of(rows, suffix):
    return next(r for r in rows if r.source_rel_path.endswith(suffix))


# P1-A


async def test_switch_moves_only_its_own_episodes_subtitle(ow, api):
    _, attempt = await ow.placed("[A] Show", files={**cuts(3, "sc"), **cuts(4)})
    rows = await ow.ledger(attempt)
    e3_sub, e4_sub = row_of(rows, "03 [TV].sc.ass"), row_of(rows, "04 [TV].tc.ass")
    e3_before = ow.drive.path_of(e3_sub.file_id)
    e4 = (await episodes(api))["E04"]
    answer = await act(api, e4, "switch", e4["shelf"][0])
    assert answer.json()["op_state"] == "committed"
    assert ow.drive.path_of(e4_sub.file_id) == f"{SEASON}/Show S01E04.tc.ass"
    assert ow.drive.path_of(e3_sub.file_id) == e3_before
    e3 = (await episodes(api))["E03"]
    answer = await act(api, e3, "switch", e3["shelf"][0])
    assert answer.json()["op_state"] == "committed"
    assert ow.drive.path_of(e3_sub.file_id) == f"{SEASON}/Show S01E03.sc.ass"
    assert ow.drive.path_of(e4_sub.file_id) == f"{SEASON}/Show S01E04.tc.ass"


# P1-B


async def test_a_release_last_rejected_from_the_shelf_is_not_taken_back(ow, api):
    _, _, attempt, _, _ = await waiting_release(ow)
    video = next(r.file_id for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO)

    async def slot():
        return (await episodes(api))["E03"]

    async def done(action, group):
        current = await slot()
        answer = await act(api, current, action, current[group][0])
        assert (answer.status_code, answer.json()["result"]) == (200, "done"), answer.json()

    await done("reject", "awaiting")
    assert (await slot())["rejected"][0]["can_take_back"] is True
    await done("take-back", "rejected")
    await done("replace", "awaiting")
    await done("switch", "shelf")
    await done("reject", "shelf")
    current = await slot()
    (rejected,) = current["rejected"]
    detail = (await api.get(f"/api/v1/ledger/versions/{current['slot_id']}")).json()
    assert rejected["file"]["file_id"] == video and ow.drive.nodes[video].trashed
    assert rejected["can_take_back"] is False
    assert [r["can_take_back"] for r in detail["rejected"]] == [False]
    before = len(ow.drive.write_calls)
    answer = await act(api, current, "take-back", rejected)
    assert (answer.status_code, answer.json()["code"]) == (422, "cannot_take_back")
    assert ow.drive.write_calls[before:] == [] and ow.drive.nodes[video].trashed


# P1-C


async def test_retry_subtitles_shelves_the_old_cuts_subtitle_a_switch_left_official(ow, api, monkeypatch):
    _, attempt = await ow.placed("[A] Show - 03", files=cuts(3, uncensored_subtitle=True))
    rows = await ow.ledger(attempt)
    (outgoing,) = [r for r in rows if r.kind is FileKind.SUBTITLE and r.placement is Placement.OFFICIAL]
    (incoming,) = [r for r in rows if r.kind is FileKind.SUBTITLE and r.placement is not Placement.OFFICIAL]
    slot = (await episodes(api))["E03"]
    original = ow.drive.move

    async def move(file_id, parent):
        if file_id == outgoing.file_id:
            raise DriveError("HTTP 403: this subtitle cannot be moved")
        await original(file_id, parent)

    monkeypatch.setattr(ow.drive, "move", move)
    answer = await act(api, slot, "switch", slot["shelf"][0])
    assert answer.json()["op_state"] == "committed"
    assert ow.drive.path_of(outgoing.file_id) == f"{SEASON}/Show S01E03.tc.ass"
    listed = (await api.get("/api/v1/ledger/attention")).json()["subtitles"]
    assert [(s["slot_id"], sorted(f["file_id"] for f in s["files"])) for s in listed] == [
        (slot["slot_id"], sorted([outgoing.file_id, incoming.file_id]))]
    monkeypatch.setattr(ow.drive, "move", original)
    retry = await api.post(f"/api/v1/ledger/episodes/{slot['slot_id']}/retry-subtitles")
    assert (retry.status_code, retry.json()["result"]) == (200, "done")
    shelf = (await episodes(api))["E03"]["shelf"][0]["file"]["name"]
    assert ow.drive.path_of(outgoing.file_id) == f"{SEASON}/.versions/{shelf[:-len('.mkv')]}.tc.ass"
    assert ow.drive.path_of(incoming.file_id) == f"{SEASON}/Show S01E03.tc.ass"
    assert (await api.get("/api/v1/ledger/attention")).json()["subtitles"] == []


async def test_retry_subtitles_leaves_a_shared_and_an_owner_subtitle(ow, api):
    files = {**cuts(3), "[A] Show - 03.sc.ass": (10, "text/plain")}
    _, attempt = await ow.placed("[A] Show - 03", files=files)
    shared = row_of(await ow.ledger(attempt), "Show - 03.sc.ass")
    manual = ow.drive.put_file(ow.folder(SEASON), "Show S01E03.jp.ass", size=9)
    slot = (await episodes(api))["E03"]
    retry = await api.post(f"/api/v1/ledger/episodes/{slot['slot_id']}/retry-subtitles")
    assert (retry.status_code, retry.json()["code"]) == (422, "nothing_to_retry")
    assert ow.drive.path_of(shared.file_id) == f"{SEASON}/Show S01E03.sc.ass"
    assert ow.drive.path_of(manual) == f"{SEASON}/Show S01E03.jp.ass"


# P1-D


async def ambiguous(ow):
    name = "[A] Show - 04 [1080p].mkv"
    title = "[A] Show - 03 [1080p]"
    torrent = await ow.torrent(title, {name: 700})
    attempt = await ow.complete(torrent, {name: (700, MKV)}, root_name=title)
    await ow.tidy_attempt(attempt)
    return attempt, (await ow.ledger(attempt))[0].file_id


async def test_assign_with_a_file_pikpak_cannot_show_yet_waits(ow, api, monkeypatch):
    attempt, file_id = await ambiguous(ow)
    original = ow.drive.stat

    async def stat(key):
        return FileStat(Seen.NOT_VISIBLE) if key == file_id else await original(key)

    monkeypatch.setattr(ow.drive, "stat", stat)
    answer = await api.post(f"/api/v1/ledger/attempts/{attempt}/assign-episode", json={"episode": 4})
    body = answer.json()
    assert (answer.status_code, body["result"], body["code"], body["op_id"]) == (
        202, "waiting", "waiting_for_files", None)
    monkeypatch.setattr(ow.drive, "stat", original)
    await ow.tidy_pass()
    assert ow.drive.path_of(file_id) == f"{SEASON}/Show S01E04.mkv"


async def test_assign_to_an_episode_with_an_official_video_needs_the_owner(ow, api):
    await ow.placed("[A] Show - 04 [1080p].mkv")
    attempt, file_id = await ambiguous(ow)
    answer = await api.post(f"/api/v1/ledger/attempts/{attempt}/assign-episode", json={"episode": 4})
    slot = (await episodes(api))["E04"]
    body = answer.json()
    assert (answer.status_code, body["result"], body["code"], body["slot_id"]) == (
        202, "needs_owner", "awaiting_decision", slot["slot_id"])
    assert slot["awaiting"][0]["file"]["file_id"] == file_id


# P1-E


async def test_an_unanswered_official_move_is_never_sent_again_until_it_lands(ow, monkeypatch):
    _, _, attempt, slot, member = await waiting_release(ow)
    old = (await official_of(ow, slot.id))[0].file_id
    new = next(r.file_id for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO)
    original, season = ow.drive.move, ow.folder(SEASON)
    calls = 0

    async def move(file_id, parent):
        nonlocal calls
        if (file_id, parent) != (new, season):
            await original(file_id, parent)
            return
        calls += 1
        if calls == 1:
            ow.drive.move_lag = 100
            await original(file_id, parent)
            ow.drive.move_lag = 0
            raise WriteOutcomeUnknown("HTTP 408 after accepting the move")
        raise DriveError("HTTP 403 refusing this resend")

    monkeypatch.setattr(ow.drive, "move", move)
    first = await ow.op("replace", slot.id, member.id, slot.version)
    assert first.op_state == "running"
    await ow.tidy_pass()
    op = (await ow.ops())[-1]
    assert (calls, op.state.value) == (1, "running")
    assert ow.drive.late_moves(new) == 1 and ow.drive.overlapping_writes == []
    assert "/recovery/" in ow.drive.path_of(old)
    ow.drive.land_now(new)
    await ow.tidy_pass()
    await ow.tidy_pass()
    op = (await ow.ops())[-1]
    assert op.state.value == "committed"
    assert ow.drive.path_of(new) == f"{SEASON}/Show S01E03.mkv"
    assert ow.drive.path_of(old).startswith(f"{SEASON}/.versions/")


async def test_an_official_move_refused_from_its_first_write_still_rolls_back(ow, monkeypatch):
    _, _, attempt, slot, member = await waiting_release(ow)
    old = (await official_of(ow, slot.id))[0].file_id
    new = next(r.file_id for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO)
    original, season = ow.drive.move, ow.folder(SEASON)

    async def move(file_id, parent):
        if (file_id, parent) == (new, season):
            raise DriveError("HTTP 403 refusing the official move")
        await original(file_id, parent)

    monkeypatch.setattr(ow.drive, "move", move)
    first = await ow.op("replace", slot.id, member.id, slot.version)
    assert first.op_state == "rolled_back"
    assert ow.drive.path_of(old) == f"{SEASON}/Show S01E03.mkv"
    failed = [s for s in await ow.steps(first.op_id) if s.state is StepState.FAILED]
    assert [s.file_ref for s in failed] and all(EVERY_WRITE_REFUSED in s.detail for s in failed)


async def test_a_sent_step_without_a_record_of_its_writes_is_never_sent_again(ow, monkeypatch):
    _, _, attempt, slot, member = await waiting_release(ow)
    new = next(r.file_id for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO)
    original, season = ow.drive.move, ow.folder(SEASON)
    calls = 0

    async def move(file_id, parent):
        nonlocal calls
        if (file_id, parent) != (new, season):
            await original(file_id, parent)
            return
        calls += 1
        if calls == 1:
            raise WriteOutcomeUnknown("HTTP 408")
        raise DriveError("HTTP 403")

    monkeypatch.setattr(ow.drive, "move", move)
    first = await ow.op("replace", slot.id, member.id, slot.version)
    assert first.op_state == "running"
    official = next(s for s in await ow.steps(first.op_id) if s.state is StepState.SENT)
    assert EVERY_WRITE_REFUSED not in (official.detail or "")
    await ow.session.execute(update(LedgerStep).where(LedgerStep.id == official.id).values(detail=None))
    await ow.session.commit()
    for _ in range(PASSES_FOR_OWNER - 1):
        await ow.tidy_pass()
    op = (await ow.ops())[-1]
    assert (op.state.value, calls) == ("running", 1)
    await ow.tidy_pass()
    op = (await ow.ops())[-1]
    assert (op.state.value, op.error_code, calls) == ("needs_owner", WRITE_UNCONFIRMED, 1)


# P1-F


async def test_legacy_restore_refuses_a_season_folder_the_owner_moved_out_of_the_library(ow, api):
    swap, _, _, old = await leftover_swap(ow)
    await owner_moves(ow, ow.folder(SEASON), await ow.drive.ensure_folder("/Personal"))
    before = len(ow.drive.write_calls)
    answer = await api.post(f"/api/v1/ledger/legacy-swaps/{swap}/restore")
    assert (answer.status_code, answer.json()["probe"]["reason"]) == (422, "season_folder_outside_library")
    assert ow.drive.write_calls[before:] == [] and ow.drive.nodes[old].trashed


async def test_legacy_restore_waits_while_the_season_folder_chain_cannot_be_read(ow, api):
    swap, _, _, old = await leftover_swap(ow)
    show = ow.drive.nodes[ow.folder(SEASON)].parent_id
    ow.drive.blind(show, times=100)
    before = len(ow.drive.write_calls)
    answer = await api.post(f"/api/v1/ledger/legacy-swaps/{swap}/restore")
    assert (answer.status_code, answer.json()["probe"]["reason"]) == (422, "season_folder_not_visible")
    assert ow.drive.write_calls[before:] == []


async def test_legacy_restore_refuses_a_subtitle_extension(ow, api):
    _, old = await cold_season(ow, name="Show S01E03.ass")
    before = len(ow.drive.write_calls)
    answer = await api.post("/api/v1/ledger/legacy-swaps/1/restore")
    assert (answer.status_code, answer.json()["probe"]["reason"]) == (422, "not_a_video")
    assert ow.drive.write_calls[before:] == [] and ow.drive.nodes[old].trashed
