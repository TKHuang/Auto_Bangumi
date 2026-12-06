"""Item 25: nothing under "Needs you" is a dead end (prod ``ab1e9695``).

* A failed swap from before the ledger that a later swap of the same episode
  finished (prod's ``version_swap.id=1``, superseded three minutes later by
  ``id=4`` to the same release) or whose target already plays is settled:
  it leaves ``/ledger/attention`` and stops blocking the episode's binding.
* A leftover that still waits can be dismissed: only its row is noted.
* An old episode whose video went missing (令和 E08) is answered right in
  "Needs you": keep the old record, reject the new release, or fill.
* Every attempt that waits offers a way out (``abandon``).
* One ``POST /ledger/decisions`` shelves every other cut of a filled
  episode: a shelve moves the episode's version, and the batch's later
  decisions on it follow that move, never another's."""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import update

from module.concurrency.mutation import serialized
from module.domain.ledger_states import AttemptProblem, AttemptState
from module.domain.models.episode_version import (
    EpisodeSlot,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.ledger import DownloadAttempt
from module.services.ledger_ops import LedgerOps, Result
from module.services.legacy_swaps import DISMISSED, LegacySwaps
from tests.inbox_helpers import LIBRARY
from tests.test_ledger import test_legacy_fill as fills
from tests.test_ledger import test_u5a_attention as u5a_attention
from tests.test_ledger import test_u5a_legacy_swaps as u5a_swaps
from tests.test_ledger import test_u6_legacy_binding_api as binding_api

lib = binding_api.lib
api = binding_api.api
ow = u5a_swaps.ow


async def later_swap(ow, slot_id: int, from_member: int, to_member: int, step: SwapStep) -> int:
    swap = VersionSwap(slot_id=slot_id, from_member_id=from_member, to_member_id=to_member,
                       trigger=SwapTrigger.CONFLICT_RESOLVE, step=step, created_at=datetime(2026, 12, 1, 1, 46))
    ow.session.add(swap)
    await ow.session.commit()
    return swap.id


async def to_member_of(ow, swap_id: int) -> int:
    return (await ow.rows(VersionSwap, VersionSwap.id == swap_id))[0].to_member_id


@pytest.fixture
def legacy(ow):
    return LegacySwaps(ow.session, ow.drive, library_path=LIBRARY, executor=ow.executor)


class TestASupersededSwapLeavesNeedsYou:
    async def test_a_later_done_swap_of_the_episode_settles_the_failed_one(self, ow, legacy):
        swap_id, slot_id, member_id, _ = await u5a_swaps.leftover_swap(ow)
        assert [s["swap_id"] for s in (await u5a_swaps.attention(ow))["legacy_swaps"]] == [swap_id]
        ow.drive.write_calls.clear()
        done = await later_swap(ow, slot_id, member_id, await to_member_of(ow, swap_id), SwapStep.DONE)

        found = await u5a_swaps.attention(ow)

        assert found["legacy_swaps"] == [] and found["count"] == 0
        listed = {s["swap_id"]: s for s in await ow.run(u5a_swaps, "list_swaps", ow.session)}
        assert listed[swap_id]["leftover"] is False and listed[swap_id]["actions"] == []
        assert listed[swap_id]["superseded_by"] == f"later_swap_done:{done}"
        assert (await ow.run(legacy, "probe", swap_id)).reason == "superseded"
        decision, _ = await ow.run(legacy, "restore", swap_id)
        assert (decision.result, decision.code) == (Result.REFUSED, "superseded")
        assert ow.drive.write_calls == []

    async def test_a_failed_swap_whose_target_already_plays_is_settled(self, ow):
        swap_id, slot_id, _, _ = await u5a_swaps.leftover_swap(ow)
        target = await to_member_of(ow, swap_id)
        await ow.session.execute(update(u5a_swaps.EpisodeSlot).where(u5a_swaps.EpisodeSlot.id == slot_id)
                                 .values(active_member_id=target))
        await ow.session.commit()

        assert (await u5a_swaps.attention(ow))["legacy_swaps"] == []

    async def test_a_later_swap_that_failed_too_settles_nothing(self, ow):
        swap_id, slot_id, member_id, _ = await u5a_swaps.leftover_swap(ow)
        await later_swap(ow, slot_id, member_id, await to_member_of(ow, swap_id), SwapStep.FAILED)

        (item,) = (await u5a_swaps.attention(ow))["legacy_swaps"]

        assert item["swap_id"] == swap_id and item["actions"] == ["probe", "restore", "dismiss"]


class TestTheOwnerDismissesALeftover:
    async def test_dismiss_notes_the_row_and_touches_nothing_in_the_cloud(self, ow, legacy):
        swap_id, _, _, retired = await u5a_swaps.leftover_swap(ow)
        ow.drive.calls.clear()

        decision = await ow.run(legacy, "dismiss", swap_id)

        assert decision.result is Result.DONE
        assert ow.drive.calls == []
        assert ow.drive.nodes[retired].trashed
        (row,) = await ow.rows(VersionSwap, VersionSwap.id == swap_id)
        assert row.error_code == DISMISSED and row.retired_file_id == retired
        assert (await u5a_swaps.attention(ow))["legacy_swaps"] == []
        assert (await ow.run(legacy, "probe", swap_id)).reason == "nothing_to_restore"
        again = await ow.run(legacy, "dismiss", swap_id)
        assert (again.result, again.code) == (Result.REFUSED, "nothing_to_dismiss")

    async def test_dismiss_over_the_api(self, lib, api):
        swap_id, *_ = await u5a_swaps.leftover_swap(lib)
        reply = await api.post(f"/api/v1/ledger/legacy-swaps/{swap_id}/dismiss")
        assert (reply.status_code, reply.json()["result"]) == (200, "done")
        assert (await api.get("/api/v1/ledger/attention")).json()["legacy_swaps"] == []
        missing = await api.post("/api/v1/ledger/legacy-swaps/999/dismiss")
        assert missing.status_code == 404


class TestAMissingOldVideoIsAnsweredInNeedsYou:
    """令和 E08: the old video was deleted from PikPak, so its audit found no
    file; "Look again" only read the same folder again. The answers the
    page now offers right there all leave "Needs you"."""

    async def waiting(self, lib, api):
        old = await fills.emptied(lib)
        shown = await fills.audited(lib, api, old)
        (item,) = (await api.get("/api/v1/ledger/attention")).json()["legacy_bindings"]
        assert item["slot_id"] == old.slot_id
        assert item["episode"]["legacy_binding"]["audit"]["reason"] == "no_file"
        assert len(item["episode"]["awaiting"]) == 2
        return old, shown

    async def test_keep_the_old_record_over_both_cuts(self, lib, api):
        old, shown = await self.waiting(lib, api)
        items = [{"slot_id": old.slot_id, "member_id": m["member_id"], "action": "keep",
                  "shown_slot_version": shown["slot_version"]} for m in shown["awaiting"]]

        reply = await api.post("/api/v1/ledger/decisions", json={"items": items})

        assert [r["result"] for r in reply.json()["results"]] == ["kept", "kept"]
        assert (await api.get("/api/v1/ledger/attention")).json()["legacy_bindings"] == []
        assert lib.drive.write_calls == []

    async def test_reject_both_cuts(self, lib, api):
        old, shown = await self.waiting(lib, api)
        items = [{"slot_id": old.slot_id, "member_id": m["member_id"], "action": "reject",
                  "shown_slot_version": shown["slot_version"]} for m in shown["awaiting"]]

        reply = await api.post("/api/v1/ledger/decisions", json={"items": items})

        assert [r["result"] for r in reply.json()["results"]] == ["done", "done"]
        assert (await api.get("/api/v1/ledger/attention")).json()["legacy_bindings"] == []

    async def test_fill_clears_the_episode_and_its_other_cut(self, lib, api):
        old, shown = await self.waiting(lib, api)
        chosen = fills.cut(shown, "uncensored")

        reply = await fills.fill(api, old, fills.fill_body(shown, chosen["member_id"]))

        assert (reply.status_code, reply.json()["result"]) == (200, "done")
        found = (await api.get("/api/v1/ledger/attention")).json()
        assert found["legacy_bindings"] == [] and found["count"] == 0
        overview = (await api.get("/api/v1/ledger/versions")).json()
        assert overview["waiting_count"] == 0

    async def test_a_superseded_old_swap_no_longer_blocks_the_fill(self, lib, api):
        old = await fills.emptied(lib)
        target = fills.cut(await lib.view(old.slot_id), "uncensored")["member_id"]
        retired = lib.drive.put_file(lib.folder(fills.SEASON), "Show S01E01 old.mkv", size=10, mime_type=fills.MKV)
        lib.drive.nodes[retired].trashed = True
        stale = VersionSwap(slot_id=old.slot_id, from_member_id=old.member_id, to_member_id=target,
                            trigger=SwapTrigger.AUTO_UPGRADE, step=SwapStep.FAILED, error_code="name_taken",
                            retired_file_id=retired, retired_action="trash")
        lib.session.add(stale)
        await lib.session.commit()
        audit = (await api.post(f"/api/v1/ledger/episodes/{old.slot_id}/legacy-audit")).json()
        assert audit["code"] == "no_file"
        shown = await lib.view(old.slot_id)
        blocked = await fills.fill(api, old, fills.fill_body(shown, fills.cut(shown, "tv")["member_id"]))
        assert (blocked.status_code, blocked.json()["code"]) == (422, "old_swap_unfinished")
        await later_swap(lib, old.slot_id, old.member_id, target, SwapStep.DONE)

        reply = await fills.fill(api, old, fills.fill_body(shown, fills.cut(shown, "tv")["member_id"]))

        assert (reply.status_code, reply.json()["result"]) == (200, "done")


class TestEveryWaitingAttemptHasAWayOut:
    @pytest.mark.parametrize("problem", [p for p in AttemptProblem if p is not AttemptProblem.AMBIGUOUS_EPISODE])
    async def test_the_attempt_offers_recheck_and_abandon(self, problem, tmp_path):
        async with u5a_attention.ledger_session(tmp_path / "way-out.db") as session:
            owner = u5a_attention.Owner(session)
            attempt_id = await u5a_attention.no_manifest(owner)
            await session.execute(update(DownloadAttempt).where(DownloadAttempt.id == attempt_id)
                                  .values(problem=problem))
            await session.commit()

            (item,) = (await u5a_attention.attention(owner))["attempts"]

            assert item["problem"] == problem.value
            assert "abandon" in item["actions"] and "recheck" in item["actions"]
            actions = u5a_attention.AttemptActions(owner.session, owner.service, owner.tidy)
            assert (await owner.run(actions, "abandon", attempt_id)).result is Result.DONE
            assert (await u5a_attention.attention(owner))["attempts"] == []
            (row,) = await owner.rows(DownloadAttempt, DownloadAttempt.id == attempt_id)
            assert AttemptState(row.state) is AttemptState.ABANDONED


THREE_CUTS = {**fills.CUTS, "[A] Show - 01 [Director's Cut].mkv": (1100, fills.MKV)}


async def two_cuts_waiting(lib, api):
    """EP01 filled with its uncensored cut through the owner's retry, so
    its two other cuts still wait in the inbox beside it."""
    old = await lib.old_episode(number=1)
    lib.drive.vanish(old.file_id)
    _, attempt = await lib.single("[A] Show - 01", files=THREE_CUTS, salt="three-cuts")
    assert (await lib.tidy_attempt(attempt)).waiting_slots == [old.slot_id]
    shown = await fills.audited(lib, api, old)
    chosen = fills.cut(shown, "uncensored")
    fills.refuse_the_season_move(lib)
    refused = (await fills.fill(api, old, fills.fill_body(shown, chosen["member_id"]))).json()
    lib.drive.on_call = None
    assert (refused["result"], refused["code"]) == ("needs_owner", "write_refused")
    assert (await fills.retry(api, refused["op_id"])).json()["result"] == "done"
    shown = await lib.view(old.slot_id)
    assert shown["active"]["member_id"] == chosen["member_id"]
    assert len(shown["awaiting"]) == 2 and all(m["extra_cut"] for m in shown["awaiting"])
    lib.drive.write_calls.clear()
    return old, shown, chosen


def decision(old, member: dict, action: str, version: int) -> dict:
    return {"slot_id": old.slot_id, "member_id": member["member_id"], "action": action, "shown_slot_version": version}


async def decide(api, items: list[dict]) -> list[dict]:
    reply = await api.post("/api/v1/ledger/decisions", json={"items": items})
    assert reply.status_code == 200
    return reply.json()["results"]


def bump_after_first(lib, monkeypatch) -> None:
    """Another request changes the episode once the batch's first decision
    is answered, before its second."""
    answered = []
    decide_one = LedgerOps.decide

    async def bumped(self, item):
        if answered:
            async with serialized(lib.session):
                await lib.session.execute(update(EpisodeSlot).where(EpisodeSlot.id == item.slot_id)
                                          .values(version=EpisodeSlot.version + 1))
                await lib.session.commit()
        found = await decide_one(self, item)
        answered.append(found)
        return found

    monkeypatch.setattr(LedgerOps, "decide", bumped)


class TestOneBatchShelvesEveryOtherCut:
    async def test_both_cuts_go_to_the_shelf_and_the_official_video_stays(self, lib, api):
        old, shown, chosen = await two_cuts_waiting(lib, api)
        official = lib.drive.path_of(chosen["file"]["file_id"])

        results = await decide(api, [decision(old, m, "shelve", shown["slot_version"]) for m in shown["awaiting"]])

        assert [(r["result"], r["code"]) for r in results] == [("done", None), ("done", None)]
        after = await lib.view(old.slot_id)
        assert after["awaiting"] == [] and not after["has_new_version"]
        assert after["active"]["member_id"] == chosen["member_id"]
        assert lib.drive.path_of(chosen["file"]["file_id"]) == official == f"{fills.SEASON}/Show S01E01.mkv"
        assert {m["member_id"] for m in after["shelf"]} == {m["member_id"] for m in shown["awaiting"]}
        for m in shown["awaiting"]:
            assert lib.drive.path_of(m["file"]["file_id"]).startswith(f"{fills.SEASON}/.versions/Show S01E01 - ")
        assert after["slot_version"] == shown["slot_version"] + 2

    async def test_another_change_between_the_two_still_conflicts(self, lib, api, monkeypatch):
        old, shown, _ = await two_cuts_waiting(lib, api)
        first, second = shown["awaiting"]
        bump_after_first(lib, monkeypatch)

        results = await decide(api, [decision(old, m, "shelve", shown["slot_version"]) for m in (first, second)])

        assert [r["result"] for r in results] == ["done", "conflict"]
        assert results[1]["code"] == "version_conflict"
        assert fills.moved(lib) == {first["file"]["file_id"]}
        assert lib.drive.path_of(second["file"]["file_id"]).startswith(f"{fills.INBOX}/")
        (waiting,) = (await lib.view(old.slot_id))["awaiting"]
        assert waiting["member_id"] == second["member_id"]

    async def test_a_stale_page_moves_nothing(self, lib, api):
        old, shown, _ = await two_cuts_waiting(lib, api)

        results = await decide(api, [decision(old, m, "shelve", shown["slot_version"] - 1)
                                     for m in shown["awaiting"]])

        assert [(r["result"], r["code"]) for r in results] == [("conflict", "version_conflict")] * 2
        assert lib.drive.write_calls == []
        after = await lib.view(old.slot_id)
        assert after["slot_version"] == shown["slot_version"] and len(after["awaiting"]) == 2

    async def test_a_decision_that_showed_another_version_is_not_carried(self, lib, api):
        old, shown, _ = await two_cuts_waiting(lib, api)
        first, second = shown["awaiting"]

        results = await decide(api, [decision(old, first, "shelve", shown["slot_version"]),
                                     decision(old, second, "shelve", shown["slot_version"] - 1)])

        assert [r["result"] for r in results] == ["done", "conflict"]
        assert fills.moved(lib) == {first["file"]["file_id"]}

    async def test_reject_one_cut_and_shelve_the_other(self, lib, api):
        old, shown, chosen = await two_cuts_waiting(lib, api)
        rejected, shelved = shown["awaiting"]

        results = await decide(api, [decision(old, shelved, "shelve", shown["slot_version"]),
                                     decision(old, rejected, "reject", shown["slot_version"])])

        assert [r["result"] for r in results] == ["done", "done"]
        after = await lib.view(old.slot_id)
        assert after["awaiting"] == [] and after["active"]["member_id"] == chosen["member_id"]
        assert [m["member_id"] for m in after["shelf"]] == [shelved["member_id"]]
        assert lib.drive.nodes[rejected["file"]["file_id"]].trashed
        assert lib.drive.path_of(shelved["file"]["file_id"]).startswith(f"{fills.SEASON}/.versions/")

    async def test_shelve_one_cut_and_replace_with_the_other(self, lib, api):
        old, shown, chosen = await two_cuts_waiting(lib, api)
        shelved, picked = shown["awaiting"]

        results = await decide(api, [decision(old, picked, "replace", shown["slot_version"]),
                                     decision(old, shelved, "shelve", shown["slot_version"])])

        assert [r["result"] for r in results] == ["done", "done"]
        after = await lib.view(old.slot_id)
        assert after["active"]["member_id"] == picked["member_id"] and after["awaiting"] == []
        assert {m["member_id"] for m in after["shelf"]} == {shelved["member_id"], chosen["member_id"]}
        assert lib.drive.path_of(picked["file"]["file_id"]) == f"{fills.SEASON}/Show S01E01.mkv"

    async def test_after_a_replace_the_batch_carries_no_version(self, lib, api):
        old, shown, _ = await two_cuts_waiting(lib, api)
        first, second = shown["awaiting"]

        results = await decide(api, [decision(old, m, "replace", shown["slot_version"]) for m in (first, second)])

        assert [r["result"] for r in results] == ["done", "conflict"]
        assert results[1]["code"] == "version_conflict"
        assert (await lib.view(old.slot_id))["active"]["member_id"] == first["member_id"]


def stop_the_first_shelve(lib, mode: str) -> None:
    """The drive fails the batch's first rename once: the shelve opened its
    op and moved its release to ``prepared/``, then stops unfinished."""
    stopped: list[tuple] = []

    def stop(name: str, args: tuple) -> None:
        if name == "rename" and not stopped:
            stopped.append(args)
            lib.drive.fail_next_write(mode)

    lib.drive.on_call = stop


def writes_after_first(lib, monkeypatch) -> list[int]:
    """How many drive writes there were once the batch's first decision was answered."""
    counted: list[int] = []
    decide_one = LedgerOps.decide

    async def counting(self, item):
        found = await decide_one(self, item)
        if not counted:
            counted.append(len(lib.drive.write_calls))
        return found

    monkeypatch.setattr(LedgerOps, "decide", counting)
    return counted


class TestAnUnfinishedShelveCarriesNoVersion:
    @pytest.mark.parametrize("mode, result", [("refuse", "needs_owner"), ("lost", "waiting")])
    @pytest.mark.parametrize("then", ["shelve", "replace"])
    async def test_the_next_decision_on_the_episode_conflicts_and_writes_nothing(
            self, lib, api, monkeypatch, mode, result, then):
        old, shown, chosen = await two_cuts_waiting(lib, api)
        first, second = shown["awaiting"]
        official = lib.drive.path_of(chosen["file"]["file_id"])
        stop_the_first_shelve(lib, mode)
        counted = writes_after_first(lib, monkeypatch)

        results = await decide(api, [decision(old, first, "shelve", shown["slot_version"]),
                                     decision(old, second, then, shown["slot_version"])])
        lib.drive.on_call = None

        assert results[0]["result"] == result and results[0]["op_id"] is not None
        assert (results[1]["result"], results[1]["code"]) == ("conflict", "version_conflict")
        assert len(lib.drive.write_calls) == counted[0]
        assert fills.moved(lib) == {first["file"]["file_id"]}
        assert lib.drive.path_of(chosen["file"]["file_id"]) == official == f"{fills.SEASON}/Show S01E01.mkv"
        assert lib.drive.path_of(second["file"]["file_id"]).startswith(f"{fills.INBOX}/")
        after = await lib.view(old.slot_id)
        assert after["active"]["member_id"] == chosen["member_id"]
        assert second["member_id"] in {m["member_id"] for m in after["awaiting"]}
