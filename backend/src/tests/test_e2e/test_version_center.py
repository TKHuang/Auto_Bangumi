"""Episode version endpoints, through the full app (U8).

Rows are seeded straight into the app's database; the downloader is the
mocked one of the e2e fixtures, and the swap worker wake is recorded.
"""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from module.conf import settings
from module.database.engine import sync_engine
from module.domain.episode_versions import HoldReason
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.owed import DownloaderRemoval
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent
from module.scheduler.jobs.cloud_status import cloud_status_job
from module.services.downloader.interface import (
    Deleted,
    HeldFile,
    HeldTorrent,
    Presence,
)

T0 = datetime(2026, 11, 9, 2, 23)
SEASON = "Bangumi/Show/Season 1"


@pytest.fixture
def deletes(monkeypatch):
    """Replaced files are deleted: qBittorrent has no trash to move them to."""
    monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "delete")


@pytest.fixture
def wake(deletes):
    woken = MagicMock()
    with patch("module.scheduler.jobs.rename.wake_settle", woken):
        yield woken


def _member(slot, torrent, *, version=1, marked=False, minutes=0, group="mikan:1|Group",
            token="06", hold=None, state=MemberFileState.READY) -> SlotMember:
    return SlotMember(
        slot_id=slot.id, torrent_id=torrent.id, file_path="", release_version=version,
        version_marked=marked, title_key="[Group] Show - 06 [1080p]", episode_token=token,
        group_key=group, shape="single", file_size=1000, file_state=state, hold_reason=hold,
        hold_detail=hold.value if hold else None, first_seen_at=T0 + timedelta(minutes=minutes),
    )


def seed(extra=None) -> dict:
    """Show S01E06: v1 active, v2 newer of its line; ``extra`` adds rows."""
    with Session(sync_engine) as s:
        series = Series(canonical_title="Show", normalized_title="show", season=1, root_path="Bangumi/Show")
        s.add(series)
        s.flush()
        bangumi = Bangumi(series_id=series.id, group_name="Group", mikan_subgroup_id=1)
        s.add(bangumi)
        s.flush()
        torrents = {}
        for key, name, minutes in (("v1", "[Group] Show - 06 [1080p]", 0), ("v2", "[Group] Show - 06v2 [1080p]", 60)):
            torrents[key] = Torrent(
                bangumi_id=bangumi.id, name=name, hash=(key[-1] * 40), url=f"magnet:?xt=urn:btih:{key[-1] * 40}",
                downloaded=True, created_at=T0 + timedelta(minutes=minutes), pikpak_cloud_path=SEASON,
                rename_status=RenameStatus.DONE if key == "v1" else RenameStatus.PENDING,
            )
            s.add(torrents[key])
        s.flush()
        slot = EpisodeSlot(series_id=series.id, season=1, episode_key="E06", official_name="Show S01E06")
        s.add(slot)
        s.flush()
        members = {
            "v1": _member(slot, torrents["v1"]),
            "v2": _member(slot, torrents["v2"], version=2, marked=True, minutes=60),
        }
        s.add_all(members.values())
        s.flush()
        slot.active_member_id = slot.lineage_member_id = members["v1"].id
        ids = {"bangumi": bangumi.id, "series": series.id, "slot": slot.id}
        if extra:
            extra(s, bangumi, slot, ids)
        s.flush()
        ids.update({f"m_{k}": m.id for k, m in members.items()})
        ids.update({f"t_{k}": t.id for k, t in torrents.items()})
        s.commit()
    return ids


def held(kind: HoldReason, count=1, group="mikan:1|Group", token="3 - 04"):
    def add(s, bangumi, slot, ids):
        for n in range(count):
            torrent = Torrent(
                bangumi_id=bangumi.id, name=f"[Group] Show - 0{7 + n} held", hash=f"{n + 5}" * 40,
                url="u", downloaded=True, created_at=T0, pikpak_cloud_path=SEASON,
                rename_status=RenameStatus.CONFLICT, rename_conflict_target="Show S01E06.mp4",
            )
            s.add(torrent)
            s.flush()
            member = _member(slot, torrent, minutes=200 + n, group=group, token=token, hold=kind)
            s.add(member)
            s.flush()
            ids[f"held{n}"] = member.id
            ids[f"held_t{n}"] = torrent.id
    return add


def holds(mock_dl, info_hash: str, name: str, folder: str = SEASON) -> None:
    """qBittorrent has this torrent, with one video, until it deletes it,
    beside v1, whose file is the one in use."""
    videos = {info_hash: name, "1" * 40: "Show S01E06.mp4"}
    mock_dl.held.return_value = {
        held: HeldTorrent(held, folder, True, False, (HeldFile(0, video, 900, Presence.THERE),), ours=True)
        for held, video in videos.items()}
    mock_dl.held_hashes.return_value = {info_hash}


def _no_file_touched(mock_dl) -> None:
    mock_dl.retire_file.assert_not_called()
    mock_dl.torrents_delete.assert_not_called()


def slot_row(slot_id) -> EpisodeSlot:
    with Session(sync_engine) as s:
        return s.get(EpisodeSlot, slot_id)


def swaps() -> list[VersionSwap]:
    with Session(sync_engine) as s:
        return list(s.scalars(select(VersionSwap).order_by(VersionSwap.id)))


@pytest.mark.e2e
class TestEpisodes:
    def test_list_the_episodes_of_a_bangumi(self, authed_client):
        client, _, _ = authed_client
        ids = seed()

        resp = client.get(f"/api/v1/bangumi/{ids['bangumi']}/episodes")

        assert resp.status_code == 200
        [episode] = resp.json()
        assert episode["slot_id"] == ids["slot"] and episode["episode_key"] == "E06"
        assert episode["label"] == "第 6 集" and episode["official_name"] == "Show S01E06"
        assert episode["state"] == "auto" and episode["newer_available"] is True
        assert episode["active"] == {"member_id": ids["m_v1"], "label": "初版 #1"}
        assert episode["version_count"] == 2 and episode["swap"] is None
        assert isinstance(episode["slot_version"], int)

    def test_unknown_bangumi_is_404(self, authed_client):
        client, _, _ = authed_client
        assert client.get("/api/v1/bangumi/999/episodes").status_code == 404

    def test_one_episode_lists_its_versions(self, authed_client, deletes):
        client, _, _ = authed_client
        ids = seed()

        body = client.get(f"/api/v1/bangumi/episodes/{ids['slot']}").json()

        labels = {m["member_id"]: (m["label"], m["is_active"], m["can_switch"]) for m in body["members"]}
        assert labels == {ids["m_v1"]: ("初版 #1", True, False), ids["m_v2"]: ("v2", False, True)}
        assert body["slot"]["slot_id"] == ids["slot"] and body["swaps"] == []
        assert client.get("/api/v1/bangumi/episodes/999").status_code == 404

    def test_requires_login(self, e2e_client):
        client, _ = e2e_client
        assert client.get("/api/v1/bangumi/episodes/1").status_code == 401


@pytest.mark.e2e
class TestSwitch:
    def test_switch_pins_requests_a_swap_and_wakes_the_worker(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed()
        version = slot_row(ids["slot"]).version

        resp = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch",
                           json={"member_id": ids["m_v2"], "slot_version": version})

        assert resp.status_code == 202
        [swap] = swaps()
        assert resp.json()["data"]["swap_id"] == swap.id
        assert (swap.trigger, swap.step, swap.to_member_id) == (SwapTrigger.MANUAL_SWITCH, SwapStep.REQUESTED, ids["m_v2"])
        assert slot_row(ids["slot"]).pinned_member_id == ids["m_v2"]
        wake.assert_called_once()

    def test_a_stale_slot_version_is_409_and_changes_nothing(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed()
        version = slot_row(ids["slot"]).version

        resp = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch",
                           json={"member_id": ids["m_v2"], "slot_version": version - 1})

        assert resp.status_code == 409 and resp.json()["error_type"] == "version_conflict"
        assert swaps() == [] and slot_row(ids["slot"]).pinned_member_id is None
        wake.assert_not_called()

    def test_two_pages_switching_at_once_only_the_first_wins(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed()
        version = slot_row(ids["slot"]).version
        body = {"member_id": ids["m_v2"], "slot_version": version}

        first = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch", json=body)
        second = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch", json=body)

        assert first.status_code == 202 and second.status_code == 409
        assert len(swaps()) == 1

    def test_a_swap_in_flight_is_409(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed()
        v = slot_row(ids["slot"]).version
        client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch", json={"member_id": ids["m_v2"], "slot_version": v})

        resp = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch",
                           json={"member_id": ids["m_v1"], "slot_version": slot_row(ids["slot"]).version})

        assert resp.status_code == 409 and resp.json()["error_type"] == "swap_in_flight"

    def test_a_version_held_as_a_misread_episode_cannot_be_switched_to(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed(held(HoldReason.TOKEN_MISMATCH))

        resp = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch",
                           json={"member_id": ids["held0"], "slot_version": slot_row(ids["slot"]).version})

        assert resp.status_code == 422 and resp.json()["error_type"] == "cannot_switch"

    def test_pinning_the_active_version_needs_no_swap(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed()

        resp = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch",
                           json={"member_id": ids["m_v1"], "slot_version": slot_row(ids["slot"]).version})

        assert resp.status_code == 200 and resp.json()["data"]["swap_id"] is None
        assert swaps() == [] and slot_row(ids["slot"]).pinned_member_id == ids["m_v1"]

    def test_follow_latest_unpins_and_requests_the_newest(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed()
        client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch",
                    json={"member_id": ids["m_v1"], "slot_version": slot_row(ids["slot"]).version})

        resp = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/follow-latest",
                           json={"slot_version": slot_row(ids["slot"]).version})

        assert resp.status_code == 200
        [swap] = swaps()
        assert resp.json()["data"]["swap_id"] == swap.id and swap.trigger == SwapTrigger.FOLLOW_LATEST
        assert slot_row(ids["slot"]).pinned_member_id is None
        assert client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/follow-latest",
                           json={"slot_version": 0}).status_code == 409

    def test_follow_latest_when_the_newest_is_active_starts_nothing(self, authed_client, wake):
        client, _, _ = authed_client

        def v2_active(s, bangumi, slot, ids):
            s.flush()

        ids = seed(v2_active)
        with Session(sync_engine) as s:
            slot = s.get(EpisodeSlot, ids["slot"])
            slot.active_member_id, slot.pinned_member_id = ids["m_v2"], ids["m_v2"]
            s.commit()

        resp = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/follow-latest",
                           json={"slot_version": slot_row(ids["slot"]).version})

        assert resp.status_code == 200 and resp.json()["data"]["swap_id"] is None


def _disable_the_rule(ids) -> None:
    with Session(sync_engine) as s:
        s.get(Bangumi, ids["bangumi"]).deleted = True
        s.commit()


def _own_folder(ids) -> None:
    with Session(sync_engine) as s:
        s.get(Bangumi, ids["bangumi"]).path_override = "Bangumi/Elsewhere"
        s.commit()


@pytest.mark.e2e
class TestWhatStopsASwitch:
    """The page offers no switch that would fail, says what is in the way,
    and the server answers the same."""

    def _refused(self, client, ids, why):
        detail = client.get(f"/api/v1/bangumi/episodes/{ids['slot']}").json()
        shown = {m["member_id"]: (m["can_switch"], m["switch_block"]) for m in detail["members"]}
        assert shown == {ids["m_v1"]: (False, None), ids["m_v2"]: (False, why)}
        resp = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch",
                           json={"member_id": ids["m_v2"], "slot_version": slot_row(ids["slot"]).version})
        assert (resp.status_code, resp.json()["error_type"]) == (422, "cannot_switch")
        assert resp.json()["data"]["switch_block"] == why
        assert swaps() == [] and slot_row(ids["slot"]).pinned_member_id is None

    def test_the_default_trash_setting_with_qbittorrent(self, authed_client):
        client, _, _ = authed_client
        assert settings.bangumi_manage.replaced_file_action == "trash"
        self._refused(client, seed(), "retire_action")

    def test_a_disabled_rule(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed()
        _disable_the_rule(ids)
        self._refused(client, ids, "rule_disabled")

    def test_a_folder_of_the_rules_own(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed()
        _own_folder(ids)
        self._refused(client, ids, "own_folder")

    def test_a_rename_method_that_names_nothing(self, authed_client, wake, monkeypatch):
        client, _, _ = authed_client
        monkeypatch.setattr(settings.bangumi_manage, "rename_method", "none")
        self._refused(client, seed(), "naming_method")

    def test_an_empty_episode_needs_no_file_removed(self, authed_client):
        client, _, _ = authed_client
        ids = seed()
        with Session(sync_engine) as s:
            s.get(EpisodeSlot, ids["slot"]).active_member_id = None
            s.commit()
        detail = client.get(f"/api/v1/bangumi/episodes/{ids['slot']}").json()
        assert {m["member_id"]: m["can_switch"] for m in detail["members"]}[ids["m_v2"]] is True

    def test_follow_latest_unpins_and_says_what_stops_the_switch(self, authed_client, wake, monkeypatch):
        client, _, _ = authed_client
        monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "trash")
        ids = seed()
        with Session(sync_engine) as s:
            s.get(EpisodeSlot, ids["slot"]).pinned_member_id = ids["m_v1"]
            s.commit()

        resp = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/follow-latest",
                           json={"slot_version": slot_row(ids["slot"]).version})

        assert resp.status_code == 200 and swaps() == []
        assert (resp.json()["data"]["swap_id"], resp.json()["data"]["switch_block"]) == (None, "retire_action")
        assert slot_row(ids["slot"]).pinned_member_id is None
        wake.assert_not_called()

    def test_a_failed_switch_is_not_retried(self, authed_client):
        client, _, _ = authed_client
        ids = seed()
        with Session(sync_engine) as s:
            swap = VersionSwap(slot_id=ids["slot"], from_member_id=ids["m_v1"], to_member_id=ids["m_v2"],
                               trigger=SwapTrigger.MANUAL_SWITCH, step=SwapStep.FAILED, error_code="unsupported")
            s.add(swap)
            s.commit()
            swap_id = swap.id

        resp = client.post(f"/api/v1/bangumi/version-swaps/{swap_id}/retry")

        assert resp.status_code == 422 and resp.json()["data"]["switch_block"] == "retire_action"
        assert len(swaps()) == 1

    def test_a_held_release_says_which_answers_are_stopped(self, authed_client):
        client, mock_dl, _ = authed_client
        ids = seed(held(HoldReason.OTHER_GROUP, group="mikan:9|Other"))

        [conflict] = client.get("/api/v1/bangumi/version-conflicts").json()["conflicts"]
        assert conflict["held"][0]["blocked_actions"] == {
            "keep_current": "retire_action", "use_this": "retire_action"}

        for action in ("keep_current", "use_this"):
            resp = client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve",
                               json={"action": action, "member_id": ids["held0"]})
            assert (resp.status_code, resp.json()["data"]["switch_block"]) == (422, "retire_action")
        _no_file_touched(mock_dl)
        assert client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve",
                           json={"action": "keep_both", "member_id": ids["held0"]}).status_code == 200


def _trash_v2_and_pin_v1(ids) -> None:
    with Session(sync_engine) as s:
        s.get(SlotMember, ids["m_v2"]).file_state = MemberFileState.TRASHED
        s.get(EpisodeSlot, ids["slot"]).pinned_member_id = ids["m_v1"]
        s.commit()


@pytest.mark.e2e
class TestAReleaseGoneFromTheSeasonFolder:
    """No downloader downloads a replaced release again: no swap to it is
    offered, started or retried."""

    @pytest.fixture(autouse=True)
    def qbittorrent(self, monkeypatch):
        from module.conf import settings

        monkeypatch.setattr(settings.downloader, "type", "qbittorrent")

    def test_a_replaced_version_cannot_be_switched_to(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed()
        _trash_v2_and_pin_v1(ids)

        detail = client.get(f"/api/v1/bangumi/episodes/{ids['slot']}").json()
        resp = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch",
                           json={"member_id": ids["m_v2"], "slot_version": slot_row(ids["slot"]).version})

        assert {m["member_id"]: m["can_switch"] for m in detail["members"]}[ids["m_v2"]] is False
        assert resp.status_code == 422 and swaps() == []

    def test_follow_latest_unpins_and_says_it_cannot_switch(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed()
        _trash_v2_and_pin_v1(ids)

        resp = client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/follow-latest",
                           json={"slot_version": slot_row(ids["slot"]).version})

        assert resp.status_code == 200
        assert resp.json()["data"]["swap_id"] is None and resp.json()["data"]["cannot_stage"] is True
        assert swaps() == [] and slot_row(ids["slot"]).pinned_member_id is None
        wake.assert_not_called()

    def test_a_failed_swap_to_it_is_not_retried(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed()
        with Session(sync_engine) as s:
            swap = VersionSwap(slot_id=ids["slot"], from_member_id=ids["m_v1"], to_member_id=ids["m_v2"],
                               trigger=SwapTrigger.MANUAL_SWITCH, step=SwapStep.FAILED, error_code="unsupported")
            s.add(swap)
            s.get(SlotMember, ids["m_v2"]).file_state = MemberFileState.TRASHED
            s.commit()
            swap_id = swap.id

        resp = client.post(f"/api/v1/bangumi/version-swaps/{swap_id}/retry")

        assert resp.status_code == 422 and len(swaps()) == 1

    def test_pikpak_cannot_switch_until_the_ledger_replaces_files(self, authed_client, wake, monkeypatch):
        """PikPak files are placed by the file ledger now; its replace,
        switch and restore come with U5, and no swap runs on PikPak."""
        from module.conf import settings

        monkeypatch.setattr(settings.downloader, "type", "pikpak")
        client, _, _ = authed_client
        ids = seed()
        _trash_v2_and_pin_v1(ids)

        detail = client.get(f"/api/v1/bangumi/episodes/{ids['slot']}").json()

        assert {m["member_id"]: m["can_switch"] for m in detail["members"]}[ids["m_v2"]] is False


@pytest.mark.e2e
class TestSwapHistory:
    def _started(self, client):
        ids = seed()
        client.post(f"/api/v1/bangumi/episodes/{ids['slot']}/switch",
                    json={"member_id": ids["m_v2"], "slot_version": slot_row(ids["slot"]).version})
        return ids, swaps()[0].id

    def test_retry_only_a_failed_swap(self, authed_client, wake):
        client, _, _ = authed_client
        ids, swap_id = self._started(client)
        assert client.post(f"/api/v1/bangumi/version-swaps/{swap_id}/retry").status_code == 409
        with Session(sync_engine) as s:
            s.get(VersionSwap, swap_id).step = SwapStep.FAILED
            s.commit()

        resp = client.post(f"/api/v1/bangumi/version-swaps/{swap_id}/retry")

        assert resp.status_code == 202
        retried = swaps()[-1]
        assert resp.json()["data"]["swap_id"] == retried.id != swap_id
        assert (retried.to_member_id, retried.step) == (ids["m_v2"], SwapStep.REQUESTED)
        assert client.post("/api/v1/bangumi/version-swaps/999/retry").status_code == 404

    def test_cancel_only_while_requested_or_fetching(self, authed_client, wake):
        client, _, _ = authed_client
        _, swap_id = self._started(client)

        assert client.post(f"/api/v1/bangumi/version-swaps/{swap_id}/cancel").status_code == 200
        assert swaps()[0].step == SwapStep.CANCELLED
        assert client.post(f"/api/v1/bangumi/version-swaps/{swap_id}/cancel").status_code == 409

    def test_staged_swaps_cannot_be_cancelled(self, authed_client, wake):
        client, _, _ = authed_client
        _, swap_id = self._started(client)
        with Session(sync_engine) as s:
            s.get(VersionSwap, swap_id).step = SwapStep.STAGED
            s.commit()

        assert client.post(f"/api/v1/bangumi/version-swaps/{swap_id}/cancel").status_code == 409

    def test_list_swaps_with_filters(self, authed_client, wake):
        client, _, _ = authed_client
        ids, swap_id = self._started(client)

        body = client.get("/api/v1/bangumi/version-swaps?limit=5").json()
        [item] = body["swaps"]
        assert item["swap_id"] == swap_id and item["episode_label"] == "第 6 集"
        assert (item["from_label"], item["to_label"], item["rule"]) == ("初版 #1", "v2", "manual")
        assert item["bangumi_id"] == ids["bangumi"] and item["step"] == "requested"
        assert client.get("/api/v1/bangumi/version-swaps?trigger=auto_upgrade").json()["swaps"] == []
        assert len(client.get(f"/api/v1/bangumi/version-swaps?bangumi_id={ids['bangumi']}").json()["swaps"]) == 1
        assert client.get("/api/v1/bangumi/version-swaps?trigger=bogus").status_code == 422
        assert client.get("/api/v1/bangumi/version-swaps?limit=0").status_code == 422
        assert client.get("/api/v1/bangumi/version-swaps?bangumi_id=999").status_code == 404


@pytest.mark.e2e
class TestConflicts:
    def test_a_misread_episode_offers_no_choice_that_removes_a_file(self, authed_client):
        client, _, _ = authed_client
        ids = seed(held(HoldReason.MULTI_CANDIDATES, count=2))

        [conflict] = client.get("/api/v1/bangumi/version-conflicts").json()["conflicts"]

        assert conflict["reason"] == "multi_candidates" and conflict["slot_id"] == ids["slot"]
        assert conflict["actions"] == ["assign_episode", "dismiss", "reparse"]
        assert conflict["removes_files"] is False and len(conflict["held"]) == 2
        assert conflict["active"]["member_id"] == ids["m_v1"]

    def test_another_line_offers_keep_use_or_both(self, authed_client):
        client, _, _ = authed_client
        ids = seed(held(HoldReason.OTHER_GROUP, group="mikan:9|Other"))

        [conflict] = client.get(f"/api/v1/bangumi/version-conflicts?bangumi_id={ids['bangumi']}").json()["conflicts"]

        assert conflict["actions"] == ["keep_both", "keep_current", "use_this"]
        assert conflict["removes_files"] is True and conflict["held"][0]["group_name"] == "Other"

    def test_two_groups_under_one_rule_show_the_group_each_torrent_credits(self, authed_client):
        client, _, _ = authed_client
        seed(held(HoldReason.OTHER_GROUP, group="mikan:|LoliHouse|Group"))

        [conflict] = client.get("/api/v1/bangumi/version-conflicts").json()["conflicts"]

        assert conflict["active"]["group_name"] == "Group"
        assert conflict["held"][0]["group_name"] == "LoliHouse"

    def test_a_choice_the_reason_does_not_offer_is_422(self, authed_client):
        client, mock_dl, _ = authed_client
        ids = seed(held(HoldReason.MULTI_CANDIDATES, count=2))

        for action in ("keep_current", "use_this", "keep_both"):
            resp = client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve",
                               json={"action": action, "member_id": ids["held0"]})
            assert resp.status_code == 422 and resp.json()["error_type"] == "action_not_allowed"
        assert client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve",
                           json={"action": "explode"}).status_code == 422
        _no_file_touched(mock_dl)

    def test_dismiss_takes_the_held_versions_out_and_touches_no_file(self, authed_client):
        client, mock_dl, _ = authed_client
        ids = seed(held(HoldReason.MULTI_CANDIDATES, count=2))

        resp = client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve", json={"action": "dismiss"})

        assert resp.status_code == 200
        assert client.get("/api/v1/bangumi/version-conflicts").json()["conflicts"] == []
        _no_file_touched(mock_dl)

    def test_a_dismissed_conflict_does_not_come_back_as_a_rename_conflict(self, authed_client):
        """Review: dismissed releases came straight back to /rename-conflicts."""
        client, _, _ = authed_client
        ids = seed(held(HoldReason.MULTI_CANDIDATES, count=2))

        client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve", json={"action": "dismiss"})

        assert client.get("/api/v1/bangumi/rename-conflicts").json()["conflicts"] == []
        with Session(sync_engine) as s:
            assert s.get(Torrent, ids["held_t0"]).rename_status == RenameStatus.DONE

    def test_reparse_reads_an_offset_below_episode_one_as_no_episode(self, authed_client):
        """Review: the reparse preview read episode 7 with offset -7 as E00."""
        client, _, _ = authed_client
        ids = seed(held(HoldReason.TOKEN_MISMATCH))
        with Session(sync_engine) as s:
            s.get(Bangumi, ids["bangumi"]).offset = -7
            s.commit()

        resp = client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve", json={"action": "reparse"})

        [preview] = resp.json()["data"]["torrents"]
        assert preview["episode_key"] is None

    def test_reparse_hands_the_torrents_back_to_the_renamer(self, authed_client):
        client, _, _ = authed_client
        ids = seed(held(HoldReason.TOKEN_MISMATCH))

        resp = client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve", json={"action": "reparse"})

        assert resp.status_code == 200
        [preview] = resp.json()["data"]["torrents"]
        assert preview["torrent_id"] == ids["held_t0"] and preview["episode_key"] == "E07"
        with Session(sync_engine) as s:
            assert s.get(Torrent, ids["held_t0"]).rename_status == RenameStatus.PENDING
            assert s.get(SlotMember, ids["held0"]) is None

    def test_assign_episode_moves_it_to_an_empty_episode_through_a_swap(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed(held(HoldReason.PARSE_DISAGREE))
        url = f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve"

        assert client.post(url, json={"action": "assign_episode", "member_id": ids["held0"], "episode_key": "7"}).status_code == 422
        resp = client.post(url, json={"action": "assign_episode", "member_id": ids["held0"], "episode_key": "E07"})

        assert resp.status_code == 202
        [swap] = swaps()
        dest = slot_row(resp.json()["data"]["slot_id"])
        assert (dest.episode_key, dest.official_name) == ("E07", "Show S01E07")
        assert swap.slot_id == dest.id and swap.trigger == SwapTrigger.MANUAL_ASSIGN and swap.from_member_id is None
        wake.assert_called_once()

    def test_keep_both_clears_the_hold_and_keeps_every_file(self, authed_client):
        client, mock_dl, _ = authed_client
        ids = seed(held(HoldReason.OTHER_GROUP, group="mikan:9|Other"))

        resp = client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve",
                           json={"action": "keep_both", "member_id": ids["held0"]})

        assert resp.status_code == 200
        assert client.get("/api/v1/bangumi/version-conflicts").json()["conflicts"] == []
        _no_file_touched(mock_dl)

    def test_keep_both_on_a_newer_release_of_the_line_pins_the_current_one(self, authed_client):
        client, _, _ = authed_client
        ids = seed(held(HoldReason.PRE_EXISTING, token="06"))

        client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve",
                    json={"action": "keep_both", "member_id": ids["held0"]})

        assert slot_row(ids["slot"]).pinned_member_id == ids["m_v1"]

    def test_use_this_switches_and_pins(self, authed_client, wake):
        client, _, _ = authed_client
        ids = seed(held(HoldReason.OTHER_GROUP, group="mikan:9|Other"))

        resp = client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve",
                           json={"action": "use_this", "member_id": ids["held0"]})

        assert resp.status_code == 202
        [swap] = swaps()
        assert swap.to_member_id == ids["held0"] and swap.trigger == SwapTrigger.CONFLICT_RESOLVE
        assert slot_row(ids["slot"]).pinned_member_id == ids["held0"]

    def test_keep_current_retires_only_the_held_file_by_its_id(self, authed_client, deletes):
        client, mock_dl, _ = authed_client
        ids = seed(held(HoldReason.OTHER_GROUP, group="mikan:9|Other"))
        holds(mock_dl, "5" * 40, "[Other] Show - 06 [1080p].mp4")

        resp = client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve",
                           json={"action": "keep_current", "member_id": ids["held0"]})

        assert resp.status_code == 200 and resp.json()["data"]["removal"] == "done"
        [sent] = mock_dl.torrents_delete.call_args_list
        assert sent.args == ({"5" * 40: (f"{SEASON}/[Other] Show - 06 [1080p].mp4",)}, {"5" * 40: (SEASON,)})
        with Session(sync_engine) as s:
            member = s.get(SlotMember, ids["held0"])
            assert member.file_state == MemberFileState.TRASHED and member.hold_reason is None
            assert s.scalars(select(DownloaderRemoval)).all() == []

    def test_card_counts_the_episode_once_after_keep_current(self, authed_client, deletes):
        """Three releases of E06 (v1 active, v2, a held one retired by "keep
        current") make one episode on the card, downloaded through v1."""
        client, mock_dl, _ = authed_client
        ids = seed(held(HoldReason.OTHER_GROUP, group="mikan:9|Other"))
        holds(mock_dl, "5" * 40, "[Other] Show - 06 [1080p].mp4")
        assert client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve",
                           json={"action": "keep_current", "member_id": ids["held0"]}).status_code == 200
        mock_dl.get_hash_status_map.reset_mock()
        mock_dl.get_hash_status_map.return_value = {
            "1" * 40: "completed", "2" * 40: "completed", "5" * 40: "missing",
        }

        with Session(sync_engine) as s, s.begin():
            s.execute(update(Torrent).where(Torrent.hash == "1" * 40).values(renamed_at=T0))
        client.portal.call(cloud_status_job)
        [card] = client.get("/api/v1/bangumi/get/all").json()

        assert (card["torrent_count"], card["episode_count"], card["completed_count"]) == (3, 1, 1)
        [tracked] = mock_dl.get_hash_status_map.await_args.args
        assert [t.hash for t in tracked] == ["1" * 40]

    def test_a_delete_qbittorrent_does_not_confirm_is_said_and_stays_owed(self, authed_client, deletes):
        client, mock_dl, _ = authed_client
        ids = seed(held(HoldReason.OTHER_GROUP, group="mikan:9|Other"))
        holds(mock_dl, "5" * 40, "[Other] Show - 06 [1080p].mp4")
        mock_dl.torrents_delete.return_value = Deleted(held=frozenset({"5" * 40}))

        resp = client.post(f"/api/v1/bangumi/version-conflicts/{ids['slot']}/resolve",
                           json={"action": "keep_current", "member_id": ids["held0"]})

        assert resp.status_code == 200 and resp.json()["data"]["removal"] == "pending"
        assert "has not confirmed yet" in resp.json()["msg_en"]
        assert client.get("/api/v1/bangumi/version-conflicts").json()["conflicts"] == []
        shown = client.get(f"/api/v1/bangumi/episodes/{ids['slot']}").json()["members"]
        assert {m["member_id"] for m in shown if m["removing"]} == {ids["held0"]}
        with Session(sync_engine) as s:
            assert [r.info_hash for r in s.scalars(select(DownloaderRemoval))] == ["5" * 40]

    def test_rename_conflicts_list_only_the_conflicts_without_a_version(self, authed_client):
        client, _, _ = authed_client

        def plain_conflict(s, bangumi, slot, ids):
            torrent = Torrent(bangumi_id=bangumi.id, name="[Group] Batch", hash="9" * 40, url="u",
                              rename_status=RenameStatus.CONFLICT, rename_conflict_target="x.mp4")
            s.add(torrent)
            s.flush()
            ids["plain"] = torrent.id
            held(HoldReason.OTHER_GROUP, group="mikan:9|Other")(s, bangumi, slot, ids)

        ids = seed(plain_conflict)

        conflicts = client.get("/api/v1/bangumi/rename-conflicts").json()["conflicts"]

        assert [c["torrent_id"] for c in conflicts] == [ids["plain"]]

    def test_rename_conflicts_list_a_failed_rename_with_its_reason(self, authed_client):
        client, _, _ = authed_client

        def failed(s, bangumi, slot, ids):
            torrent = Torrent(bangumi_id=bangumi.id, name="[Group] Show - 11", hash="8" * 40, url="u",
                              rename_status=RenameStatus.ERROR, rename_error="no_media")
            s.add(torrent)
            s.flush()
            ids["failed"] = torrent.id

        ids = seed(failed)

        [row] = client.get("/api/v1/bangumi/rename-conflicts").json()["conflicts"]
        assert (row["torrent_id"], row["status"], row["error"]) == (ids["failed"], "error", "no_media")

        assert client.post(f"/api/v1/bangumi/rename-conflicts/{ids['failed']}/retry").status_code == 200
        assert client.get("/api/v1/bangumi/rename-conflicts").json()["conflicts"] == []


@pytest.mark.e2e
class TestVersionSettings:
    def test_read_and_write_the_four_fields(self, authed_client):
        client, _, _ = authed_client
        original = client.get("/api/v1/config/get").json()
        manage = original["bangumi_manage"]
        assert (manage["auto_upgrade_release"], manage["auto_upgrade_silent_repost"]) == (True, True)
        assert (manage["replaced_file_action"], manage["notify_version_conflict"]) == ("trash", True)
        try:
            changed = {**original, "bangumi_manage": {
                **manage, "auto_upgrade_silent_repost": False, "replaced_file_action": "delete",
            }}
            assert client.patch("/api/v1/config/update", json=changed).status_code == 200
            saved = client.get("/api/v1/config/get").json()["bangumi_manage"]
            assert (saved["auto_upgrade_silent_repost"], saved["replaced_file_action"]) == (False, "delete")

            bad = {**original, "bangumi_manage": {**manage, "replaced_file_action": "shred"}}
            assert client.patch("/api/v1/config/update", json=bad).status_code == 422

            legacy = {**original, "bangumi_manage": {
                k: v for k, v in manage.items()
                if k not in ("auto_upgrade_release", "auto_upgrade_silent_repost",
                             "replaced_file_action", "notify_version_conflict")
            }}
            assert client.patch("/api/v1/config/update", json=legacy).status_code == 200
            restored = client.get("/api/v1/config/get").json()["bangumi_manage"]
            assert restored["replaced_file_action"] == "trash" and restored["auto_upgrade_silent_repost"] is True
        finally:
            client.patch("/api/v1/config/update", json=original)
