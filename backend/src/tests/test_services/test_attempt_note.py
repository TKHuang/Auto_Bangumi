"""What a download attempt's row and note say: each question as a table over
the states, submits and messages that decide it. The notes are literal JSON,
as old rows hold them."""

import hashlib
import json

import pytest

from module.domain.ledger_states import AttemptProblem, AttemptState, FileKind
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.torrent_manifest import Manifest, ManifestFile
from module.services.attempt_note import (
    InventoryNote,
    Offer,
    confirm_offer,
    inbox_foreign,
    listing_offer,
    proven_own,
    refusal,
    still_running,
    unrecorded_own,
)

HASH = "ab" * 20
NOT_JSON = "throttled_after_retry: PikPak said no"
WRONG_TYPES = json.dumps({"submit": 1, "message": ["x"], "root_verified": "yes", "downloading": "a.mkv",
                          "confirmable": 1, "tries": -1, "foreign": [1]})


def row(state=AttemptState.FAILED, detail=None, problem=None, **values) -> DownloadAttempt:
    if isinstance(detail, dict):
        detail = json.dumps(detail)
    return DownloadAttempt(state=state, problem=problem, problem_detail=detail, info_hash=HASH, **values)


@pytest.mark.parametrize("text", [None, "", NOT_JSON, "[1]", WRONG_TYPES])
def test_a_note_that_cannot_be_read_says_nothing(text):
    assert InventoryNote.read(text) == InventoryNote()


@pytest.mark.parametrize("state, detail, words, given_up", [
    (AttemptState.FAILED, {"submit": "not_sent", "message": "no quota"}, "no quota", "no quota"),
    (AttemptState.FAILED, {"submit": "not_sent"}, "", ""),
    (AttemptState.ABANDONED, {"submit": "not_sent", "message": "no quota"}, None, "no quota"),
    (AttemptState.SUBMITTING, {"submit": "not_sent", "message": "throttled"}, None, None),
    (AttemptState.FAILED, {"submit": "uncertain", "message": "timeout"}, None, None),
    (AttemptState.FAILED, {"submit": "sending"}, None, None),
    # Before ``submit`` was kept on a failure, the message alone proves no refusal.
    (AttemptState.FAILED, {"message": "submit refused (rejected): no"}, None, None),
    (AttemptState.FAILED, NOT_JSON, None, None),
])
def test_refusal_is_the_cloud_saying_it_made_no_task(state, detail, words, given_up):
    attempt = row(state, detail)
    assert (refusal(attempt), refusal(attempt, given_up=True)) == (words, given_up)


@pytest.mark.parametrize("detail, never", [
    ({"submit": "not_sent", "message": "no quota"}, True),
    ({"submit": "sending"}, False),
    ({"submit": "uncertain", "message": "submit refused (throttled): no"}, False),
    ({"message": "withdrawn_before_send: the torrent no longer waited"}, True),
    ({"message": "submit refused (rejected): no"}, True),
    ({"message": "throttled_after_retry: the resend was refused"}, True),
    ({"message": "the task failed"}, False),
    ({"submit": "not_sent", "message": "x submit_outcome_unknown y"}, False),
    ({}, False),
    (NOT_JSON, False),
    ({"message": 3}, False),
])
def test_never_sent_needs_the_refusal_or_a_message_from_before_any_send(detail, never):
    text = detail if isinstance(detail, str) else json.dumps(detail)
    assert InventoryNote.read(text).never_sent() is never


@pytest.mark.parametrize("state, problem, detail, running", [
    (AttemptState.DOWNLOADING, None, None, True),
    (AttemptState.INVENTORYING, None, NOT_JSON, True),
    (AttemptState.DOWNLOADING, AttemptProblem.TASK_GONE, {"message": "task_gone: missing"}, False),
    (AttemptState.INVENTORYING, AttemptProblem.WAITING_LISTING, {"downloading": ["a.mkv"]}, True),
    (AttemptState.INVENTORYING, AttemptProblem.WAITING_LISTING,
     {"message": "the task still runs: waiting for every file it promises"}, True),
    (AttemptState.INVENTORYING, AttemptProblem.WAITING_LISTING,
     {"message": "the task list does not show the task: waiting"}, False),
    (AttemptState.INVENTORYING, AttemptProblem.WAITING_LISTING, {"downloading": "a.mkv"}, False),
    (AttemptState.SUBMITTING, None, None, False),
    (AttemptState.COMPLETE, None, None, False),
    (AttemptState.FAILED, AttemptProblem.TASK_ERROR, {"downloading": ["a.mkv"]}, False),
])
def test_still_running(state, problem, detail, running):
    assert still_running(row(state, detail, problem)) is running


LISTED = json.dumps([["Show/01.mkv", "F1", 700, True]])
CONFIRMABLE = {"confirmable": True, "listed": LISTED, "fingerprint": hashlib.sha256(LISTED.encode()).hexdigest()}
OFFER = Offer(CONFIRMABLE["fingerprint"], [("Show/01.mkv", 700)], ("F1",))
PARTIAL = json.dumps([["Show/01.mkv", "F1", 700, False]])


@pytest.mark.parametrize("state, problem, changes, listing, confirm", [
    (AttemptState.INVENTORYING, AttemptProblem.MANIFEST_MISSING, {}, OFFER, OFFER),
    # The manifest came since: the note keeps the listing and nobody is asked.
    (AttemptState.INVENTORYING, AttemptProblem.WAITING_LISTING, {}, OFFER, None),
    (AttemptState.INVENTORYING, None, {}, OFFER, None),
    (AttemptState.DOWNLOADING, AttemptProblem.MANIFEST_MISSING, {}, None, None),
    (AttemptState.FAILED, AttemptProblem.MANIFEST_MISSING, {}, None, None),
    (AttemptState.ABANDONED, AttemptProblem.MANIFEST_MISSING, {}, None, None),
    (AttemptState.INVENTORYING, AttemptProblem.MANIFEST_MISSING, {"confirmable": False}, None, None),
    (AttemptState.INVENTORYING, AttemptProblem.MANIFEST_MISSING, {"confirmed": "{}"}, None, None),
    (AttemptState.INVENTORYING, AttemptProblem.MANIFEST_MISSING, {"fingerprint": "other"}, None, None),
    (AttemptState.INVENTORYING, AttemptProblem.MANIFEST_MISSING, {"listed": 5}, None, None),
    (AttemptState.INVENTORYING, AttemptProblem.MANIFEST_MISSING,
     {"listed": PARTIAL, "fingerprint": hashlib.sha256(PARTIAL.encode()).hexdigest()}, None, None),
])
def test_what_the_owner_may_confirm(state, problem, changes, listing, confirm):
    attempt = row(state, CONFIRMABLE | changes, problem)
    assert (listing_offer(attempt), confirm_offer(attempt)) == (listing, confirm)


@pytest.mark.parametrize("state, detail, own", [
    (AttemptState.COMPLETE, None, True),
    (AttemptState.FAILED, {"root_verified": True}, True),
    (AttemptState.DOWNLOADING, {"root_verified": False}, False),
    (AttemptState.FAILED, {"root_verified": "true"}, False),
    (AttemptState.FAILED, NOT_JSON, False),
])
def test_a_task_is_proven_by_a_complete_attempt_or_its_root_read(state, detail, own):
    assert proven_own(row(state, detail)) is own


@pytest.mark.parametrize("verified, task, root, dropped", [
    (False, "T", "R", True),
    (False, "T", None, True),
    (False, None, "R", True),
    (False, None, None, False),
    (True, "T", "R", False),
])
def test_only_an_unproven_task_is_let_go(verified, task, root, dropped):
    note = InventoryNote(root_verified=verified)
    assert note.drop_unproven(task, root) is dropped
    assert (note.dropped_task, note.dropped_root) == ((task, root) if dropped else (None, None))


@pytest.mark.parametrize("left, shown", [
    # By its path, as an older note has it, and by its ID: another file may have the path since.
    (["gone.mkv"], []),
    (["F3"], [("gone.mkv", 7, "F4")]),
])
def test_the_foreign_files_still_in_the_inbox(left, shown):
    attempt = row(detail={
        "foreign": ["b.mkv", "path alone.mkv", "gone.mkv"],
        "foreign_ids": {"F1": "b.mkv", "F2": "seen before.mkv", "F3": "gone.mkv", "F4": "gone.mkv"},
        "foreign_sizes": {"b.mkv": 5, "path alone.mkv": 9, "gone.mkv": 6},
        "in_root": {"F4": 7},
        "left_inbox": left,
    })
    assert inbox_foreign(attempt) == [
        ("b.mkv", 5, "F1"), *shown, ("path alone.mkv", 9, None), ("seen before.mkv", None, "F2")]


VIDEOS = Manifest(HASH, "Show", tuple(ManifestFile(i, f"Show/{i}.mkv", size, FileKind.VIDEO)
                                      for i, size in enumerate((700, 800, 900, 900))))
BY_HASH = {"foreign_ids": {"A": f"Show/{HASH}"}, "in_root": {"A": 800}}
TWO = {"foreign_ids": {"A": f"Show/{HASH}", "B": f"Show/more/{HASH.upper()}"}, "in_root": {"A": 800, "B": 800}}
MALFORMED = "{}"
CONFIRMED = json.dumps({"root": "", "files": [[0, f"Show/{HASH}", 800, "video"]]})


@pytest.mark.parametrize("detail, recorded, manifest, own", [
    (BY_HASH, [], VIDEOS, {"A": 1}),
    ({"foreign_ids": {"A": "Show/0.mkv"}, "in_root": {"A": 700}}, [], VIDEOS, {"A": 0}),
    # The entry has a file, wherever that one is now.
    (BY_HASH, [1], VIDEOS, {}),
    # Not under the root, never seen there, or no longer in the folder.
    (BY_HASH | {"left_root": ["A"]}, [], VIDEOS, {}),
    (BY_HASH | {"in_root": {}}, [], VIDEOS, {}),
    (BY_HASH | {"in_root": None}, [], VIDEOS, {}),
    (BY_HASH | {"left_inbox": ["A"]}, [], VIDEOS, {}),
    (BY_HASH | {"root_verified": False}, [], VIDEOS, {}),
    # Two of one entry prove nothing, also once one of them left.
    (TWO, [], VIDEOS, {}),
    (TWO | {"left_inbox": ["A"]}, [], VIDEOS, {}),
    # One size, two entries.
    (BY_HASH | {"in_root": {"A": 900}}, [], VIDEOS, {}),
    # A path goes before a size.
    ({"foreign_ids": {"A": f"Show/{HASH}", "B": "Show/1.mkv"}, "in_root": {"A": 800, "B": 800}}, [], VIDEOS, {"B": 1}),
    # No manifest: the root itself, no other file.
    ({"foreign_ids": {"ROOT": "x.mkv", "A": "y.mkv"}, "in_root": {"ROOT": 5, "A": 5}}, [], None, {"ROOT": None}),
    (BY_HASH, [], None, {}),
    # The manifest the owner confirmed goes before the hash's; a malformed one proves nothing.
    (BY_HASH | {"confirmed": CONFIRMED}, [], VIDEOS, {"A": 0}),
    (BY_HASH | {"confirmed": MALFORMED}, [], VIDEOS, {}),
])
def test_whose_an_unrecorded_file_is(detail, recorded, manifest, own):
    attempt = row(AttemptState.ABANDONED, {"root_verified": True} | detail, root_file_id="ROOT")
    found = unrecorded_own(attempt, [CloudFile(manifest_index=i) for i in recorded], manifest)
    assert {file_id: entry and entry.index for file_id, entry in found.items()} == own


@pytest.mark.parametrize("message, duplicate", [
    ("submit refused (duplicate): x; duplicate_unverified: PikPak reports", True),
    ("submit refused (rejected): x", False),
    ("", False),
])
def test_an_unproven_duplicate(message, duplicate):
    assert InventoryNote(message=message).duplicate_unverified() is duplicate


@pytest.mark.parametrize("text, episode", [("3", 3.0), ("12.5", 12.5), ("0", None), ("x", None), (None, None)])
def test_the_assigned_episode(text, episode):
    assert InventoryNote(assigned_episode=text).assigned() == episode
