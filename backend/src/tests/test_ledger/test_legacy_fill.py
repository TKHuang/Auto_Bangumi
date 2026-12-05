"""The owner fills the official place of an episode whose old version has no
file ID and whose Season folder holds no video under the official name (令和
EP01): ``POST /ledger/episodes/{id}/legacy-fill`` against a real SQLite ledger
and FakeDrive."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import update

from module.domain.ledger_states import MemberDisposition, Placement
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import SlotMember
from module.domain.models.ledger import CloudFile, LedgerOp, LegacyBindCandidate
from module.services.downloader.cloud_drive import DriveError
from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, LIBRARY
from tests.ledger_ops_helpers import MKV
from tests.test_ledger import test_u6_legacy_binding_api as binding_api
from tests.test_ledger.test_u6_legacy_binding_api import confirmation
from tests.tidy_helpers import SEASON

lib = binding_api.lib
api = binding_api.api

CUTS = {"[A] Show - 01 [TV].mkv": (900, MKV), "[A] Show - 01 [Uncensored].mkv": (1000, MKV)}


async def emptied(lib):
    """EP01's old version has no file ID, the owner removed its video, and a
    release with two cuts waits in the inbox; the audit found no file."""
    old = await lib.old_episode(number=1)
    lib.drive.vanish(old.file_id)
    _, attempt = await lib.single("[A] Show - 01", files=CUTS, salt="two-cuts")
    tidy = await lib.tidy_attempt(attempt)
    assert tidy.op_id is None and tidy.waiting_slots == [old.slot_id]
    return old


async def audited(lib, api, old) -> dict:
    audit = await api.post(f"/api/v1/ledger/episodes/{old.slot_id}/legacy-audit")
    assert (audit.status_code, audit.json()["code"]) == (200, "no_file")
    lib.drive.write_calls.clear()
    return await lib.view(old.slot_id)


def fill_body(shown: dict, member_id: int) -> dict:
    binding = shown["legacy_binding"]
    return {"member_id": member_id, "shown_active_member_id": binding["member_id"],
            "fingerprint": binding["audit"]["fingerprint"], "shown_slot_version": shown["slot_version"]}


def moved(lib) -> set[str]:
    """The files the drive was asked to move, rename or trash."""
    return {args[0] for name, args in lib.drive.write_calls if name in ("move", "rename", "trash", "untrash")}


def cut(shown: dict, edition: str) -> dict:
    return next(m for m in shown["awaiting"] if m["edition_kind"] == edition)


async def fill(api, old, body: dict):
    return await api.post(f"/api/v1/ledger/episodes/{old.slot_id}/legacy-fill", json=body)


async def nothing_moved(lib, old, shown: dict) -> None:
    after = await lib.view(old.slot_id)
    assert after["active"]["member_id"] == old.member_id
    assert {m["member_id"] for m in after["awaiting"]} == {m["member_id"] for m in shown["awaiting"]}
    assert all(m["file"]["placement"] == "inbox" for m in after["awaiting"])
    assert lib.drive.write_calls == []
    assert not await lib.ops()


@pytest.mark.parametrize("picked,other", [("tv", "uncensored"), ("uncensored", "tv")])
async def test_the_picked_cut_fills_the_official_place_and_its_other_cut_goes_to_the_shelf(lib, api, picked, other):
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    chosen, sibling = cut(shown, picked), cut(shown, other)

    reply = await fill(api, old, fill_body(shown, chosen["member_id"]))

    body = reply.json()
    assert (reply.status_code, body["result"], body["action"], body["member_id"]) == (
        200, "done", "legacy_fill", chosen["member_id"])
    (followup,) = body["followups"]
    assert (followup["action"], followup["result"], followup["member_id"]) == ("shelve", "done", sibling["member_id"])
    after = await lib.view(old.slot_id)
    assert after["active"]["member_id"] == chosen["member_id"]
    assert after["active"]["file"]["placement"] == "official"
    assert after["legacy_binding"] is None and not after["legacy_without_file_id"]
    assert lib.drive.path_of(chosen["file"]["file_id"]) == f"{SEASON}/Show S01E01.mkv"
    assert after["awaiting"] == [] and not after["has_new_version"]
    assert [m["member_id"] for m in after["shelf"]] == [sibling["member_id"]]
    assert lib.drive.path_of(sibling["file"]["file_id"]).startswith(f"{SEASON}/.versions/Show S01E01 - ")
    assert "Show S01E01.mkv" in lib.names(SEASON)
    assert moved(lib) == {chosen["file"]["file_id"], sibling["file"]["file_id"]}
    fill_op, shelve_op = await lib.ops()
    assert (fill_op.kind.value, fill_op.trigger.value, fill_op.state.value) == ("place", "owner", "committed")
    assert fill_op.season_scope is not None and shelve_op.season_scope is None
    assert {s.file_ref for s in await lib.steps(fill_op.id)} == {chosen["file"]["file_ref"]}
    assert (shelve_op.kind.value, shelve_op.trigger.value, shelve_op.state.value) == ("place", "owner", "committed")
    assert {s.file_ref for s in await lib.steps(shelve_op.id)} == {sibling["file"]["file_ref"]}
    for op in (fill_op, shelve_op):
        assert all(step.state.value == "verified" for step in await lib.steps(op.id))
    kept = await lib.rows(SlotMember, SlotMember.id == old.member_id)
    assert kept and kept[0].file_ref is None and kept[0].disposition is not MemberDisposition.REJECTED
    assert await lib.rows(LegacyBindCandidate, LegacyBindCandidate.slot_member_id == old.member_id)
    assert (await lib.slot("E01")).active_member_id == chosen["member_id"]


async def test_after_a_fill_the_shelved_cut_takes_the_usual_switch(lib, api):
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    assert (await fill(api, old, fill_body(shown, cut(shown, "tv")["member_id"]))).status_code == 200
    after = await lib.view(old.slot_id)
    url = f"/api/v1/ledger/episodes/{old.slot_id}/switch"
    reply = await api.post(url, json={"member_id": cut(shown, "uncensored")["member_id"],
                                      "shown_slot_version": after["slot_version"]})
    assert (reply.status_code, reply.json()["result"]) == (200, "done")
    final = await lib.view(old.slot_id)
    assert final["active"]["edition_kind"] == "uncensored"
    assert [m["edition_kind"] for m in final["shelf"]] == ["tv"]


async def test_an_other_cut_that_cannot_be_shelved_stays_waiting_with_its_reason(lib, api):
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    chosen, sibling = cut(shown, "uncensored"), cut(shown, "tv")
    versions = lib.make(f"{SEASON}/.versions")
    lib.drive.break_listing(versions)

    reply = await fill(api, old, fill_body(shown, chosen["member_id"]))

    body = reply.json()
    assert (reply.status_code, body["result"]) == (200, "done")
    (followup,) = body["followups"]
    assert (followup["result"], followup["code"], followup["member_id"]) == (
        "waiting", "listing_incomplete", sibling["member_id"])
    after = await lib.view(old.slot_id)
    assert after["active"]["member_id"] == chosen["member_id"]
    (waiting,) = after["awaiting"]
    assert waiting["member_id"] == sibling["member_id"] and waiting["extra_cut"] is True
    assert lib.drive.path_of(sibling["file"]["file_id"]).startswith(f"{INBOX}/a/")
    assert len(await lib.ops()) == 1


async def test_an_other_cut_left_waiting_after_a_fill_leaves_the_inbox_in_one_shelve(lib, api):
    """Prod's 令和 E01: the fill committed through the owner's retry, so its
    TV cut still waited as a new version beside the uncensored one."""
    old, shown, chosen, sibling, op_id = await refused_once(lib, api, picked="uncensored")
    assert (await retry(api, op_id)).json()["result"] == "done"
    after = await lib.view(old.slot_id)
    (waiting,) = after["awaiting"]
    assert waiting["member_id"] == sibling["member_id"] and waiting["extra_cut"] is True
    assert after["active"]["member_id"] == chosen["member_id"] and after["active"]["extra_cut"] is False
    lib.drive.write_calls.clear()

    reply = await api.post(f"/api/v1/ledger/episodes/{old.slot_id}/shelve",
                           json={"member_id": sibling["member_id"], "shown_slot_version": after["slot_version"]})

    assert (reply.status_code, reply.json()["result"], reply.json()["action"]) == (200, "done", "shelve")
    final = await lib.view(old.slot_id)
    assert final["awaiting"] == [] and not final["has_new_version"]
    assert final["active"]["member_id"] == chosen["member_id"]
    assert [m["member_id"] for m in final["shelf"]] == [sibling["member_id"]]
    assert lib.drive.path_of(chosen["file"]["file_id"]) == f"{SEASON}/Show S01E01.mkv"
    assert lib.drive.path_of(sibling["file"]["file_id"]).startswith(f"{SEASON}/.versions/Show S01E01 - ")
    assert moved(lib) == {sibling["file"]["file_id"]}
    attention = (await api.get("/api/v1/ledger/attention")).json()
    assert attention["legacy_bindings"] == [] and attention["ops"] == []
    lib.drive.write_calls.clear()
    stale = await api.post(f"/api/v1/ledger/episodes/{old.slot_id}/reject",
                           json={"member_id": sibling["member_id"], "shown_slot_version": after["slot_version"]})
    assert (stale.status_code, stale.json()["code"]) == (409, "version_conflict")
    assert lib.drive.write_calls == []
    assert lib.drive.path_of(sibling["file"]["file_id"]).startswith(f"{SEASON}/.versions/")


@pytest.mark.parametrize("name,mime,status,code", [
    ("Show S01E01.mp4", "video/mp4", 409, "listing_changed"),
    ("Show S01E01", None, 409, "name_taken"),
    ("show s01e01.MKV", MKV, 409, "listing_changed"),
    ("Show S01E01 [TV].mkv", MKV, 422, "other_video_of_episode"),
])
async def test_a_file_that_appeared_in_the_season_folder_stops_the_fill(lib, api, name, mime, status, code):
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    lib.drive.put_file(lib.folder(SEASON), name, mime_type=mime)

    reply = await fill(api, old, fill_body(shown, cut(shown, "uncensored")["member_id"]))

    assert (reply.status_code, reply.json()["code"]) == (status, code)
    await nothing_moved(lib, old, shown)


async def test_a_season_folder_not_listed_in_full_waits(lib, api):
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    lib.drive.break_listing(lib.folder(SEASON))
    reply = await fill(api, old, fill_body(shown, cut(shown, "tv")["member_id"]))
    assert (reply.status_code, reply.json()["result"], reply.json()["code"]) == (202, "waiting", "listing_incomplete")
    await nothing_moved(lib, old, shown)


@pytest.mark.parametrize("change,status,code", [
    ({"shown_slot_version": -1}, 409, "version_conflict"),
    ({"fingerprint": "0" * 64}, 409, "listing_changed"),
    ({"shown_active_member_id": 999}, 409, "changed"),
    ({"member_id": 999}, 404, "not_found"),
])
async def test_a_stale_or_foreign_page_writes_nothing(lib, api, change, status, code):
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    reply = await fill(api, old, {**fill_body(shown, cut(shown, "tv")["member_id"]), **change})
    assert (reply.status_code, reply.json()["code"]) == (status, code)
    await nothing_moved(lib, old, shown)


async def test_a_rejected_cut_cannot_fill(lib, api):
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    tv = cut(shown, "tv")
    url = f"/api/v1/ledger/episodes/{old.slot_id}"
    rejected = await api.post(f"{url}/reject", json={"member_id": tv["member_id"],
                                                     "shown_slot_version": shown["slot_version"]})
    assert rejected.status_code == 200
    lib.drive.write_calls.clear()
    now = await lib.view(old.slot_id)
    reply = await fill(api, old, fill_body(now, tv["member_id"]))
    assert (reply.status_code, reply.json()["code"]) == (422, "not_awaiting")
    assert lib.drive.write_calls == []
    assert (await lib.slot("E01")).active_member_id == old.member_id


async def test_a_name_taken_after_the_read_stops_for_the_owner_and_overwrites_nothing(lib, api):
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    season = lib.folder(SEASON)
    dropped: list[str] = []

    def owner_drops(name: str, args: tuple) -> None:
        if name in ("move", "rename") and not dropped:
            dropped.append(lib.drive.put_file(season, "Show S01E01", mime_type=None))

    lib.drive.on_call = owner_drops
    reply = await fill(api, old, fill_body(shown, cut(shown, "tv")["member_id"]))
    lib.drive.on_call = None

    body = reply.json()
    assert (reply.status_code, body["result"], body["code"]) == (202, "needs_owner", "name_taken")
    assert lib.drive.path_of(dropped[0]) == f"{SEASON}/Show S01E01"
    assert "Show S01E01.mkv" not in lib.names(SEASON)
    assert (await lib.slot("E01")).active_member_id == old.member_id
    after = await lib.view(old.slot_id)
    other = cut(shown, "uncensored")
    assert other["member_id"] in {m["member_id"] for m in after["awaiting"]}
    assert lib.drive.path_of(other["file"]["file_id"]).startswith(f"{INBOX}/a/")
    assert moved(lib) == {cut(shown, "tv")["file"]["file_id"]}


async def test_a_crash_mid_op_resumes_and_moves_only_the_picked_cut(lib, api):
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    chosen, sibling = cut(shown, "uncensored"), cut(shown, "tv")
    armed: list[str] = []

    def crash_after_first_file_write(name: str, args: tuple) -> None:
        if name in ("move", "rename") and not armed:
            armed.append(name)
            lib.drive.crash_after(1)

    lib.drive.on_call = crash_after_first_file_write
    with pytest.raises(Crash):
        await fill(api, old, fill_body(shown, chosen["member_id"]))
    lib.drive.on_call = None
    await lib.session.rollback()
    await lib.settle()

    (op,) = await lib.ops()
    assert op.state.value == "committed"
    assert lib.drive.path_of(chosen["file"]["file_id"]) == f"{SEASON}/Show S01E01.mkv"
    assert moved(lib) == {chosen["file"]["file_id"]}
    row = (await lib.rows(CloudFile, CloudFile.id == sibling["file"]["file_ref"]))[0]
    assert Placement(row.placement) is Placement.INBOX and row.op_id is None
    assert (await lib.slot("E01")).active_member_id == chosen["member_id"]


async def test_an_old_video_still_in_place_is_bound_and_replaced_as_before(lib, api):
    old = await lib.old_episode(number=1)
    _, attempt = await lib.single("[A] Show - 01", files=CUTS, salt="two-cuts")
    await lib.tidy_attempt(attempt)
    url = f"/api/v1/ledger/episodes/{old.slot_id}"
    audit = await api.post(f"{url}/legacy-audit")
    assert audit.json()["code"] == "candidate"
    shown = await lib.view(old.slot_id)
    refused = await fill(api, old, fill_body(shown, cut(shown, "tv")["member_id"]))
    assert (refused.status_code, refused.json()["code"]) == (422, "not_audited")
    assert (await api.post(f"{url}/legacy-bind", json=confirmation(shown, old.file_id))).status_code == 200
    bound = await lib.view(old.slot_id)
    again = await fill(api, old, fill_body(shown, cut(shown, "tv")["member_id"]))
    assert (again.status_code, again.json()["code"]) == (422, "not_legacy")
    replaced = await api.post(f"{url}/replace", json={"member_id": cut(bound, "uncensored")["member_id"],
                                                      "shown_slot_version": bound["slot_version"]})
    assert (replaced.status_code, replaced.json()["result"]) == (200, "done")
    final = await lib.view(old.slot_id)
    assert final["active"]["edition_kind"] == "uncensored"
    assert lib.drive.path_of(old.file_id).startswith(f"{SEASON}/.versions/")
    assert {m["edition_kind"] for m in final["shelf"]} >= {"tv"}


# Item 20 review: the Season scope a fill approved holds for every write it
# sends, a retry and a run after a restart included; known conflicts read
# fresh stop it; a subtitle of the official name already there blocks it.

FILL_LEFT_SEASON = "fill_season_changed"


def refuse_the_season_move(lib) -> list[str]:
    """The drive refuses the first move into the Season folder, once."""
    season = lib.folder(SEASON)
    refused: list[str] = []

    def refuse(name: str, args: tuple) -> None:
        if name == "move" and args[1] == season and not refused:
            refused.append(args[0])
            lib.drive.fail_next_write("refuse")

    lib.drive.on_call = refuse
    return refused


async def refused_once(lib, api, picked: str = "tv"):
    """A fill whose move into the Season folder the drive refused: the video
    waits in the op's ``prepared/``, the op for the owner."""
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    chosen, sibling = cut(shown, picked), cut(shown, "uncensored" if picked == "tv" else "tv")
    refused = refuse_the_season_move(lib)
    reply = await fill(api, old, fill_body(shown, chosen["member_id"]))
    lib.drive.on_call = None
    body = reply.json()
    assert refused == [chosen["file"]["file_id"]]
    assert (reply.status_code, body["result"], body["code"]) == (202, "needs_owner", "write_refused")
    assert "/ops/" in lib.drive.path_of(chosen["file"]["file_id"])
    lib.drive.write_calls.clear()
    return old, shown, chosen, sibling, body["op_id"]


def files_in(lib, path: str) -> list[str]:
    folder = lib.folder(path)
    return sorted(n.name for n in lib.drive.nodes.values()
                  if n.parent_id == folder and not n.is_folder and not n.gone and not n.trashed)


async def retry(api, op_id: int):
    return await api.post(f"/api/v1/ledger/ops/{op_id}/retry")


async def held(lib, old, shown: dict, chosen: dict, sibling: dict, code: str) -> None:
    """Nothing new was written, the op waits for the owner with ``code``,
    and the old version, its audit and the other cut are as they were."""
    assert lib.drive.write_calls == []
    (op,) = await lib.ops()
    assert (op.state.value, op.error_code) == ("needs_owner", code), (op.state, op.error_code, op.error_detail)
    assert "/ops/" in lib.drive.path_of(chosen["file"]["file_id"])
    assert (await lib.slot("E01")).active_member_id == old.member_id
    kept = (await lib.rows(SlotMember, SlotMember.id == old.member_id))[0]
    assert kept.file_ref is None and kept.disposition is not MemberDisposition.REJECTED
    assert await lib.rows(LegacyBindCandidate, LegacyBindCandidate.slot_member_id == old.member_id)
    assert lib.drive.path_of(sibling["file"]["file_id"]).startswith(f"{INBOX}/a/")
    after = await lib.view(old.slot_id)
    assert sibling["member_id"] in {m["member_id"] for m in after["awaiting"]}


def renamed(lib) -> None:
    """The owner renames the Season folder; another folder takes its old path."""
    season = lib.folder(SEASON)
    lib.drive.nodes[season].name = "Season 2"
    lib.make(SEASON)


def moved_whole(lib) -> None:
    season = lib.folder(SEASON)
    lib.drive.nodes[season].parent_id = lib.make(f"{LIBRARY}/Archived Show")
    lib.make(SEASON)


async def rule_moved(lib) -> None:
    await lib.session.execute(
        update(Bangumi).where(Bangumi.series_id == lib._series).values(path_override=f"{LIBRARY}/Show/Season 2"))
    await lib.session.commit()


@pytest.mark.parametrize("change", ["renamed", "moved_whole", "rule_moved"])
async def test_a_retry_after_the_season_scope_changed_writes_nothing(lib, api, change):
    old, shown, chosen, sibling, op_id = await refused_once(lib, api)
    season = lib.folder(SEASON)
    if change == "rule_moved":
        await rule_moved(lib)
    else:
        {"renamed": renamed, "moved_whole": moved_whole}[change](lib)

    reply = await retry(api, op_id)

    body = reply.json()
    assert (reply.status_code, body["result"], body["code"]) == (202, "needs_owner", FILL_LEFT_SEASON)
    await held(lib, old, shown, chosen, sibling, FILL_LEFT_SEASON)
    assert lib.drive.names_in(season) in ([], [".versions"])
    assert files_in(lib, SEASON) == []


async def test_a_retry_in_the_same_season_completes(lib, api):
    old, shown, chosen, sibling, op_id = await refused_once(lib, api)

    reply = await retry(api, op_id)

    assert (reply.status_code, reply.json()["result"]) == (200, "done")
    assert lib.drive.path_of(chosen["file"]["file_id"]) == f"{SEASON}/Show S01E01.mkv"
    assert moved(lib) == {chosen["file"]["file_id"]}
    assert (await lib.slot("E01")).active_member_id == chosen["member_id"]
    assert lib.drive.path_of(sibling["file"]["file_id"]).startswith(f"{INBOX}/a/")
    kept = (await lib.rows(SlotMember, SlotMember.id == old.member_id))[0]
    assert kept.file_ref is None
    assert await lib.rows(LegacyBindCandidate, LegacyBindCandidate.slot_member_id == old.member_id)


async def test_a_retry_while_the_season_folder_cannot_be_traced_waits_then_completes(lib, api):
    old, shown, chosen, sibling, op_id = await refused_once(lib, api)
    lib.drive.blind(lib.folder(SEASON), times=1)

    reply = await retry(api, op_id)

    assert (reply.status_code, reply.json()["result"]) == (202, "waiting")
    assert lib.drive.write_calls == []
    (op,) = await lib.ops()
    assert op.state.value == "running"
    await lib.settle()
    (op,) = await lib.ops()
    assert op.state.value == "committed"
    assert lib.drive.path_of(chosen["file"]["file_id"]) == f"{SEASON}/Show S01E01.mkv"
    assert moved(lib) == {chosen["file"]["file_id"]}


@pytest.mark.parametrize("name,mime,code", [
    ("Show S01E01.mp4", "video/mp4", "name_taken"),
    ("Show S01E01", None, "name_taken"),
    ("Show S01E01 [TV].mkv", MKV, "other_video_of_episode"),
    ("Show S01E01.eng.srt", "application/x-subrip", "old_subtitle_present"),
])
async def test_a_retry_stops_on_a_conflict_already_visible(lib, api, name, mime, code):
    old, shown, chosen, sibling, op_id = await refused_once(lib, api)
    there = lib.drive.put_file(lib.folder(SEASON), name, mime_type=mime)

    reply = await retry(api, op_id)

    assert (reply.status_code, reply.json()["code"]) == (202, code)
    await held(lib, old, shown, chosen, sibling, code)
    assert lib.drive.path_of(there) == f"{SEASON}/{name}"
    assert files_in(lib, SEASON) == [name]


async def test_an_old_subtitle_of_the_official_name_blocks_the_fill_and_stays(lib, api):
    old = await emptied(lib)
    subtitle = lib.drive.put_file(lib.folder(SEASON), "Show S01E01.eng.srt", size=40,
                                  mime_type="application/x-subrip")
    shown = await audited(lib, api, old)
    assert [(r["name"], r["why"]) for r in shown["legacy_binding"]["audit"]["related"]] == [
        ("Show S01E01.eng.srt", "subtitle")]

    reply = await fill(api, old, fill_body(shown, cut(shown, "uncensored")["member_id"]))

    body = reply.json()
    assert (reply.status_code, body["result"], body["code"]) == (422, "refused", "old_subtitle_present")
    assert "Show S01E01.eng.srt" in body["detail"]
    await nothing_moved(lib, old, shown)
    assert lib.drive.path_of(subtitle) == f"{SEASON}/Show S01E01.eng.srt"
    assert not await lib.rows(CloudFile, CloudFile.file_id == subtitle)


async def test_a_subtitle_dropped_after_the_read_stops_the_op_before_the_season_move(lib, api):
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    chosen = cut(shown, "tv")
    season = lib.folder(SEASON)
    dropped: list[str] = []

    def owner_drops(name: str, args: tuple) -> None:
        if name in ("move", "rename") and not dropped:
            dropped.append(lib.drive.put_file(season, "Show S01E01.srt", mime_type="application/x-subrip"))

    lib.drive.on_call = owner_drops
    reply = await fill(api, old, fill_body(shown, chosen["member_id"]))
    lib.drive.on_call = None

    assert (reply.status_code, reply.json()["code"]) == (202, "old_subtitle_present")
    assert lib.drive.path_of(dropped[0]) == f"{SEASON}/Show S01E01.srt"
    assert "Show S01E01.mkv" not in lib.names(SEASON)
    assert all(args[1] != season for name, args in lib.drive.write_calls if name == "move")
    assert (await lib.slot("E01")).active_member_id == old.member_id


async def test_the_op_keeps_the_scope_the_fill_approved(lib, api):
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    assert (await fill(api, old, fill_body(shown, cut(shown, "tv")["member_id"]))).status_code == 200
    op, shelved = await lib.ops()
    assert shelved.season_scope is None
    assert json.loads(op.season_scope) == {
        "account_key": lib.drive.account_key, "season_path": SEASON, "season_folder_id": lib.folder(SEASON),
        "slot_id": old.slot_id, "official_name": "Show S01E01.mkv"}


async def test_a_video_dropped_after_the_last_check_is_neither_overwritten_nor_deleted(lib, api):
    """The known limit: a file that appears between the last read and the
    move is not seen. Nothing overwrites or deletes it, but a video of the
    same stem under another extension stays beside the new one. Not fixed:
    closing it needs an atomic move PikPak does not offer."""
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    chosen = cut(shown, "tv")
    season = lib.folder(SEASON)
    dropped: list[str] = []

    def owner_drops(name: str, args: tuple) -> None:
        if name == "move" and args[1] == season and not dropped:
            dropped.append(lib.drive.put_file(season, "Show S01E01.mp4", mime_type="video/mp4"))

    lib.drive.on_call = owner_drops
    reply = await fill(api, old, fill_body(shown, chosen["member_id"]))
    lib.drive.on_call = None

    assert reply.status_code == 200
    assert lib.drive.path_of(dropped[0]) == f"{SEASON}/Show S01E01.mp4"
    assert lib.drive.path_of(chosen["file"]["file_id"]) == f"{SEASON}/Show S01E01.mkv"
    assert files_in(lib, SEASON) == ["Show S01E01.mkv", "Show S01E01.mp4"]
    assert not any(name == "trash" for name, _ in lib.drive.write_calls)


FILL_SCOPE_MISSING = "fill_scope_missing"


async def planned(lib, api, picked: str = "tv"):
    """A fill whose op opened but whose first folder the drive refused to
    make: the op stays ``planned`` with no ``prepared/`` and the video in
    the inbox."""
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    chosen, sibling = cut(shown, picked), cut(shown, "uncensored" if picked == "tv" else "tv")
    refused: list[tuple] = []

    def refuse_folder(name: str, args: tuple) -> None:
        if name == "ensure_folder" and not refused:
            refused.append(args)
            lib.drive.fail_next_write("refuse")

    lib.drive.on_call = refuse_folder
    with pytest.raises(DriveError, match="ensure_folder refused"):
        await fill(api, old, fill_body(shown, chosen["member_id"]))
    lib.drive.on_call = None
    await lib.session.rollback()
    (op,) = await lib.ops()
    assert refused and (op.state.value, op.prepared_folder_id) == ("planned", None)
    assert op.season_scope is not None
    assert lib.drive.path_of(chosen["file"]["file_id"]).startswith(f"{INBOX}/a/")
    lib.drive.write_calls.clear()
    lib.drive.calls.clear()
    return old, shown, chosen, sibling, op.id


async def recover(lib) -> None:
    await lib.run(lib.executor, "recover_running_ops")


def no_op_folder(lib, op_id: int) -> None:
    assert lib.folder(f"{INBOX}/ops/{op_id}") is None
    assert not any(name == "ensure_folder" for name, _ in lib.drive.calls)


def subtitle_dropped(lib) -> str:
    return lib.drive.put_file(lib.folder(SEASON), "Show S01E01.eng.srt", mime_type="application/x-subrip")


@pytest.mark.parametrize("change,code", [
    ("renamed", FILL_LEFT_SEASON), ("moved_whole", FILL_LEFT_SEASON), ("rule_moved", FILL_LEFT_SEASON),
    ("subtitle", "old_subtitle_present"), ("twin", "name_taken"),
])
async def test_a_planned_fill_reads_its_season_before_it_makes_any_folder(lib, api, change, code):
    old, shown, chosen, sibling, op_id = await planned(lib, api)
    if change == "rule_moved":
        await rule_moved(lib)
    elif change == "subtitle":
        subtitle_dropped(lib)
    elif change == "twin":
        lib.drive.put_file(lib.folder(SEASON), "Show S01E01.mp4", mime_type="video/mp4")
    else:
        {"renamed": renamed, "moved_whole": moved_whole}[change](lib)

    await recover(lib)

    assert lib.drive.write_calls == []
    no_op_folder(lib, op_id)
    (op,) = await lib.ops()
    assert (op.state.value, op.error_code, op.prepared_folder_id) == ("needs_owner", code, None)
    assert lib.drive.path_of(chosen["file"]["file_id"]).startswith(f"{INBOX}/a/")
    assert (await lib.slot("E01")).active_member_id == old.member_id
    assert lib.drive.path_of(sibling["file"]["file_id"]).startswith(f"{INBOX}/a/")


async def test_a_planned_fill_stopped_before_its_folder_completes_once_the_owner_fixed_it(lib, api):
    old, shown, chosen, sibling, op_id = await planned(lib, api)
    subtitle = subtitle_dropped(lib)
    await recover(lib)
    assert lib.drive.write_calls == []
    lib.drive.vanish(subtitle)

    reply = await retry(api, op_id)

    assert (reply.status_code, reply.json()["result"]) == (200, "done")
    assert [args for name, args in lib.drive.write_calls if name == "ensure_folder"] == [
        (f"{INBOX}/ops/{op_id}/prepared",)]
    assert lib.drive.path_of(chosen["file"]["file_id"]) == f"{SEASON}/Show S01E01.mkv"
    assert moved(lib) == {chosen["file"]["file_id"]}
    assert (await lib.slot("E01")).active_member_id == chosen["member_id"]
    assert lib.drive.path_of(sibling["file"]["file_id"]).startswith(f"{INBOX}/a/")


async def test_a_planned_fill_that_cannot_read_its_season_waits_without_a_folder(lib, api):
    old, shown, chosen, sibling, op_id = await planned(lib, api)
    lib.drive.break_listing(lib.folder(SEASON))

    await recover(lib)

    assert lib.drive.write_calls == []
    no_op_folder(lib, op_id)
    (op,) = await lib.ops()
    assert (op.state.value, op.error_code) == ("planned", None)
    lib.drive.mend_listing(lib.folder(SEASON))
    await recover(lib)
    (op,) = await lib.ops()
    assert op.state.value == "committed"
    assert lib.drive.path_of(chosen["file"]["file_id"]) == f"{SEASON}/Show S01E01.mkv"


async def unscoped(lib, op_id: int, scope) -> None:
    """The op as 9c184671 left it (no ``season_scope``), or a scope that
    cannot be read."""
    await lib.session.execute(update(LedgerOp).where(LedgerOp.id == op_id).values(season_scope=scope))
    await lib.session.commit()


@pytest.mark.parametrize("scope", [None, "{}", "not json"])
async def test_a_fill_without_a_reliable_scope_stops_before_a_retry_writes(lib, api, scope):
    """Item 20 independent review: a fill opened by 9c184671 kept no scope,
    and a retry after the Season folder was renamed put the video into it."""
    old, shown, chosen, sibling, op_id = await refused_once(lib, api)
    await unscoped(lib, op_id, scope)
    renamed(lib)

    reply = await retry(api, op_id)

    body = reply.json()
    assert (reply.status_code, body["result"], body["code"]) == (202, "needs_owner", FILL_SCOPE_MISSING)
    await held(lib, old, shown, chosen, sibling, FILL_SCOPE_MISSING)
    assert files_in(lib, f"{LIBRARY}/Show/Season 2") == []
    reply = await retry(api, op_id)
    assert (reply.status_code, reply.json()["code"]) == (202, FILL_SCOPE_MISSING)
    assert lib.drive.write_calls == []


async def test_a_planned_fill_without_a_reliable_scope_makes_no_folder(lib, api):
    old, shown, chosen, sibling, op_id = await planned(lib, api)
    await unscoped(lib, op_id, None)

    await recover(lib)

    assert lib.drive.write_calls == []
    no_op_folder(lib, op_id)
    (op,) = await lib.ops()
    assert (op.state.value, op.error_code) == ("needs_owner", FILL_SCOPE_MISSING)
    assert lib.drive.path_of(chosen["file"]["file_id"]).startswith(f"{INBOX}/a/")


async def test_a_sent_move_of_an_unscoped_fill_is_only_read_back(lib, api):
    """A write already in flight is read back, never checked or sent again:
    a fill whose last move landed commits even without its scope."""
    old = await emptied(lib)
    shown = await audited(lib, api, old)
    chosen = cut(shown, "tv")
    season = lib.folder(SEASON)

    def crash_on_the_season_move(name: str, args: tuple) -> None:
        if name == "move" and args[1] == season:
            lib.drive.crash_after(1)

    lib.drive.on_call = crash_on_the_season_move
    with pytest.raises(Crash):
        await fill(api, old, fill_body(shown, chosen["member_id"]))
    lib.drive.on_call = None
    await lib.session.rollback()
    (op,) = await lib.ops()
    await unscoped(lib, op.id, None)
    lib.drive.write_calls.clear()

    await recover(lib)

    (op,) = await lib.ops()
    assert op.state.value == "committed"
    assert lib.drive.write_calls == []
    assert lib.drive.path_of(chosen["file"]["file_id"]) == f"{SEASON}/Show S01E01.mkv"
