"""Regressions of the first U5a review round (2026-12-04): seven daily
problems one owner can run into, each proven by an independent probe.

P1-1 a card's delete never trashes a video the owner took out of the
library, alone or with its whole Season folder; P1-2 nor ends while the
drive refuses to trash one of its subtitles; P1-3 a REPLACE whose official
move the drive refuses rolls back, never leaves the old video in
``recovery/`` with the op running; P1-4 a SWITCH takes the old edition's own
subtitles to the shelf and brings the new edition's in, leaving shared and
owner subtitles; P1-5 a swap from before the ledger is restored from a
season only migration 0020 carried over, only from the Season folder it was
trashed from, and its row notes the restore whichever run commits it; P1-6
an assigned episode answers what its op did; P1-7 a version from before the
ledger is refused on its own in a batch."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

import pytest
from sqlalchemy import update

from module.api.v1 import bangumi as bangumi_api
from module.concurrency.mutation import checked_entry
from module.domain.ledger_states import (
    CloudOrigin,
    FileKind,
    OpKind,
    OpState,
    Placement,
    Seen,
    StepState,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.ledger import CloudFile
from module.services import bangumi_rules, download_removal
from module.services.downloader.cloud_drive import DriveError, WriteOutcomeUnknown
from module.services.ledger_executor import WRITE_REFUSED
from module.services.legacy_swaps import RESTORED
from tests.fake_drive import Crash
from tests.inbox_helpers import LIBRARY
from tests.ledger_ops_helpers import MKV
from tests.test_ledger import test_u5a_api
from tests.test_ledger.test_rc01_rc14_u5a import (
    official_of,
    owner_moves,
    waiting_release,
)
from tests.test_ledger.test_u5a_api import episodes, two_waiting
from tests.test_ledger.test_u5a_legacy_swaps import leftover_swap
from tests.test_ledger.test_u5a_purge_wiring import _shown
from tests.tidy_helpers import SEASON

ow = test_u5a_api.ow
api = test_u5a_api.api


async def act(api, slot, name, member):
    return await api.post(f"/api/v1/ledger/episodes/{slot['slot_id']}/{name}",
                          json={"member_id": member["member_id"], "shown_slot_version": slot["slot_version"]})


@pytest.fixture
def deletes(ow, monkeypatch):
    monkeypatch.setattr(download_removal, "purge_torrents", lambda _session, ids: ow.ledger_ops.purge(ids))
    monkeypatch.setattr(bangumi_rules, "create_downloader", lambda _config: MagicMock())

    async def delete(card):
        with checked_entry("api: delete rule"):
            return await bangumi_rules.delete_rule(ow.session, card, True, await _shown(ow, card))
    return delete


def trashed(ow):
    return [args[0] for name, args in ow.drive.write_calls if name == "trash"]


class TestP1PurgeLeavesWhatLeftTheLibrary:
    async def test_a_delete_retried_after_a_skip_never_trashes_the_owners_video(self, ow, deletes):
        stem = "[A] Show - 03"
        files = {f"TV/{stem} [TV].mkv": (800, MKV), f"Uncensored/{stem} [Uncensored].mkv": (900, MKV)}
        torrent, attempt = await ow.placed(stem, files=files)
        private, remaining = [r.file_id for r in sorted(await ow.ledger(attempt), key=lambda r: r.id)]
        season = (await ow.rows(CloudFile, CloudFile.file_id == private))[0].seen_parent_id
        await owner_moves(ow, private, await ow.drive.ensure_folder("/Personal"))
        ow.drive.blind(remaining, times=99)
        first = await deletes(torrent.bangumi_id)
        assert not first.status and await ow.session.get(Bangumi, torrent.bangumi_id) is not None
        (row,) = await ow.rows(CloudFile, CloudFile.file_id == private)
        assert row.seen_parent_id == season
        ow.drive._blind.clear()
        second = await deletes(torrent.bangumi_id)
        assert second.status and await ow.session.get(Bangumi, torrent.bangumi_id) is None
        assert ow.drive.path_of(private).startswith("/Personal/") and not ow.drive.nodes[private].trashed
        assert ow.drive.nodes[remaining].trashed and private not in trashed(ow)

    async def test_a_season_folder_moved_out_of_the_library_keeps_its_videos(self, ow, deletes):
        torrent, attempt = await ow.placed()
        (video,) = await ow.ledger(attempt)
        await owner_moves(ow, ow.folder(SEASON), await ow.drive.ensure_folder("/Personal"))
        assert ow.drive.path_of(video.file_id) == "/Personal/Season 1/Show S01E03.mkv"
        response = await deletes(torrent.bangumi_id)
        assert response.status and not ow.drive.nodes[video.file_id].trashed and not trashed(ow)
        op = next(o for o in await ow.ops() if o.kind is OpKind.PURGE)
        (step,) = await ow.steps(op.id)
        assert step.state is StepState.SKIPPED and step.detail.startswith("left_library")

    async def test_a_season_folder_inside_the_library_is_still_purged(self, ow):
        torrent, attempt = await ow.placed()
        (video,) = await ow.ledger(attempt)
        await owner_moves(ow, ow.folder(SEASON), await ow.drive.ensure_folder(f"{LIBRARY}/Archive"))
        decision = await ow.op("purge", [torrent.id])
        assert decision.op_state == "committed" and ow.drive.nodes[video.file_id].trashed


class TestP2PurgeWaitsForEverySubtitle:
    async def test_a_refused_subtitle_trash_keeps_the_card_for_the_owner(self, ow, deletes, monkeypatch):
        stem = "[A] Show - 03"
        torrent, attempt = await ow.placed(stem, files={f"{stem}.mkv": (800, MKV), f"{stem}.tc.ass": (9, "text/plain")})
        subtitle = next(r.file_id for r in await ow.ledger(attempt) if r.kind is FileKind.SUBTITLE)
        original = ow.drive.trash

        async def trash(file_id):
            if file_id == subtitle:
                raise DriveError("HTTP 403: trash refused")
            await original(file_id)

        monkeypatch.setattr(ow.drive, "trash", trash)
        response = await deletes(torrent.bangumi_id)
        assert not response.status and await ow.session.get(Bangumi, torrent.bangumi_id) is not None
        op = next(o for o in await ow.ops() if o.kind is OpKind.PURGE)
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, WRITE_REFUSED)
        assert all(s.required for s in await ow.steps(op.id))
        assert ow.drive.path_of(subtitle) == f"{SEASON}/Show S01E03.tc.ass"
        monkeypatch.setattr(ow.drive, "trash", original)
        retried = await ow.ledger_ops.retry(op.id)
        assert retried.op_state == "committed" and ow.drive.nodes[subtitle].trashed


class TestP3RefusedOfficialMoveRollsBack:
    async def test_the_old_video_comes_back_from_recovery(self, ow, api, monkeypatch):
        await two_waiting(ow)
        slot = (await episodes(api))["E03"]
        old = (await official_of(ow, slot["slot_id"]))[0].file_id
        new = slot["awaiting"][0]["file"]["file_id"]
        original, season = ow.drive.move, ow.folder(SEASON)

        async def move(file_id, parent):
            if (file_id, parent) == (new, season):
                raise DriveError("HTTP 403: official move refused")
            await original(file_id, parent)

        monkeypatch.setattr(ow.drive, "move", move)
        response = await act(api, slot, "replace", slot["awaiting"][0])
        body = response.json()
        assert (response.status_code, body["result"], body["op_state"]) == (200, "rolled_back", "rolled_back")
        assert ow.drive.path_of(old) == f"{SEASON}/Show S01E03.mkv"
        op = (await ow.ops())[-1]
        assert op.error_code == WRITE_REFUSED
        assert (await episodes(api))["E03"]["active"]["file"]["file_id"] == old

    async def test_a_refused_compensation_stops_for_the_owner(self, ow, api, monkeypatch):
        await two_waiting(ow)
        slot = (await episodes(api))["E03"]
        old = (await official_of(ow, slot["slot_id"]))[0].file_id
        new = slot["awaiting"][0]["file"]["file_id"]
        original, season = ow.drive.move, ow.folder(SEASON)

        async def move(file_id, parent):
            if parent == season and file_id in (new, old):
                raise DriveError("HTTP 403: refused")
            await original(file_id, parent)

        monkeypatch.setattr(ow.drive, "move", move)
        body = (await act(api, slot, "replace", slot["awaiting"][0])).json()
        assert (body["result"], body["code"]) == ("needs_owner", WRITE_REFUSED)
        assert "/recovery/" in ow.drive.path_of(old)
        attention = (await api.get("/api/v1/ledger/attention")).json()
        assert [o["op_id"] for o in attention["ops"]] == [body["op_id"]]
        monkeypatch.setattr(ow.drive, "move", original)
        retried = (await api.post(f"/api/v1/ledger/ops/{body['op_id']}/retry")).json()
        assert retried["op_state"] == "rolled_back" and ow.drive.path_of(old) == f"{SEASON}/Show S01E03.mkv"

    async def test_an_unanswered_move_still_waits_and_lands(self, ow, monkeypatch):
        _, _, attempt, slot, member = await waiting_release(ow)
        old = (await official_of(ow, slot.id))[0].file_id
        new = next(r.file_id for r in await ow.ledger(attempt) if r.kind is FileKind.VIDEO)
        original, season = ow.drive.move, ow.folder(SEASON)

        async def move(file_id, parent):
            if (file_id, parent) == (new, season):
                ow.drive.move_lag = 7
                await original(file_id, parent)
                ow.drive.move_lag = 0
                raise WriteOutcomeUnknown("timed out while the move was in flight")
            await original(file_id, parent)

        monkeypatch.setattr(ow.drive, "move", move)
        first = await ow.op("replace", slot.id, member.id, slot.version)
        assert first.op_state == "running"
        monkeypatch.setattr(ow.drive, "move", original)
        await ow.tidy_pass()
        assert (await ow.ops())[-1].state is OpState.COMMITTED and ".versions/" in ow.drive.path_of(old)


class TestP4SwitchTakesEditionSubtitles:
    async def test_switching_moves_only_the_editions_own_subtitles(self, ow, api):
        stem = "[A] Show - 03"
        files = {f"TV/{stem} [TV].mkv": (800, MKV),
                 f"Uncensored/{stem} [Uncensored].mkv": (900, MKV),
                 f"Uncensored/{stem} [Uncensored].tc.ass": (13, "text/plain"),
                 f"TV/{stem} [TV].tc.ass": (12, "text/plain"),
                 f"{stem}.sc.ass": (11, "text/plain")}
        _, attempt = await ow.placed(stem, files=files)
        rows = await ow.ledger(attempt)

        def by_path(path):
            (found,) = [r.file_id for r in rows if r.source_rel_path.endswith(path)]
            return found

        uncensored_sub = by_path(f"Uncensored/{stem} [Uncensored].tc.ass")
        tv_sub = by_path(f"TV/{stem} [TV].tc.ass")
        shared = by_path(f"/{stem}.sc.ass")
        manual = ow.drive.put_file(ow.folder(SEASON), "Show S01E03.manual.ass", size=11)
        assert ow.drive.path_of(uncensored_sub) == f"{SEASON}/Show S01E03.tc.ass"
        assert ow.drive.path_of(shared) == f"{SEASON}/Show S01E03.sc.ass"
        assert "/Bangumi-dev-inbox/" in ow.drive.path_of(tv_sub)
        slot = (await episodes(api))["E03"]
        response = await act(api, slot, "switch", slot["shelf"][0])
        assert response.json()["op_state"] == "committed"
        after = (await episodes(api))["E03"]
        assert after["active"]["edition_kind"] == "tv"
        assert ow.drive.path_of(tv_sub) == f"{SEASON}/Show S01E03.tc.ass"
        assert ow.drive.path_of(uncensored_sub).startswith(f"{SEASON}/.versions/")
        assert ow.drive.path_of(shared) == f"{SEASON}/Show S01E03.sc.ass"
        assert ow.drive.path_of(manual) == f"{SEASON}/Show S01E03.manual.ass"
        back = await act(api, after, "switch", after["shelf"][0])
        assert back.json()["op_state"] == "committed"
        assert ow.drive.path_of(uncensored_sub) == f"{SEASON}/Show S01E03.tc.ass"
        assert ow.drive.path_of(tv_sub).startswith(f"{SEASON}/.versions/")
        assert ow.drive.path_of(shared) == f"{SEASON}/Show S01E03.sc.ass"


async def cold_season(ow, *, trashed_from=None, name="Show S01E03.mkv"):
    """prod after migration 0020: E02 known only as ``legacy`` (no parent
    ID) and the swap of E03 that trashed its official video; no file the
    ledger placed in the season yet."""
    library = ow.drive.put_folder("", LIBRARY.strip("/"))
    season = ow.drive.put_folder(ow.drive.put_folder(library, "Show"), "Season 1")
    neighbour = ow.drive.put_file(season, "Show S01E02.mkv", size=600, mime_type=MKV)
    old = ow.drive.put_file(trashed_from or season, name, size=700, mime_type=MKV)
    ow.drive.nodes[old].trashed = True
    first = await ow.torrent("[A] Show - 03 [1080p].mkv", length=700)
    newer = await ow.torrent("[A] Show - 03v2 [1080p].mkv", length=710, salt="v2")
    e02 = EpisodeSlot(series_id=ow._series, season=1, episode_key="E02", official_name="Show S01E02")
    slot = EpisodeSlot(series_id=ow._series, season=1, episode_key="E03", official_name="Show S01E03")
    ow.session.add_all([e02, slot])
    await ow.session.flush()
    ow.session.add(CloudFile(account_key="legacy", file_id=neighbour, origin=CloudOrigin.LEGACY_KNOWN,
                             kind=FileKind.VIDEO, placement=Placement.OFFICIAL, slot_id=e02.id,
                             source_rel_path="", seen=Seen.NOT_VISIBLE))
    members = []
    for row, version in ((first, 1), (newer, 2)):
        member = SlotMember(slot_id=slot.id, torrent_id=row.id, file_path=row.name, release_version=version,
                            version_marked=version > 1, title_key="show", group_key="a", shape="single",
                            first_seen_at=datetime(2026, 1, version))
        ow.session.add(member)
        await ow.session.flush()
        members.append(member)
    slot.active_member_id = members[0].id
    ow.session.add(VersionSwap(id=1, slot_id=slot.id, from_member_id=members[0].id, to_member_id=members[1].id,
                               trigger=SwapTrigger.AUTO_UPGRADE, step=SwapStep.FAILED, error_code="name_taken",
                               retired_file_id=old, retired_action="trash"))
    await ow.session.commit()
    return season, old


class TestP5LegacyRestore:
    async def test_a_season_only_migration_carried_over_is_found_by_its_path(self, ow, api):
        season, old = await cold_season(ow)
        before = len(ow.drive.write_calls)
        probe = (await api.post("/api/v1/ledger/legacy-swaps/1/probe")).json()["probe"]
        assert (probe["safe"], probe["season_folder_id"]) == (True, season)
        assert len(ow.drive.write_calls) == before
        restored = await api.post("/api/v1/ledger/legacy-swaps/1/restore")
        assert (restored.status_code, restored.json()["result"]) == (200, "done")
        assert ow.drive.path_of(old) == f"{SEASON}/Show S01E03.mkv"

    async def test_no_season_folder_at_the_path_is_never_made(self, ow, api):
        await ow.torrent("[A] Show - 03 [1080p].mkv", length=700)
        swap, _, _, _ = await leftover_swap(ow)
        await ow.session.execute(update(CloudFile).values(account_key="legacy", seen_parent_id=None))
        await ow.session.commit()
        ow.drive.nodes[ow.folder(SEASON)].name = "Season 9"
        before = len(ow.drive.write_calls)
        probe = (await api.post(f"/api/v1/ledger/legacy-swaps/{swap}/probe")).json()["probe"]
        assert (probe["safe"], probe["reason"]) == (False, "season_folder_unknown")
        assert len(ow.drive.write_calls) == before

    async def test_a_file_trashed_from_another_folder_is_never_untrashed(self, ow, api):
        other = ow.drive.put_folder(ow.drive.put_folder("", "Archive"), "Season 2")
        _, old = await cold_season(ow, trashed_from=other)
        before = len(ow.drive.write_calls)
        probe = (await api.post("/api/v1/ledger/legacy-swaps/1/probe")).json()["probe"]
        restore = await api.post("/api/v1/ledger/legacy-swaps/1/restore")
        assert (probe["safe"], probe["reason"]) == (False, "retired_file_trashed_elsewhere")
        assert restore.status_code == 422 and not ow.drive.write_calls[before:]

    async def test_a_trashed_file_read_without_its_folder_is_never_untrashed(self, ow, api, monkeypatch):
        from module.services.downloader.cloud_drive import FileStat

        _, old = await cold_season(ow)
        original = ow.drive.stat

        async def stat(file_id):
            if file_id == old:
                return FileStat(Seen.TRASHED)
            return await original(file_id)

        monkeypatch.setattr(ow.drive, "stat", stat)
        before = len(ow.drive.write_calls)
        probe = (await api.post("/api/v1/ledger/legacy-swaps/1/probe")).json()["probe"]
        restore = await api.post("/api/v1/ledger/legacy-swaps/1/restore")
        assert (probe["safe"], probe["reason"]) == (False, "retired_file_parent_unknown")
        assert restore.status_code == 422 and not ow.drive.write_calls[before:]

    async def test_a_name_without_extension_is_refused(self, ow, api):
        _, old = await cold_season(ow, name="Show S01E03")
        probe = (await api.post("/api/v1/ledger/legacy-swaps/1/probe")).json()["probe"]
        assert (probe["safe"], probe["reason"]) == (False, "extension_unknown")

    @pytest.mark.parametrize("stop", ["unanswered", "crash"])
    async def test_a_restore_a_later_tick_finishes_notes_the_swap(self, ow, api, monkeypatch, stop):
        swap, _, _, old = await leftover_swap(ow)
        original = ow.drive.untrash

        async def untrash(file_id):
            if stop == "crash":
                await original(file_id)
                raise Crash("the process stopped after PikPak untrashed the file")
            raise WriteOutcomeUnknown("PikPak timed out")

        monkeypatch.setattr(ow.drive, "untrash", untrash)
        if stop == "crash":
            with pytest.raises(Crash):
                await api.post(f"/api/v1/ledger/legacy-swaps/{swap}/restore")
        else:
            assert (await api.post(f"/api/v1/ledger/legacy-swaps/{swap}/restore")).status_code == 202
            await original(old)
        monkeypatch.setattr(ow.drive, "untrash", original)
        await ow.tidy_pass()
        assert (await ow.ops())[-1].state is OpState.COMMITTED
        (row,) = await ow.rows(VersionSwap)
        assert row.error_code == RESTORED and f"ledger op {(await ow.ops())[-1].id}" in row.error_detail
        attention = (await api.get("/api/v1/ledger/attention")).json()
        assert not attention["legacy_swaps"]
        assert ow.drive.path_of(old) == f"{SEASON}/Show S01E03.mkv"


class TestP6AssignEpisodeAnswersItsOp:
    async def test_a_taken_name_answers_needs_owner(self, ow, api):
        name = "[A] Show - 04 [1080p].mkv"
        torrent = await ow.torrent("[A] Show - 03 [1080p]", {name: 700})
        attempt = await ow.complete(torrent, {name: (700, MKV)}, root_name="[A] Show - 03 [1080p]")
        await ow.tidy_attempt(attempt)
        await ow.drive.ensure_folder(SEASON)
        ow.drive.put_file(ow.folder(SEASON), "Show S01E04.mkv", size=2, mime_type=MKV)
        response = await api.post(f"/api/v1/ledger/attempts/{attempt}/assign-episode", json={"episode": 4})
        body = response.json()
        assert (response.status_code, body["result"], body["code"]) == (202, "needs_owner", "name_taken")
        attention = (await api.get("/api/v1/ledger/attention")).json()
        assert [o["op_id"] for o in attention["ops"]] == [body["op_id"]]

    async def test_a_free_name_answers_done(self, ow, api):
        name = "[A] Show - 04 [1080p].mkv"
        torrent = await ow.torrent("[A] Show - 03 [1080p]", {name: 700})
        attempt = await ow.complete(torrent, {name: (700, MKV)}, root_name="[A] Show - 03 [1080p]")
        await ow.tidy_attempt(attempt)
        response = await api.post(f"/api/v1/ledger/attempts/{attempt}/assign-episode", json={"episode": 4})
        body = response.json()
        assert (response.status_code, body["result"], body["op_state"]) == (200, "done", "committed")


class TestP7LegacyVersionInABatch:
    async def test_a_legacy_shelf_version_is_refused_alone(self, ow, api):
        await two_waiting(ow)
        e3 = (await episodes(api))["E03"]
        assert (await act(api, e3, "replace", e3["awaiting"][0])).status_code == 200
        (legacy,) = (await episodes(api))["E03"]["shelf"]
        await ow.session.execute(update(CloudFile).where(CloudFile.file_id == legacy["file"]["file_id"])
                                 .values(account_key="legacy", seen_parent_id=None, seen_name=None,
                                         source_rel_path="", attempt_id=None))
        await ow.session.commit()
        e3, e4 = [(await episodes(api))[e] for e in ("E03", "E04")]
        response = await api.post("/api/v1/ledger/decisions", json={"items": [
            {"slot_id": e3["slot_id"], "member_id": e3["shelf"][0]["member_id"], "action": "reject",
             "shown_slot_version": e3["slot_version"]},
            {"slot_id": e4["slot_id"], "member_id": e4["awaiting"][0]["member_id"], "action": "replace",
             "shown_slot_version": e4["slot_version"]},
        ]})
        first, second = response.json()["results"]
        assert response.status_code == 200
        assert (first["result"], first["code"], first["http_status"]) == ("refused", "legacy_unconfirmed", 422)
        assert second["result"] == "done"
        assert not ow.drive.nodes[legacy["file"]["file_id"]].trashed
        single = await act(api, (await episodes(api))["E03"], "reject", e3["shelf"][0])
        assert (single.status_code, single.json()["code"]) == (422, "legacy_unconfirmed")


class TestU5bWiring:
    async def test_the_old_cancel_is_refused_under_pikpak(self, ow, api):
        swap, _, _, _ = await leftover_swap(ow)
        await ow.session.execute(update(VersionSwap).where(VersionSwap.id == swap).values(step=SwapStep.FETCHING))
        await ow.session.commit()
        api._transport.app.include_router(bangumi_api.router, prefix="/api/v1")
        answer = await api.post(f"/api/v1/bangumi/version-swaps/{swap}/cancel")
        assert answer.status_code == 409 and answer.json()["error_type"] == "ledger_owns_versions"
        (row,) = await ow.rows(VersionSwap)
        assert row.step is SwapStep.FETCHING

    async def test_only_a_release_rejected_from_the_inbox_can_be_taken_back(self, ow, api):
        await two_waiting(ow)
        e3, e4 = [(await episodes(api))[e] for e in ("E03", "E04")]
        assert (await act(api, e3, "reject", e3["awaiting"][0])).status_code == 200
        assert (await act(api, e4, "replace", e4["awaiting"][0])).status_code == 200
        e4 = (await episodes(api))["E04"]
        assert (await act(api, e4, "reject", e4["shelf"][0])).status_code == 200
        e3, e4 = [(await episodes(api))[e] for e in ("E03", "E04")]
        assert [m["can_take_back"] for m in e3["rejected"]] == [True]
        assert [m["can_take_back"] for m in e4["rejected"]] == [False]
        assert (await act(api, e4, "take-back", e4["rejected"][0])).json()["code"] == "cannot_take_back"
        assert (await act(api, e3, "take-back", e3["rejected"][0])).status_code == 200
