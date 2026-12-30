"""What the version center reads and what waits for the owner (U5a):
``ledger_center`` (overview, episode, attention, the owner's answers to an
attempt). Version swaps from before the ledger are in
``test_u5a_legacy_swaps.py``.

rc05 a download with no manifest is placed only once the owner confirms
     its files: "these N files are all of it".
rc11 an attempt whose names contradict each other places nothing until
     the owner says which episode it is, or abandons it.
"""

from __future__ import annotations

import pytest

from module.domain.ledger_states import AttemptProblem, AttemptState
from module.services import ledger_center
from module.services.ledger_center import AttemptActions
from module.services.ledger_ops import Result
from tests.inbox_helpers import INBOX, ledger_session
from tests.ledger_ops_helpers import MKV, Owner
from tests.tidy_helpers import SEASON

B3 = "[B] Show - 03 [1080p].mkv"


@pytest.fixture
async def ow(tmp_path):
    async with ledger_session(tmp_path / "attention.db") as session:
        yield Owner(session)


@pytest.fixture
def actions(ow):
    return AttemptActions(ow.session, ow.service, ow.tidy)


async def attention(ow):
    found = await ow.run(ledger_center, "attention", ow.session)
    await ow.session.commit()
    return found


async def no_manifest(ow, root="[A] Show - 03 [1080p]", inner="Show - 03.mkv"):
    torrent = await ow.torrent(root, {inner: 700}, magnet=True)
    attempt_id = await ow.call("submit", torrent.id)
    attempt = await ow.attempt(attempt_id)
    ow.drive.finish_task(attempt.pikpak_task_id, {inner: (700, MKV)}, root_name=root)
    assert await ow.call("advance", attempt_id) is AttemptState.INVENTORYING
    return attempt_id


async def ambiguous(ow):
    files = {"[A] Show - 04 [1080p].mkv": 700}
    torrent = await ow.torrent("[A] Show - 03 [1080p]", files)
    attempt_id = await ow.complete(torrent, {"[A] Show - 04 [1080p].mkv": (700, MKV)},
                                   root_name="[A] Show - 03 [1080p]")
    result = await ow.tidy_attempt(attempt_id)
    assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE
    return attempt_id


class TestRc05TheOwnerConfirmsTheFiles:
    async def test_no_manifest_waits_then_the_owner_confirms_and_it_is_placed(self, ow, actions):
        attempt_id = await no_manifest(ow)
        (item,) = (await attention(ow))["attempts"]
        assert (item["attempt_id"], item["problem"], item["actions"]) == (attempt_id, "manifest_missing", ["recheck", "abandon"])
        assert not item["confirmable"] and item["candidates"] is None
        assert (await ow.run(actions, "confirm_files", attempt_id, "x")).code == "not_confirmable"
        recheck = await ow.run(actions, "recheck", attempt_id)
        assert (recheck.result, recheck.code, recheck.detail) == (Result.WAITING, "still_inventorying",
                                                                  "manifest_missing")
        (item,) = (await attention(ow))["attempts"]
        assert item["confirmable"] and item["actions"][0] == "confirm_files"
        assert item["candidates"]["files"] == [{"path": "[A] Show - 03 [1080p]/Show - 03.mkv", "size": 700}]
        assert ow.names(SEASON) == []
        decision = await ow.run(actions, "confirm_files", attempt_id, item["candidates"]["fingerprint"])
        assert (decision.result, decision.op_state) == (Result.DONE, "committed") and decision.op_id is not None
        assert ow.names(SEASON) == ["Show S01E03.mkv"]
        assert (await attention(ow))["attempts"] == []

    async def test_another_accounts_attempt_is_not_found(self, ow, actions):
        attempt_id = await no_manifest(ow)
        ow.drive.account_key = "someone-else"
        assert (await ow.run(actions, "confirm_files", attempt_id, "x")).code == "not_found"


class TestRc11TheOwnerSaysWhichEpisode:
    async def test_an_ambiguous_attempt_is_listed_and_placed_as_the_episode_the_owner_names(self, ow, actions):
        attempt_id = await ambiguous(ow)
        (item,) = (await attention(ow))["attempts"]
        assert item["problem"] == "ambiguous_episode" and item["actions"] == ["assign_episode", "abandon"]
        assert "says 4" in item["message"] and len(item["files"]) == 1
        assert ow.names(SEASON) == []
        assert (await ow.run(actions, "assign_episode", attempt_id, 0)).code == "invalid_episode"
        decision = await ow.run(actions, "assign_episode", attempt_id, 4)
        assert decision.result is Result.DONE and decision.op_id is not None
        assert ow.names(SEASON) == ["Show S01E04.mkv"]
        assert list((await ow.slots()).keys()) == ["E04"]
        assert (await attention(ow))["count"] == 0

    async def test_the_owners_episode_wins_over_the_names(self, ow, actions):
        attempt_id = await ambiguous(ow)
        assert (await ow.run(actions, "assign_episode", attempt_id, 3)).result is Result.DONE
        assert ow.names(SEASON) == ["Show S01E03.mkv"]

    async def test_an_attempt_that_is_not_ambiguous_is_never_reassigned(self, ow, actions):
        attempt_id = await no_manifest(ow)
        assert (await ow.run(actions, "assign_episode", attempt_id, 3)).code == "not_ambiguous"

    async def test_an_abandoned_attempt_leaves_its_file_and_waits_no_more(self, ow, actions):
        attempt_id = await ambiguous(ow)
        (row,) = await ow.ledger(attempt_id)
        assert (await ow.run(actions, "abandon", attempt_id)).result is Result.DONE
        assert (await ow.attempt(attempt_id)).state is AttemptState.ABANDONED
        assert ow.drive.path_of(row.file_id).startswith(f"{INBOX}/")
        assert (await attention(ow))["count"] == 0
        await ow.tidy_pass()
        assert ow.names(SEASON) == [] and await ow.ops() == []
        assert (await ow.run(actions, "abandon", attempt_id)).code == "cannot_abandon"


class TestVersionCenter:
    async def test_the_overview_shows_the_official_and_the_waiting_release(self, ow):
        await ow.placed()
        later, attempt = await ow.single(B3, 800, group="B")
        await ow.tidy_attempt(attempt)
        found = await ow.run(ledger_center, "overview", ow.session, inbox_path=INBOX)
        await ow.session.commit()
        assert found["inbox_path"] == INBOX and found["waiting_count"] == 1
        (show,) = found["shows"]
        assert (show["title"], show["season"], show["waiting_count"]) == ("Show", 1, 1)
        (ep,) = show["episodes"]
        assert ep["episode_key"] == "E03" and ep["has_new_version"] and not ep["legacy_without_file_id"]
        assert ep["active"]["file"]["placement"] == "official"
        assert ep["active"]["file"]["name"] == "Show S01E03.mkv"
        (waiting,) = ep["awaiting"]
        assert waiting["torrent_id"] == later.id and waiting["file"]["placement"] == "inbox"
        assert waiting["file_size"] == 800 or waiting["file"]["size"] == 800
        slot = await ow.slot()
        assert ep["slot_version"] == slot.version

        assert (await ow.op("reject", slot.id, waiting["member_id"], slot.version)).result is Result.DONE
        waiting_only = await ow.run(ledger_center, "overview", ow.session, inbox_path=INBOX, waiting_only=True)
        assert waiting_only["shows"] == [] and waiting_only["waiting_count"] == 0
        everything = await ow.run(ledger_center, "overview", ow.session, inbox_path=INBOX)
        (ep,) = everything["shows"][0]["episodes"]
        assert [m["member_id"] for m in ep["rejected"]] == [waiting["member_id"]] and not ep["has_new_version"]
        await ow.session.commit()

    async def test_an_episode_shows_its_shelf_and_its_ops(self, ow):
        await ow.placed()
        _, attempt = await ow.single(B3, 800, group="B")
        await ow.tidy_attempt(attempt)
        slot = await ow.slot()
        (member,) = await ow.awaiting(slot.id)
        assert (await ow.op("replace", slot.id, member.id, slot.version)).result is Result.DONE
        found = await ow.run(ledger_center, "episode", ow.session, slot.id)
        await ow.session.commit()
        assert found["active"]["member_id"] == member.id
        (kept,) = found["shelf"]
        assert kept["file"]["placement"] == "shelf"
        assert [(o["purpose"], o["state"]) for o in found["ops"]][0] == ("replace", "committed")
        assert await ow.run(ledger_center, "episode", ow.session, 999) is None

    async def test_a_stopped_op_waits_with_its_actions(self, ow):
        await ow.placed()
        _, attempt = await ow.single(B3, 800, group="B")
        await ow.tidy_attempt(attempt)
        slot = await ow.slot()
        (member,) = await ow.awaiting(slot.id)
        theirs = ow.drive.put_file(ow.folder(SEASON), "Show S01E03.mp4", mime_type="video/mp4")
        assert (await ow.op("replace", slot.id, member.id, slot.version)).result is Result.NEEDS_OWNER
        (item,) = (await attention(ow))["ops"]
        assert (item["purpose"], item["state"], item["error_code"]) == ("replace", "needs_owner", "name_taken")
        assert theirs in item["error_detail"] and "retry" in item["actions"]
        assert item["slots"] == [slot.id] and not item["placed"]
        ow.drive.vanish(theirs)
        assert (await ow.op("retry", item["op_id"])).result is Result.DONE
        assert (await attention(ow))["ops"] == []

    async def test_a_subtitle_left_behind_is_listed_until_it_is_retried(self, ow):
        stem = "[A] Show - 03 [1080p]"
        files = {f"{stem}.mkv": (700, MKV), f"{stem}.tc.ass": (9, "text/x-ass")}
        blocker = ow.drive.put_file(await ow.drive.ensure_folder(SEASON), "Show S01E03.tc.ass", size=1)
        _, attempt = await ow.single(stem, files=files)
        await ow.tidy_attempt(attempt)
        slot = await ow.slot()
        (item,) = (await attention(ow))["subtitles"]
        assert item["slot_id"] == slot.id and item["actions"] == ["retry_subtitles"]
        assert [f["kind"] for f in item["files"]] == ["subtitle"]
        ow.drive.vanish(blocker)
        assert (await ow.op("retry_subtitles", slot.id)).result is Result.DONE
        assert (await attention(ow))["subtitles"] == []
