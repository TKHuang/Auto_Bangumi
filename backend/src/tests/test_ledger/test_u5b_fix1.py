"""The first U5b acceptance round (``u5b-verify-r1.md``, ``u5b-review-r1.md``).

P1 a download with no manifest was confirmed blind: ``/ledger/attention``
   sent ``files: []`` while it offered ``confirm_files``. It now lists the
   candidates the inventory read twice the same (``candidates``: path and
   size of each, their count and total), and a confirm names their
   ``fingerprint``: files that changed since answer 409 ``listing_changed``
   and nothing is confirmed.
P1 a confirm or a check again answered 200 ``done`` whatever the tidy then
   did (an ``ambiguous_episode`` release, an attempt still inventorying).
   They now answer the tidy's op, or 202 with where the attempt stands.
P1 "keep current" wrote nothing, so the same release stayed new for ever.
   It now sets the release aside (``slot_member.kept_current_at``): out of
   the prompt and the waiting count, still in the inbox, still replaceable
   and rejectable; a release that arrives later is new again.
"""

from __future__ import annotations

import json

from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.ledger_states import AttemptProblem, AttemptState, Placement
from module.domain.models.episode_version import SlotMember
from module.domain.models.ledger import CloudFile
from module.services import ledger_center
from module.services.attempt_note import InventoryNote
from module.services.ledger_center import AttemptActions
from module.services.ledger_ops import Action, DecisionItem, Result
from tests.inbox_helpers import INBOX
from tests.test_ledger.test_u5a_api import api, episodes, ow  # noqa: F401
from tests.test_ledger.test_u5a_attention import B3, no_manifest
from tests.tidy_helpers import SEASON

C3 = "[C] Show - 03 [1080p].mkv"


def attempt_actions(owner) -> AttemptActions:
    return AttemptActions(owner.session, owner.service, owner.tidy)


async def waiting_attempts(owner) -> dict[int, dict]:
    found = await owner.run(ledger_center, "attention", owner.session)
    await owner.session.commit()
    return {a["attempt_id"]: a for a in found["attempts"]}


async def offered(owner, **names) -> tuple[int, dict]:
    """An attempt with no manifest whose files were read twice the same."""
    attempt_id = await no_manifest(owner, **names)
    assert (await owner.run(attempt_actions(owner), "recheck", attempt_id)).result is Result.WAITING
    item = (await waiting_attempts(owner))[attempt_id]
    assert item["actions"][0] == "confirm_files"
    return attempt_id, item


class TestP1TheOwnerConfirmsTheFilesTheyWereShown:
    async def test_the_candidates_are_listed_with_their_count_and_size(self, ow):  # noqa: F811
        attempt_id = await no_manifest(ow)
        first = (await waiting_attempts(ow))[attempt_id]
        assert (first["actions"], first["candidates"]) == (["recheck", "abandon"], None)
        _, item = await offered_again(ow, attempt_id)
        candidates = item["candidates"]
        assert candidates["files"] == [{"path": "[A] Show - 03 [1080p]/Show - 03.mkv", "size": 700}]
        assert (candidates["count"], candidates["total_size"]) == (1, 700)
        note = InventoryNote.read((await ow.attempt(attempt_id)).problem_detail)
        assert candidates["fingerprint"] == note.fingerprint

    async def test_files_that_changed_after_the_page_read_them_are_never_confirmed(self, ow):  # noqa: F811
        attempt_id, item = await offered(ow)
        shown = item["candidates"]["fingerprint"]
        attempt = await ow.attempt(attempt_id)
        ow.drive.put_file(attempt.root_file_id, "Show - 03 extra.mkv", size=50, mime_type="video/x-matroska")
        decision = await ow.run(attempt_actions(ow), "confirm_files", attempt_id, shown)
        assert (decision.result, decision.code) == (Result.CONFLICT, "listing_changed")
        row = await ow.attempt(attempt_id)
        note = InventoryNote.read(row.problem_detail)
        assert row.state is AttemptState.INVENTORYING and note.confirmed is None and note.fingerprint != shown
        assert await ow.repo.manifest(row.info_hash) is None
        assert ow.names(SEASON) == []
        again = (await waiting_attempts(ow))[attempt_id]
        assert (again["actions"], again["candidates"]) == (["recheck", "abandon"], None)
        stale = await ow.run(attempt_actions(ow), "confirm_files", attempt_id, shown)
        assert stale.result in (Result.CONFLICT, Result.REFUSED) and ow.names(SEASON) == []

    async def test_a_page_older_than_the_last_read_is_refused_before_any_cloud_read(self, ow):  # noqa: F811
        attempt_id, _ = await offered(ow)
        before = (await ow.attempt(attempt_id)).problem_detail
        reads = len(ow.drive.calls)
        decision = await ow.run(attempt_actions(ow), "confirm_files", attempt_id, "0" * 64)
        assert (decision.result, decision.code) == (Result.CONFLICT, "listing_changed")
        assert len(ow.drive.calls) == reads
        assert (await ow.attempt(attempt_id)).problem_detail == before

    async def test_one_attempts_files_never_confirm_another(self, ow):  # noqa: F811
        mine, _ = await offered(ow)
        theirs, item = await offered(ow, root="[A] Show - 04 [1080p]", inner="Show - 04.mkv")
        theirs_before = (await ow.attempt(theirs)).problem_detail
        decision = await ow.run(attempt_actions(ow), "confirm_files", mine, item["candidates"]["fingerprint"])
        assert (decision.result, decision.code) == (Result.CONFLICT, "listing_changed")
        assert InventoryNote.read((await ow.attempt(mine)).problem_detail).confirmed is None
        assert (await ow.attempt(theirs)).problem_detail == theirs_before
        assert ow.names(SEASON) == []

    async def test_a_confirm_stays_with_its_attempt_and_never_becomes_the_hashs_manifest(self, ow):  # noqa: F811
        attempt_id, item = await offered(ow)
        decision = await ow.run(attempt_actions(ow), "confirm_files", attempt_id, item["candidates"]["fingerprint"])
        assert decision.result is Result.DONE
        row = await ow.attempt(attempt_id)
        assert await ow.repo.manifest(row.info_hash) is None
        assert InventoryNote.read(row.problem_detail).confirmed is not None

    async def test_a_folder_moved_out_of_the_inbox_is_never_confirmed(self, ow):  # noqa: F811
        attempt_id, item = await offered(ow)
        attempt = await ow.attempt(attempt_id)
        ow.drive.nodes[attempt.inbox_folder_id].parent_id = await ow.drive.ensure_folder("/Bangumi-dev/Show")
        decision = await ow.run(attempt_actions(ow), "confirm_files", attempt_id, item["candidates"]["fingerprint"])
        assert decision.result in (Result.CONFLICT, Result.REFUSED)
        row = await ow.attempt(attempt_id)
        assert row.state is AttemptState.FAILED and InventoryNote.read(row.problem_detail).confirmed is None
        assert ow.names(SEASON) == []

    async def test_a_note_with_no_listing_to_show_offers_only_a_check_again(self, ow):  # noqa: F811
        attempt_id, item = await offered(ow)
        row = await ow.attempt(attempt_id)
        raw = json.loads(row.problem_detail)
        raw.pop("listed")
        row.problem_detail = json.dumps(raw)
        await ow.session.commit()
        again = (await waiting_attempts(ow))[attempt_id]
        assert again["confirmable"] and (again["actions"], again["candidates"]) == (["recheck", "abandon"], None)
        decision = await ow.run(attempt_actions(ow), "confirm_files", attempt_id, item["candidates"]["fingerprint"])
        assert (decision.result, decision.code) == (Result.REFUSED, "not_confirmable")
        assert ow.names(SEASON) == []


async def offered_again(owner, attempt_id):
    assert (await owner.run(attempt_actions(owner), "recheck", attempt_id)).result is Result.WAITING
    return attempt_id, (await waiting_attempts(owner))[attempt_id]


class TestP1AConfirmSaysWhatTheTidyDid:
    async def test_an_ambiguous_release_after_the_confirm_waits_for_its_episode(self, ow):  # noqa: F811
        attempt_id, item = await offered(ow, root="[A] Show - 08 [1080p]", inner="Show - 09.mkv")
        decision = await ow.run(attempt_actions(ow), "confirm_files", attempt_id, item["candidates"]["fingerprint"])
        assert (decision.result, decision.code) == (Result.NEEDS_OWNER, "ambiguous_episode")
        row = await ow.attempt(attempt_id)
        assert (row.state, row.problem) == (AttemptState.COMPLETE, AttemptProblem.AMBIGUOUS_EPISODE)
        assert (await waiting_attempts(ow))[attempt_id]["actions"] == ["assign_episode", "abandon"]
        assert ow.names(SEASON) == []

    async def test_a_download_with_no_video_after_the_confirm_is_still_inventorying(self, ow):  # noqa: F811
        torrent = await ow.torrent("[A] Show - 07 notes", {"readme.txt": 700}, magnet=True)
        attempt_id = await ow.call("submit", torrent.id)
        attempt = await ow.attempt(attempt_id)
        ow.drive.finish_task(attempt.pikpak_task_id, {"readme.txt": (700, "text/plain")},
                             root_name="[A] Show - 07 notes")
        assert await ow.call("advance", attempt_id) is AttemptState.INVENTORYING
        _, item = await offered_again(ow, attempt_id)
        decision = await ow.run(attempt_actions(ow), "confirm_files", attempt_id, item["candidates"]["fingerprint"])
        assert decision.result is Result.WAITING and decision.code == "still_inventorying"
        row = await ow.attempt(attempt_id)
        assert row.state is AttemptState.INVENTORYING and decision.detail == row.problem.value
        recheck = await ow.run(attempt_actions(ow), "recheck", attempt_id)
        assert (recheck.result, recheck.code) == (Result.WAITING, "still_inventorying")


async def waiting_release(owner, name: str = B3, group: str = "B"):
    _, attempt = await owner.single(name, 800, group=group)
    await owner.tidy_attempt(attempt)


async def overview(owner) -> dict:
    found = await owner.run(ledger_center, "overview", owner.session, inbox_path=INBOX)
    await owner.session.commit()
    return found


def e03(found: dict) -> dict:
    (episode,) = found["shows"][0]["episodes"]
    return episode


class TestP1KeepCurrentIsRemembered:
    async def setup(self, owner):
        await owner.placed()
        await waiting_release(owner)
        slot = await owner.slot()
        (member,) = await owner.awaiting(slot.id)
        return slot, member

    async def test_a_kept_over_release_leaves_the_prompt_and_stays_in_the_inbox(self, ow):  # noqa: F811
        slot, member = await self.setup(ow)
        official = ow.names(SEASON)
        decision = await ow.op("keep", slot.id, member.id, slot.version)
        assert decision.result is Result.KEPT
        found = await overview(ow)
        episode = e03(found)
        assert found["waiting_count"] == 0 and episode["awaiting"] == [] and not episode["has_new_version"]
        (aside,) = episode["set_aside"]
        assert aside["member_id"] == member.id and aside["kept_current_at"] is not None
        assert aside["file"]["placement"] == "inbox" and aside["disposition"] == "awaiting_owner"
        assert ow.drive.path_of(aside["file"]["file_id"]).startswith(f"{INBOX}/")
        assert ow.names(SEASON) == official and (await ow.slot()).version == slot.version
        assert episode["shelf"] == [] and episode["rejected"] == []
        waiting = await ow.run(ledger_center, "overview", ow.session, inbox_path=INBOX, waiting_only=True)
        assert waiting["shows"] == []
        await ow.session.commit()
        assert (await ow.op("keep", slot.id, member.id, slot.version)).result is Result.KEPT

    async def test_it_holds_across_a_new_session_and_the_scheduled_tidy(self, ow):  # noqa: F811
        slot, member = await self.setup(ow)
        await ow.op("keep", slot.id, member.id, slot.version)
        await ow.tidy_pass()
        fresh = AsyncSession(ow.session.bind, expire_on_commit=False)
        try:
            found = await ledger_center.overview(fresh, inbox_path=INBOX)
        finally:
            await fresh.close()
        assert found["waiting_count"] == 0
        assert [m["member_id"] for m in e03(found)["set_aside"]] == [member.id]

    async def test_a_release_that_arrives_later_is_new(self, ow):  # noqa: F811
        slot, member = await self.setup(ow)
        await ow.op("keep", slot.id, member.id, slot.version)
        await waiting_release(ow, C3, "C")
        episode = e03(await overview(ow))
        assert [m["member_id"] for m in episode["set_aside"]] == [member.id]
        (new,) = episode["awaiting"]
        assert new["member_id"] != member.id and new["kept_current_at"] is None
        assert episode["slot_version"] == slot.version

    async def test_a_set_aside_release_can_still_replace_the_official_one(self, ow):  # noqa: F811
        slot, member = await self.setup(ow)
        await ow.op("keep", slot.id, member.id, slot.version)
        assert (await ow.op("replace", slot.id, member.id, slot.version)).result is Result.DONE
        episode = e03(await overview(ow))
        assert episode["active"]["member_id"] == member.id and episode["set_aside"] == []

    async def test_rejected_then_taken_back_it_is_new_again(self, ow):  # noqa: F811
        slot, member = await self.setup(ow)
        await ow.op("keep", slot.id, member.id, slot.version)
        assert (await ow.op("reject", slot.id, member.id, slot.version)).result is Result.DONE
        assert e03(await overview(ow))["set_aside"] == []
        assert (await ow.op("take_back", slot.id, member.id, slot.version)).result is Result.DONE
        episode = e03(await overview(ow))
        assert [m["member_id"] for m in episode["awaiting"]] == [member.id] and episode["set_aside"] == []

    async def test_a_batch_keeps_one_release_and_answers_another_in_the_same_episode(self, ow):  # noqa: F811
        slot, b = await self.setup(ow)
        await waiting_release(ow, C3, "C")
        (c,) = [m for m in await ow.awaiting(slot.id) if m.id != b.id]
        answers = await ow.op("decide_many", [
            DecisionItem(slot.id, b.id, Action.KEEP, slot.version),
            DecisionItem(slot.id, c.id, Action.REJECT, slot.version),
        ])
        assert [a.result for a in answers] == [Result.KEPT, Result.DONE]
        episode = e03(await overview(ow))
        assert [m["member_id"] for m in episode["set_aside"]] == [b.id]
        assert [m["member_id"] for m in episode["rejected"]] == [c.id] and episode["awaiting"] == []

    async def test_a_batch_keeps_one_release_and_takes_another(self, ow):  # noqa: F811
        slot, b = await self.setup(ow)
        await waiting_release(ow, C3, "C")
        (c,) = [m for m in await ow.awaiting(slot.id) if m.id != b.id]
        answers = await ow.op("decide_many", [
            DecisionItem(slot.id, c.id, Action.REPLACE, slot.version),
            DecisionItem(slot.id, b.id, Action.KEEP, slot.version),
        ])
        assert [a.result for a in answers] == [Result.DONE, Result.KEPT]
        episode = e03(await overview(ow))
        assert episode["active"]["member_id"] == c.id
        assert [m["member_id"] for m in episode["set_aside"]] == [b.id]

    async def test_a_stale_page_or_the_official_video_keeps_nothing(self, ow):  # noqa: F811
        slot, member = await self.setup(ow)
        stale = await ow.op("keep", slot.id, member.id, slot.version - 1)
        assert (stale.result, stale.code) == (Result.CONFLICT, "version_conflict")
        official = await ow.op("keep", slot.id, slot.active_member_id, slot.version)
        assert (official.result, official.code) == (Result.REFUSED, "not_awaiting")
        rows = await ow.members(SlotMember.slot_id == slot.id)
        assert all(m.kept_current_at is None for m in rows)
        assert len(e03(await overview(ow))["awaiting"]) == 1

    async def test_a_release_an_op_holds_is_not_kept(self, ow):  # noqa: F811
        slot, member = await self.setup(ow)
        row = await ow.session.get(CloudFile, member.file_ref)
        assert Placement(row.placement) is Placement.INBOX
        row.placement = Placement.SHELF
        await ow.session.commit()
        decision = await ow.op("keep", slot.id, member.id, slot.version)
        assert (decision.result, decision.code) == (Result.REFUSED, "not_in_inbox")


class TestTheApi:
    async def test_keep_through_the_batch_and_read_back(self, ow, api):  # noqa: F811
        await ow.placed()
        await waiting_release(ow)
        eps = await episodes(api)
        episode = eps["E03"]
        (member,) = episode["awaiting"]
        answer = await api.post("/api/v1/ledger/decisions", json={"items": [{
            "slot_id": episode["slot_id"], "member_id": member["member_id"], "action": "keep",
            "shown_slot_version": episode["slot_version"]}]})
        assert answer.status_code == 200 and answer.json()["results"][0]["result"] == "kept"
        assert (await api.get("/api/v1/ledger/versions")).json()["waiting_count"] == 0
        again = (await episodes(api))["E03"]
        assert again["awaiting"] == [] and [m["member_id"] for m in again["set_aside"]] == [member["member_id"]]

    async def test_confirm_files_needs_the_fingerprint_it_was_shown(self, ow, api):  # noqa: F811
        attempt_id, item = await offered(ow)
        url = f"/api/v1/ledger/attempts/{attempt_id}/confirm-files"
        assert (await api.post(url)).status_code == 422
        listed = (await api.get("/api/v1/ledger/attention")).json()["attempts"][0]
        assert listed["candidates"] == item["candidates"]
        stale = await api.post(url, json={"fingerprint": "f" * 64})
        assert (stale.status_code, stale.json()["code"]) == (409, "listing_changed")
        done = await api.post(url, json={"fingerprint": listed["candidates"]["fingerprint"]})
        assert (done.status_code, done.json()["result"]) == (200, "done")
        assert ow.names(SEASON) == ["Show S01E03.mkv"]

    async def test_a_check_again_that_still_inventories_is_202(self, ow, api):  # noqa: F811
        attempt_id = await no_manifest(ow)
        answer = await api.post(f"/api/v1/ledger/attempts/{attempt_id}/recheck")
        assert answer.status_code == 202
        assert (answer.json()["result"], answer.json()["code"]) == ("waiting", "still_inventorying")
