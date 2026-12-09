"""Item 27: no version-center dead end, and one batch for every answer.

* A deleted torrent deletes its slot members (``ON DELETE CASCADE``). The
  member's official video stayed ``official`` in the slot with no active
  member (prod slot 923, ``cloud_file`` 31): the tidy took the episode for
  taken, so a new release waited, while the version center had no official
  video to replace. ``ledger_member_release`` lets go of such a video, and
  migration 0023 of every one already stranded.
* A release waiting for an episode with no official video is placed by the
  tidy again (``place``): a file that holds the official name stops it
  ``name_taken``, overwritten never.
* A tidy's PLACE stopped ``name_taken`` (prod ops 24-31) offered only a
  retry that stopped the same way. ``discard`` keeps the file that holds the
  name and trashes the download: its op rolls back, then one REJECT.
* ``fill`` goes through ``POST /ledger/decisions`` like every other pick,
  and ``POST /ledger/answers`` answers what waits under Needs you in one
  request."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import delete, text, update

from module.concurrency.mutation import serialized
from module.domain.ledger_states import (
    FileKind,
    MemberDisposition,
    OpState,
    Placement,
    TargetState,
)
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import CloudFile, LedgerOp
from module.domain.models.torrent import Torrent
from tests.ledger_ops_helpers import MKV
from tests.test_ledger import test_item25_needs_you as item25
from tests.test_ledger import test_legacy_fill as fills
from tests.test_ledger import test_u6_legacy_binding_api as binding_api
from tests.tidy_helpers import SEASON

lib = binding_api.lib
api = binding_api.api

SRT = "application/x-subrip"
EP3 = "[A] Show - 03 [1080p].mkv"
LATER = "[B] Show - 03 [1080p].mkv"
OFFICIAL = "Show S01E03.mkv"


def _migration():
    path = Path(__file__).parents[3] / "alembic" / "versions" / "0023_member_release.py"
    spec = importlib.util.spec_from_file_location("migration_0023", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pick(slot: EpisodeSlot, member: SlotMember, action: str, shown: dict) -> dict:
    return {"slot_id": slot.id, "member_id": member.id, "action": action,
            "shown_slot_version": shown["slot_version"]}


async def write(lib, statement) -> None:
    async with serialized(lib.session):
        await lib.session.execute(statement)
        await lib.session.commit()


async def attention(api) -> dict:
    reply = await api.get("/api/v1/ledger/attention")
    assert reply.status_code == 200
    return reply.json()


async def answers(api, items: list[dict]) -> list[dict]:
    reply = await api.post("/api/v1/ledger/answers", json={"items": items})
    assert reply.status_code == 200, reply.text
    return reply.json()["results"]


async def official_videos(lib, slot_id: int) -> list[CloudFile]:
    return await lib.rows(CloudFile, CloudFile.slot_id == slot_id, CloudFile.placement == Placement.OFFICIAL,
                          CloudFile.kind == FileKind.VIDEO)


async def placed_then_waiting(lib):
    """E03 plays from a ledger file; a later release of it waits."""
    first, _ = await lib.placed(EP3)
    slot = await lib.slot()
    assert slot.active_member_id is not None
    _, attempt = await lib.single(LATER, group="B", salt="other-group")
    await lib.tidy_attempt(attempt)
    (waiting,) = await lib.awaiting(slot.id)
    return first, slot, waiting


async def name_taken(lib):
    """E03's official name is held by a file the ledger does not know; the
    tidy's PLACE of a new download stops ``name_taken``."""
    folder = await lib.drive.ensure_folder(SEASON)
    theirs = lib.drive.put_file(folder, OFFICIAL, size=1)
    _, attempt = await lib.single(EP3)
    await lib.tidy_attempt(attempt)
    (op,) = await lib.ops()
    assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, "name_taken")
    lib.drive.write_calls.clear()
    return op, theirs, attempt


class TestNoOrphanOfficialVideo:
    async def test_deleting_the_official_torrent_lets_go_of_its_video(self, lib):
        first, slot, waiting = await placed_then_waiting(lib)
        (video,) = await official_videos(lib, slot.id)

        await write(lib, delete(Torrent).where(Torrent.id == first.id))

        assert (await lib.slot()).active_member_id is None
        assert await official_videos(lib, slot.id) == []
        (gone,) = await lib.rows(CloudFile, CloudFile.id == video.id)
        assert (gone.placement, gone.slot_id) == (Placement.GONE, None)
        assert lib.drive.live(gone.file_id) is not None

    async def test_the_episode_then_offers_place_not_a_disabled_replace(self, lib, api):
        first, slot, waiting = await placed_then_waiting(lib)
        await write(lib, delete(Torrent).where(Torrent.id == first.id))

        shown = await lib.view(slot.id)

        assert shown["active"] is None and [m["member_id"] for m in shown["awaiting"]] == [waiting.id]
        reply = await api.post("/api/v1/ledger/decisions", json={"items": [pick(slot, waiting, "replace", shown)]})
        assert reply.json()["results"][0]["code"] == "no_official_video"

    async def test_migration_0023_lets_go_of_a_video_already_stranded(self, lib):
        first, slot, waiting = await placed_then_waiting(lib)
        (video,) = await official_videos(lib, slot.id)
        await write(lib, update(EpisodeSlot).where(EpisodeSlot.id == slot.id).values(active_member_id=None))
        assert [v.id for v in await official_videos(lib, slot.id)] == [video.id]

        await write(lib, text(_migration().STRANDED))

        assert await official_videos(lib, slot.id) == []
        (gone,) = await lib.rows(CloudFile, CloudFile.id == video.id)
        assert gone.placement is Placement.GONE

    async def test_a_video_an_op_holds_is_left_to_the_op(self, lib):
        first, slot, _ = await placed_then_waiting(lib)
        (video,) = await official_videos(lib, slot.id)
        (op,) = [o for o in await lib.ops()]
        await write(lib, update(CloudFile).where(CloudFile.id == video.id).values(op_id=op.id))

        await write(lib, delete(Torrent).where(Torrent.id == first.id))

        (kept,) = await lib.rows(CloudFile, CloudFile.id == video.id)
        assert (kept.placement, kept.slot_id) == (Placement.OFFICIAL, slot.id)


class TestPlaceAnEpisodeWithNoOfficialVideo:
    async def test_place_puts_the_release_under_the_official_name(self, lib, api):
        first, slot, waiting = await placed_then_waiting(lib)
        (video,) = await official_videos(lib, slot.id)
        await write(lib, delete(Torrent).where(Torrent.id == first.id))
        await lib.drive.trash(video.file_id)
        shown = await lib.view(slot.id)

        results = await item25.decide(api, [pick(slot, waiting, "place", shown)])

        assert [(r["action"], r["result"]) for r in results] == [("place", "done")]
        after = await lib.view(slot.id)
        assert after["active"] is not None and after["awaiting"] == []
        assert lib.drive.path_of(after["active"]["file"]["file_id"]) == f"{SEASON}/{OFFICIAL}"

    async def test_place_over_a_file_that_holds_the_name_stops_and_overwrites_nothing(self, lib, api):
        first, slot, waiting = await placed_then_waiting(lib)
        (video,) = await official_videos(lib, slot.id)
        await write(lib, delete(Torrent).where(Torrent.id == first.id))
        shown = await lib.view(slot.id)

        results = await item25.decide(api, [pick(slot, waiting, "place", shown)])

        assert [(r["result"], r["code"]) for r in results] == [("needs_owner", "name_taken")]
        assert lib.drive.path_of(video.file_id) == f"{SEASON}/{OFFICIAL}"
        (op,) = (await attention(api))["ops"]
        assert "discard" in op["actions"] and op["name_taken"] == OFFICIAL

    async def test_place_is_refused_while_the_episode_has_an_official_video(self, lib, api):
        _, slot, waiting = await placed_then_waiting(lib)
        shown = await lib.view(slot.id)
        lib.drive.write_calls.clear()

        results = await item25.decide(api, [pick(slot, waiting, "place", shown)])

        assert [(r["result"], r["code"]) for r in results] == [("refused", "episode_has_official")]
        assert lib.drive.write_calls == []


async def two_cuts_orphaned(lib):
    """E03 played a ledger video whose torrent was then deleted and its file
    removed in PikPak; one later download of group B brings a TV and an
    uncensored cut, each with its own subtitle, both waiting."""
    first, _ = await lib.placed(EP3)
    slot = await lib.slot()
    (old,) = await official_videos(lib, slot.id)
    files = {"[B] Show - 03 [TV].mkv": (900, MKV), "[B] Show - 03 [Uncensored].mkv": (1000, MKV),
             "[B] Show - 03 [TV].eng.srt": (31, SRT), "[B] Show - 03 [Uncensored].eng.srt": (42, SRT)}
    _, attempt = await lib.single("[B] Show - 03", files=files, group="B", salt="orphan-two-cuts")
    assert (await lib.tidy_attempt(attempt)).waiting_slots == [slot.id]
    await write(lib, delete(Torrent).where(Torrent.id == first.id))
    await lib.drive.trash(old.file_id)
    return slot


class TestPlaceTheCutTheOwnerPicked:
    """Place this puts the very video the owner picked under the official
    name, never the tidy's uncensored-first pick of the same download; the
    other cut goes to .versions/ and only the picked cut's subtitle takes
    the official name (Item 27 fix 1, the independent verify)."""

    @pytest.mark.parametrize(("picked", "other"), [("tv", "uncensored"), ("uncensored", "tv")])
    async def test_place_this_places_the_selected_cut_of_one_download(self, lib, api, picked, other):
        slot = await two_cuts_orphaned(lib)
        shown = await lib.view(slot.id)
        assert shown["active"] is None
        chosen, sibling = fills.cut(shown, picked), fills.cut(shown, other)

        results = await item25.decide(api, [{"slot_id": slot.id, "member_id": chosen["member_id"],
                                             "action": "place", "shown_slot_version": shown["slot_version"]}])

        assert [(r["action"], r["result"]) for r in results] == [("place", "done")]
        after = await lib.view(slot.id)
        assert after["active"]["file"]["file_id"] == chosen["file"]["file_id"]
        assert lib.drive.path_of(chosen["file"]["file_id"]) == f"{SEASON}/{OFFICIAL}"
        assert [m["file"]["file_id"] for m in after["shelf"]] == [sibling["file"]["file_id"]]
        assert lib.drive.path_of(sibling["file"]["file_id"]).startswith(f"{SEASON}/.versions/")
        assert after["awaiting"] == []
        subtitle = {"tv": "[B] Show - 03 [TV].eng.srt", "uncensored": "[B] Show - 03 [Uncensored].eng.srt"}
        official_subtitles = await lib.rows(CloudFile, CloudFile.slot_id == slot.id,
                                            CloudFile.placement == Placement.OFFICIAL,
                                            CloudFile.kind == FileKind.SUBTITLE)
        assert [f.source_rel_path.rsplit("/", 1)[-1] for f in official_subtitles] == [subtitle[picked]]
        assert lib.names(SEASON).count("Show S01E03.eng.srt") == 1


class TestPlaceSurvivesACloudReadThatCannotTell:
    """A Place this whose tidy cannot read the cloud (a stat not visible, a
    .versions/ listing not in full) opens no op and leaves the release
    waiting in New, bound to its episode: the scheduled tidy never takes it
    with its own uncensored-first pick, and the owner's Place this works once
    the cloud answers (Item 27 fix 2, the second independent verify)."""

    @pytest.mark.parametrize("interruption", ["stat_not_visible", "versions_listing_incomplete"])
    async def test_the_release_keeps_waiting_and_the_pick_still_works(self, lib, api, interruption):
        slot = await two_cuts_orphaned(lib)
        shown = await lib.view(slot.id)
        tv, uncensored = fills.cut(shown, "tv"), fills.cut(shown, "uncensored")
        versions = lib.make(f"{SEASON}/.versions")
        if interruption == "stat_not_visible":
            lib.drive.blind(tv["file"]["file_id"], times=1)
        else:
            lib.drive.break_listing(versions)
        lib.drive.write_calls.clear()
        ops = len(await lib.ops())
        item = {"slot_id": slot.id, "member_id": tv["member_id"], "action": "place",
                "shown_slot_version": shown["slot_version"]}

        (first,) = await item25.decide(api, [item])

        assert first["result"] == "waiting" and first["op_id"] is None, first
        assert len(await lib.ops()) == ops
        kept = await lib.view(slot.id)
        assert kept["active"] is None
        assert sorted(m["member_id"] for m in kept["awaiting"]) == sorted([tv["member_id"], uncensored["member_id"]])
        lib.drive.mend_listing(versions)
        await lib.tidy_pass()
        assert not [name for name, _ in lib.drive.write_calls if name in ("move", "rename", "trash")]
        assert len(await lib.ops()) == ops
        assert (await lib.view(slot.id))["active"] is None

        (again,) = await item25.decide(api, [dict(item, shown_slot_version=kept["slot_version"])])

        assert (again["action"], again["result"]) == ("place", "done"), again
        after = await lib.view(slot.id)
        assert after["active"]["file"]["file_id"] == tv["file"]["file_id"]
        assert lib.drive.path_of(tv["file"]["file_id"]) == f"{SEASON}/{OFFICIAL}"
        assert lib.drive.path_of(uncensored["file"]["file_id"]).startswith(f"{SEASON}/.versions/")


class TestDiscardAStoppedPlace:
    async def test_attention_names_the_file_and_offers_discard(self, lib, api):
        op, _, _ = await name_taken(lib)

        (item,) = (await attention(api))["ops"]

        assert item["op_id"] == op.id and item["actions"] == ["retry", "discard"]
        assert item["name_taken"] == OFFICIAL

    async def test_discard_keeps_their_file_and_trashes_the_download(self, lib, api):
        op, theirs, attempt = await name_taken(lib)
        (video,) = await lib.ledger(attempt)
        slot = await lib.slot()

        results = await answers(api, [{"kind": "op", "id": op.id, "action": "discard"}])

        assert [(r["action"], r["result"]) for r in results] == [("discard", "done")]
        stopped, reject = await lib.ops()
        assert stopped.state is OpState.ROLLED_BACK and reject.state is OpState.COMMITTED
        assert (await lib.slot()).op_id is None
        assert not [t for t in await lib.targets() if t.slot_id == slot.id and t.state is TargetState.RESERVED]
        assert lib.drive.live(theirs).size == 1 and lib.names(SEASON) == [OFFICIAL]
        assert lib.drive.nodes[video.file_id].trashed
        member, kept = await lib.members(SlotMember.slot_id == slot.id)
        assert member.disposition is MemberDisposition.REJECTED
        assert (await lib.slot()).active_member_id == kept.id
        assert (kept.torrent_id, kept.cloud_file_id, kept.disposition) == (None, theirs, MemberDisposition.KEPT)
        assert all(name not in {"move", "rename", "trash"} or args[0] != theirs
                   for name, args in lib.drive.write_calls)
        assert (await attention(api))["count"] == 0
        writes = len(lib.drive.write_calls)
        await lib.tidy_pass()
        assert len(lib.drive.write_calls) == writes

    async def test_the_discarded_release_can_be_taken_back(self, lib, api):
        op, _, _ = await name_taken(lib)
        await answers(api, [{"kind": "op", "id": op.id, "action": "discard"}])
        shown = await lib.view((await lib.slot()).id)

        (rejected,) = shown["rejected"]

        assert rejected["can_take_back"] is True

    async def test_a_rollback_that_stops_leaves_the_release_waiting_never_placed_again(self, lib, api):
        op, _, attempt = await name_taken(lib)
        (video,) = await lib.ledger(attempt)
        lib.drive.fail_next_write("refuse")

        results = await answers(api, [{"kind": "op", "id": op.id, "action": "discard"}])

        assert results[0]["result"] == "needs_owner"
        await answers(api, [{"kind": "op", "id": op.id, "action": "retry"}])
        (row,) = await lib.ledger(attempt)
        assert (row.placement, row.slot_id, row.op_id) == (Placement.INBOX, (await lib.slot()).id, None)
        (member,) = await lib.awaiting((await lib.slot()).id)
        assert member.file_ref == video.id
        writes = len(lib.drive.write_calls)
        await lib.tidy_pass()
        assert len(lib.drive.write_calls) == writes

    async def test_a_replace_is_never_discarded(self, lib, api):
        _, slot, waiting = await placed_then_waiting(lib)
        await write(lib, update(LedgerOp).values(state=OpState.RUNNING))
        await write(lib, update(LedgerOp).values(state=OpState.NEEDS_OWNER))
        (op, *_) = await lib.ops()

        results = await answers(api, [{"kind": "op", "id": op.id, "action": "discard"}])

        assert (results[0]["result"], results[0]["code"]) in {("refused", "cannot_discard"),
                                                               ("refused", "op_not_waiting")}

    async def test_the_single_route_discards_too(self, lib, api):
        op, _, _ = await name_taken(lib)

        reply = await api.post(f"/api/v1/ledger/ops/{op.id}/discard")

        assert (reply.status_code, reply.json()["result"]) == (200, "done")


class TestEveryStoppedOpHasAWayOut:
    async def test_a_needs_owner_op_offers_more_than_a_retry_that_stops_again(self, lib, api):
        await name_taken(lib)

        for item in (await attention(api))["ops"]:
            assert set(item["actions"]) - {"retry"}, item


class TestFillInTheBatch:
    async def test_fill_goes_through_decisions_and_shelves_the_other_cut(self, lib, api):
        old = await fills.emptied(lib)
        shown = await fills.audited(lib, api, old)
        chosen, sibling = fills.cut(shown, "tv"), fills.cut(shown, "uncensored")
        item = dict(item25.decision(old, chosen, "fill", shown["slot_version"]),
                    shown_active_member_id=shown["legacy_binding"]["member_id"],
                    fingerprint=shown["legacy_binding"]["audit"]["fingerprint"])

        (result,) = await item25.decide(api, [item])

        assert (result["action"], result["result"]) == ("fill", "done")
        assert [f["member_id"] for f in result["followups"]] == [sibling["member_id"]]
        after = await lib.view(old.slot_id)
        assert after["active"]["member_id"] == chosen["member_id"]
        assert [m["member_id"] for m in after["shelf"]] == [sibling["member_id"]]

    async def test_a_fill_without_its_audit_is_refused_by_the_schema(self, lib, api):
        old = await fills.emptied(lib)
        shown = await fills.audited(lib, api, old)

        reply = await api.post("/api/v1/ledger/decisions", json={"items": [
            item25.decision(old, fills.cut(shown, "tv"), "fill", shown["slot_version"])]})

        assert reply.status_code == 422 and lib.drive.write_calls == []


class TestAnswersInOneRequest:
    async def test_answers_run_in_order_and_each_answers_on_its_own(self, lib, api):
        op, _, _ = await name_taken(lib)

        results = await answers(api, [{"kind": "op", "id": op.id, "action": "retry"},
                                      {"kind": "op", "id": op.id, "action": "discard"},
                                      {"kind": "attempt", "id": 999, "action": "abandon"}])

        assert [(r["action"], r["result"]) for r in results] == [
            ("retry", "needs_owner"), ("discard", "done"), ("abandon", "refused")]
        assert results[2]["http_status"] == 404

    async def test_an_action_of_another_kind_is_refused_by_the_schema(self, api):
        reply = await api.post("/api/v1/ledger/answers", json={"items": [
            {"kind": "attempt", "id": 1, "action": "discard"}]})

        assert reply.status_code == 422
