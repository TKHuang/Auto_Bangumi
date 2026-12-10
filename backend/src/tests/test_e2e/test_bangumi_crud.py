"""E2E tests for bangumi CRUD operations."""
import pytest

from tests.shown_helpers import delete_card, delete_cards, disable_card, disable_cards
from tests.test_e2e.conftest import (
    WILD_BOSS_RSS_URL,
    add_non_aggregate_rss,
    get_all_bangumi,
)


def _bangumi_to_update_payload(bangumi: dict) -> dict:
    """Convert a GET bangumi response to an update payload (BangumiUpdate fields)."""
    return {
        "rss_id": bangumi.get("rss_id"),
        "official_title": bangumi["official_title"],
        "year": bangumi.get("year"),
        "title_raw": bangumi["title_raw"],
        "season": bangumi["season"],
        "season_raw": bangumi.get("season_raw"),
        "group_name": bangumi.get("group_name", "Unknown"),
        "dpi": bangumi.get("dpi"),
        "source": bangumi.get("source"),
        "subtitle": bangumi.get("subtitle"),
        "eps_collect": bangumi.get("eps_collect", False),
        "offset": bangumi.get("offset", 0),
        "filter": bangumi.get("filter", ""),
        "rss_link": bangumi.get("rss_link", ""),
        "poster_link": bangumi.get("poster_link"),
        "added": bangumi.get("added", False),
        "rule_name": bangumi.get("rule_name"),
        "save_path": bangumi.get("save_path"),
        "deleted": bangumi.get("deleted", False),
        # The edit dialog sends the versions it loaded; a folder move, a
        # feed rebind or a ledger location edit needs them
        # (``services/shown.py``).
        "version": bangumi.get("version"),
        "series_version": bangumi.get("series_version"),
    }


# ---------------------------------------------------------------------------
# GET
# ---------------------------------------------------------------------------
@pytest.mark.e2e
class TestGetBangumi:
    """Tests for GET bangumi endpoints."""

    def test_get_all_empty(self, authed_client):
        """No bangumi exist initially — empty list."""
        client, mock_dl, token = authed_client
        resp = get_all_bangumi(client)
        assert resp.status_code == 200
        assert resp.json() == []

    def test_get_all_after_create(self, authed_client):
        """Adding a non-aggregate RSS auto-creates a bangumi."""
        client, mock_dl, token = authed_client
        rss_resp = add_non_aggregate_rss(client)
        assert rss_resp.status_code == 200

        resp = get_all_bangumi(client)
        assert resp.status_code == 200
        bangumis = resp.json()
        assert len(bangumis) >= 1
        # title_raw was dropped in migration 0008; verify the canonical
        # title (sourced from Series) is populated instead.
        assert any(b["official_title"] for b in bangumis)

    def test_get_by_id(self, authed_client):
        """GET /bangumi/get/{id} returns the correct bangumi."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumis = get_all_bangumi(client).json()
        assert len(bangumis) >= 1
        bangumi_id = bangumis[0]["id"]

        resp = client.get(f"/api/v1/bangumi/get/{bangumi_id}")
        assert resp.status_code == 200
        assert resp.json()["id"] == bangumi_id

    def test_get_nonexistent(self, authed_client):
        """GET /bangumi/get/999 returns 404."""
        client, mock_dl, token = authed_client
        resp = client.get("/api/v1/bangumi/get/999")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# UPDATE
# ---------------------------------------------------------------------------
@pytest.mark.e2e
class TestUpdateBangumi:
    """Tests for PATCH /bangumi/update/{id}."""

    def test_update_title(self, authed_client):
        """Changing official_title regenerates save_path."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumi = get_all_bangumi(client).json()[0]
        bangumi_id = bangumi["id"]
        old_save_path = bangumi.get("save_path")

        payload = _bangumi_to_update_payload(bangumi)
        payload["official_title"] = "New Title For Testing"

        resp = client.patch(f"/api/v1/bangumi/update/{bangumi_id}", json=payload)
        assert resp.status_code == 200

        updated = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert updated["official_title"] == "New Title For Testing"
        # save_path should have been regenerated
        assert updated["save_path"] != old_save_path

    def test_outer_spaces_in_a_title_move_nothing(self, authed_client):
        """" Show " and "Show" name one PikPak folder."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        bangumi = get_all_bangumi(client).json()[0]
        payload = _bangumi_to_update_payload(bangumi)
        payload["official_title"] = f"  {bangumi['official_title']}  "

        resp = client.patch(f"/api/v1/bangumi/update/{bangumi['id']}", json=payload)

        assert resp.status_code == 200
        mock_dl.move_torrent.assert_not_awaited()
        updated = client.get(f"/api/v1/bangumi/get/{bangumi['id']}").json()
        assert updated["save_path"] == bangumi["save_path"]

    @pytest.mark.parametrize("title", ["", "   "])
    def test_a_blank_title_is_refused(self, authed_client, title):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        bangumi = get_all_bangumi(client).json()[0]
        payload = _bangumi_to_update_payload(bangumi)
        payload["official_title"] = title

        resp = client.patch(f"/api/v1/bangumi/update/{bangumi['id']}", json=payload)

        assert resp.status_code == 422
        mock_dl.move_torrent.assert_not_awaited()
        assert client.get(f"/api/v1/bangumi/get/{bangumi['id']}").json()[
            "official_title"
        ] == bangumi["official_title"]

    def test_update_season(self, authed_client):
        """Changing season works."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumi = get_all_bangumi(client).json()[0]
        bangumi_id = bangumi["id"]

        payload = _bangumi_to_update_payload(bangumi)
        payload["season"] = 3

        resp = client.patch(f"/api/v1/bangumi/update/{bangumi_id}", json=payload)
        assert resp.status_code == 200

        updated = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert updated["season"] == 3

    def test_a_card_offset_starts_at_0_and_saves(self, authed_client):
        """The card is the one place the episode offset is edited."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        bangumi = get_all_bangumi(client).json()[0]
        assert bangumi["offset"] == 0

        payload = _bangumi_to_update_payload(bangumi)
        payload["offset"] = -12
        resp = client.patch(f"/api/v1/bangumi/update/{bangumi['id']}", json=payload)

        assert resp.status_code == 200, resp.text
        assert client.get(f"/api/v1/bangumi/get/{bangumi['id']}").json()["offset"] == -12

    def test_update_filter(self, authed_client):
        """Changing filter works."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumi = get_all_bangumi(client).json()[0]
        bangumi_id = bangumi["id"]

        payload = _bangumi_to_update_payload(bangumi)
        payload["filter"] = "1080p,HEVC"

        resp = client.patch(f"/api/v1/bangumi/update/{bangumi_id}", json=payload)
        assert resp.status_code == 200

        updated = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert updated["filter"] == "1080p,HEVC"

    def test_partial_patch_writes_only_the_fields_sent(self, authed_client):
        """Issue 13 item 7: unsent fields keep their stored value."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        before = get_all_bangumi(client).json()[0]
        bangumi_id = before["id"]
        mock_dl.move_torrent.reset_mock()

        resp = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}", json={"filter": "1080"}
        )
        assert resp.status_code == 200

        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert after["filter"] == "1080"
        unchanged = set(before) - {
            "filter", "torrent_count", "episode_count", "completed_count", "version",
        }
        assert {k: after[k] for k in unchanged} == {k: before[k] for k in unchanged}
        mock_dl.move_torrent.assert_not_awaited()

    def test_invalid_year_is_rejected_before_moving_files(self, authed_client):
        """Issue 13 item 8."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        before = get_all_bangumi(client).json()[0]
        bangumi_id = before["id"]
        mock_dl.move_torrent.reset_mock()
        payload = _bangumi_to_update_payload(before)
        payload["official_title"] = "Moved Title"
        payload["year"] = "2023年"

        resp = client.patch(f"/api/v1/bangumi/update/{bangumi_id}", json=payload)

        assert resp.status_code == 422
        assert resp.json()["detail"][0]["loc"] == ["body", "year"]
        mock_dl.move_torrent.assert_not_awaited()
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert (after["official_title"], after["save_path"]) == (
            before["official_title"], before["save_path"],
        )

    @pytest.mark.parametrize("cleared", ["", "  ", None])
    def test_clearing_the_year_stores_no_year(self, authed_client, cleared):
        """The WebUI year box sends "" when the user empties it."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        before = get_all_bangumi(client).json()[0]
        bangumi_id = before["id"]

        payload = _bangumi_to_update_payload(before)
        payload["year"] = "2023"
        assert client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}", json=payload
        ).status_code == 200
        payload = _bangumi_to_update_payload(
            client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        )
        payload["year"] = cleared

        resp = client.patch(f"/api/v1/bangumi/update/{bangumi_id}", json=payload)

        assert resp.status_code == 200, resp.text
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert after["year"] is None
        assert "2023" not in after["save_path"]

    def test_update_nonexistent(self, authed_client):
        """PATCH /bangumi/update/999 returns 404."""
        client, mock_dl, token = authed_client
        payload = {
            "rss_id": None,
            "official_title": "Ghost",
            "year": None,
            "title_raw": "ghost",
            "season": 1,
            "season_raw": None,
            "group_name": "Unknown",
            "dpi": None,
            "source": None,
            "subtitle": None,
            "eps_collect": False,
            "offset": 0,
            "filter": "",
            "rss_link": "",
            "poster_link": None,
            "added": False,
            "rule_name": None,
            "save_path": None,
            "deleted": False,
        }
        resp = client.patch("/api/v1/bangumi/update/999", json=payload)
        assert resp.status_code == 404


def _edit_from(loaded: dict, **changes) -> dict:
    """The body the WebUI sends: the row it loaded, with its versions."""
    payload = _bangumi_to_update_payload(loaded)
    payload["version"] = loaded["version"]
    payload["series_version"] = loaded["series_version"]
    payload.update(changes)
    return payload


@pytest.mark.e2e
class TestUpdateVersionConflict:
    """Issue 13 item 16: two tabs edit the same bangumi."""

    def test_second_edit_from_the_same_load_gets_409_and_the_first_survives(
        self, authed_client
    ):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]

        first = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json=_edit_from(loaded, filter="1080p"),
        )
        assert first.status_code == 200, first.text
        mock_dl.move_torrent.reset_mock()

        second = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json=_edit_from(loaded, official_title="Tab B Title", filter="HEVC"),
        )

        assert second.status_code == 409
        body = second.json()
        assert body["error_type"] == "version_conflict"
        assert "reload" in body["msg_en"].lower()
        assert body["msg_zh"]
        mock_dl.move_torrent.assert_not_awaited()
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert after["filter"] == "1080p"
        assert (after["official_title"], after["save_path"]) == (
            loaded["official_title"], loaded["save_path"],
        )

    def test_poster_only_edit_also_stops_a_stale_edit(self, authed_client):
        """The poster lives on Series, so only series_version catches it."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]

        first = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json=_edit_from(loaded, poster_link="posters/new.jpg"),
        )
        assert first.status_code == 200, first.text

        second = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json=_edit_from(loaded, filter="HEVC"),
        )

        assert second.status_code == 409
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert after["poster_link"] == "posters/new.jpg"
        assert after["filter"] == loaded["filter"]

    def test_edit_after_reload_succeeds(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]
        assert client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json=_edit_from(loaded, official_title="Renamed Once"),
        ).status_code == 200

        reloaded = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        resp = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json=_edit_from(reloaded, filter="HEVC"),
        )

        assert resp.status_code == 200, resp.text
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert (after["official_title"], after["filter"]) == ("Renamed Once", "HEVC")

    def test_edit_without_version_still_writes(self, authed_client):
        """Old tabs and other clients send no version: an edit that moves no
        files and rebinds no feed still writes, last write wins. (A folder
        move or a feed rebind without it is refused: ``test_wave3_round5``.)"""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]
        assert client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json=_edit_from(loaded, filter="1080p"),
        ).status_code == 200

        payload = _bangumi_to_update_payload(loaded)
        del payload["version"]
        payload["filter"] = "HEVC"
        resp = client.patch(f"/api/v1/bangumi/update/{bangumi_id}", json=payload)

        assert resp.status_code == 200, resp.text
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert after["filter"] == "HEVC"


def _add_second_subgroup(bangumi_id: int) -> int:
    """A second bangumi on the same Series, as another subtitle group."""
    from sqlalchemy.orm import Session

    from module.database.engine import sync_engine
    from module.domain.models.bangumi import Bangumi

    with Session(sync_engine) as session:
        first = session.get(Bangumi, bangumi_id)
        other = Bangumi(
            series_id=first.series_id, group_name="Group 2", mikan_subgroup_id=99999
        )
        session.add(other)
        session.commit()
        return other.id


@pytest.mark.e2e
class TestUpdateVersionRaces:
    """Issue 13 review of item 16: false 409s and lost writes around a save."""

    def test_saved_row_comes_back_so_the_next_save_is_not_stale(self, authed_client):
        """A: the tab saves again before its list reload finishes."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]

        first = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json=_edit_from(loaded, filter="first"),
        )
        assert first.status_code == 200, first.text
        body = first.json()
        assert body["msg_en"] and body["msg_zh"]
        saved = body["data"]
        assert saved == client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()

        second = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json=_edit_from(saved, filter="second"),
        )
        assert second.status_code == 200, second.text
        assert client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()["filter"] == "second"

    def test_subgroups_of_one_series_edit_their_own_filters(self, authed_client):
        """B: an unchanged series in the body is neither written nor checked."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        first = get_all_bangumi(client).json()[0]
        other_id = _add_second_subgroup(first["id"])
        other = client.get(f"/api/v1/bangumi/get/{other_id}").json()

        one = client.patch(
            f"/api/v1/bangumi/update/{first['id']}",
            json=_edit_from(first, filter="group-one"),
        )
        two = client.patch(
            f"/api/v1/bangumi/update/{other_id}",
            json=_edit_from(other, filter="group-two"),
        )

        assert (one.status_code, two.status_code) == (200, 200), two.text
        after_one = client.get(f"/api/v1/bangumi/get/{first['id']}").json()
        after_two = client.get(f"/api/v1/bangumi/get/{other_id}").json()
        assert (after_one["filter"], after_two["filter"]) == ("group-one", "group-two")
        assert after_two["series_version"] == other["series_version"]

    def test_subgroups_both_changing_the_shared_poster_still_conflict(
        self, authed_client
    ):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        first = get_all_bangumi(client).json()[0]
        other_id = _add_second_subgroup(first["id"])
        other = client.get(f"/api/v1/bangumi/get/{other_id}").json()

        one = client.patch(
            f"/api/v1/bangumi/update/{first['id']}",
            json=_edit_from(first, poster_link="posters/winner.jpg"),
        )
        two = client.patch(
            f"/api/v1/bangumi/update/{other_id}",
            json=_edit_from(other, poster_link="posters/loser.jpg"),
        )

        assert one.status_code == 200, one.text
        assert two.status_code == 409
        assert two.json()["error_type"] == "version_conflict"
        after = client.get(f"/api/v1/bangumi/get/{other_id}").json()
        assert after["poster_link"] == "posters/winner.jpg"

    def test_bulk_disable_stops_a_save_loaded_before_it(self, authed_client):
        """C: the bulk SQL UPDATE bumps version, so the stale save cannot
        re-enable the rule."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]

        disabled = disable_cards(client, [bangumi_id])
        assert disabled.status_code == 200, disabled.text
        resp = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json=_edit_from(loaded, filter="from-old-tab"),
        )

        assert resp.status_code == 409
        assert resp.json()["error_type"] == "version_conflict"
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert (after["deleted"], after["filter"]) == (True, loaded["filter"])

    @staticmethod
    def _save_during_poster_refresh(client, mock_dl, url, payload):
        """Send ``payload`` and land a poster refresh while its file move
        waits. Returns (save response, refresh response)."""
        import asyncio
        import time
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch

        from module.services.poster import PosterService

        entered, release = Event(), Event()

        async def slow_move(hashes, tracked, path):
            entered.set()
            assert await asyncio.to_thread(release.wait, 8)
            return list(hashes)

        mock_dl.move_torrent.side_effect = slow_move
        bangumi_id = url.rsplit("/", 1)[1]
        with ThreadPoolExecutor(2) as pool, patch.object(
            PosterService, "_fetch_mikan_poster", return_value="posters/refresh.jpg"
        ):
            pending = pool.submit(client.patch, url, json=payload)
            try:
                assert entered.wait(6)
                refreshing = pool.submit(client.post, f"/api/v1/bangumi/refresh/poster/{bangumi_id}")
                time.sleep(0.3)
                assert not refreshing.done(), "the poster write waits for the save in flight"
            finally:
                release.set()
            return pending.result(8), refreshing.result(8)

    def test_poster_refresh_during_a_slow_save_lands_after_it(self, authed_client):
        """One change at a time: the poster write waits for the save, which
        moves the files and saves everything; the poster lands after it."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]
        url = f"/api/v1/bangumi/update/{bangumi_id}"

        save, refresh = self._save_during_poster_refresh(
            client,
            mock_dl,
            url,
            _edit_from(
                loaded,
                official_title="Moved Title",
                poster_link="posters/slow.jpg",
                filter="slow",
            ),
        )

        assert refresh.status_code == 200, refresh.text
        assert save.status_code == 200, save.text
        mock_dl.move_torrent.assert_awaited_once()
        new_path = mock_dl.move_torrent.await_args.args[2]
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert after["poster_link"] == "posters/refresh.jpg"
        assert (after["official_title"], after["filter"]) == ("Moved Title", "slow")
        assert after["save_path"] == new_path
        from sqlalchemy import select
        from sqlalchemy.orm import Session

        from module.database.engine import sync_engine
        from module.domain.models.torrent import Torrent

        with Session(sync_engine) as session:
            paths = session.scalars(
                select(Torrent.pikpak_cloud_path).where(Torrent.bangumi_id == bangumi_id)
            ).all()
        assert paths and set(paths) == {new_path}

    def test_filter_save_keeps_a_poster_refresh_made_before_it(
        self, authed_client
    ):
        """D: a filter-only save has no file move to wait on and writes no
        series field, so a poster refresh that landed after the form loaded
        is kept."""
        from unittest.mock import patch

        from module.services.poster import PosterService

        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]
        with patch.object(
            PosterService, "_fetch_mikan_poster", return_value="posters/refresh.jpg"
        ):
            refresh = client.post(f"/api/v1/bangumi/refresh/poster/{bangumi_id}")
        mock_dl.reset_mock()

        save = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json={"filter": "slow", "version": loaded["version"]},
        )

        assert (refresh.status_code, save.status_code) == (200, 200), save.text
        assert mock_dl.move_torrent.await_count == 0
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert (after["poster_link"], after["filter"]) == ("posters/refresh.jpg", "slow")


def _torrent_paths(bangumi_id: int) -> set:
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from module.database.engine import sync_engine
    from module.domain.models.torrent import Torrent

    with Session(sync_engine) as session:
        return set(
            session.scalars(
                select(Torrent.pikpak_cloud_path).where(Torrent.bangumi_id == bangumi_id)
            ).all()
        )


@pytest.mark.e2e
class TestUpdateMoveFailure:
    """Issue 13 B2: a move that fails saves nothing, so the same save retries it."""

    def test_the_same_save_retries_a_failed_move(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]
        old_paths = _torrent_paths(bangumi_id)
        assert old_paths
        url = f"/api/v1/bangumi/update/{bangumi_id}"
        payload = _edit_from(loaded, official_title="Moved Title", filter="kept")

        mock_dl.move_torrent.reset_mock()
        mock_dl.move_torrent.side_effect = None
        mock_dl.move_torrent.return_value = None
        failed = client.patch(url, json=payload)

        assert failed.status_code == 502, failed.text
        assert loaded["save_path"] in failed.json()["msg_en"]
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert (after["official_title"], after["save_path"], after["filter"]) == (
            loaded["official_title"], loaded["save_path"], loaded["filter"],
        )
        assert _torrent_paths(bangumi_id) == old_paths

        async def move(hashes, tracked, path):
            return list(hashes)

        mock_dl.move_torrent.side_effect = move
        retried = client.patch(url, json=payload)

        assert retried.status_code == 200, retried.text
        assert mock_dl.move_torrent.await_count == 2
        new_path = mock_dl.move_torrent.await_args.args[2]
        assert new_path != loaded["save_path"]
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert (after["official_title"], after["save_path"], after["filter"]) == (
            "Moved Title", new_path, "kept",
        )
        assert _torrent_paths(bangumi_id) == {new_path}


@pytest.mark.e2e
class TestUpdateMoveKeepsNewFolder:
    """Live /verify 2026-11-26: a title change moved the files to the new
    folder, then the re-rename read the bangumi the session held before the
    save and moved them back to the old one."""

    def test_rename_after_a_title_change_keeps_the_new_folder(self, authed_client):
        from module.services.downloader.interface import TorrentInfo

        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]

        async def move(hashes, tracked, path):
            return list(hashes)

        async def info(tracked, status_filter=None, **kwargs):
            return [
                TorrentInfo(
                    hash=t.hash, name=t.hash, state="completed", progress=1.0,
                    save_path=t.save_path, size=1, files=[],
                )
                for t in tracked
            ]

        mock_dl.move_torrent.reset_mock()
        mock_dl.move_torrent.side_effect = move
        mock_dl.torrents_info.side_effect = info
        saved = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json=_edit_from(loaded, official_title="Moved Title"),
        )

        assert saved.status_code == 200, saved.text
        new_path = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()["save_path"]
        assert new_path != loaded["save_path"]
        assert [c.args[2] for c in mock_dl.move_torrent.await_args_list] == [new_path]
        assert _torrent_paths(bangumi_id) == {new_path}


@pytest.mark.e2e
class TestDisabledBangumiStaysListed:
    """Live /verify 2026-11-26: a disabled bangumi left /bangumi/get/all, so
    the WebUI could neither grey its card nor open Enable Rule for it."""

    def test_a_disabled_bangumi_stays_in_the_list_until_enabled(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        bangumi_id = get_all_bangumi(client).json()[0]["id"]

        assert disable_card(client, bangumi_id).status_code == 200
        listed = {b["id"]: b["deleted"] for b in get_all_bangumi(client).json()}
        assert listed == {bangumi_id: True}

        assert client.patch(f"/api/v1/bangumi/enable/{bangumi_id}").status_code == 200
        listed = {b["id"]: b["deleted"] for b in get_all_bangumi(client).json()}
        assert listed == {bangumi_id: False}


def _sql(query, params=()):
    import sqlite3
    from contextlib import closing

    from module.database.engine import DB_PATH

    with closing(sqlite3.connect(DB_PATH)) as db, db:
        return db.execute(query, params).fetchall()


def _add_second_bangumi(client, *, mikan_subgroup_id=99999):
    from module.database.engine import AsyncSessionLocal
    from module.domain.models.bangumi import Bangumi

    async def add():
        async with AsyncSessionLocal() as session:
            row = Bangumi(
                series_id=1, group_name="Other", rss_link="", rss_id=1,
                mikan_subgroup_id=mikan_subgroup_id, path_override="/second",
            )
            session.add(row)
            await session.commit()
            return row.id

    return client.portal.call(add)


def _add_done_torrent(client, bangumi_id: int, info_hash: str) -> None:
    from datetime import datetime

    from module.database.engine import AsyncSessionLocal
    from module.domain.models.torrent import Torrent

    async def add():
        async with AsyncSessionLocal() as session:
            session.add(Torrent(bangumi_id=bangumi_id, hash=info_hash, name="Other 01", url="u-other",
                                downloaded=True, renamed_at=datetime(2026, 1, 1)))
            await session.commit()

    client.portal.call(add)


@pytest.mark.e2e
class TestListedDisabledBangumiIsSafe:
    """Review of the disabled-bangumi listing (db193f9e): grey cards are now
    reachable, so every action on them has to be safe."""

    def test_a_merged_loser_is_not_listed_and_cannot_be_enabled(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loser_id = _add_second_bangumi(client)
        merge = client.post(
            "/api/v1/bangumi/merge", json={"winner_id": 1, "loser_id": loser_id}
        )
        assert merge.status_code == 200

        assert [b["id"] for b in get_all_bangumi(client).json()] == [1]
        assert client.patch(f"/api/v1/bangumi/enable/{loser_id}").status_code == 409
        assert _sql(
            "select deleted, active from bangumi where id=?", (loser_id,)
        ) == [(1, 0)]

    def test_an_undone_merge_loser_disabled_later_stays_listed_and_enables(
        self, authed_client
    ):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loser_id = _add_second_bangumi(client)
        assert client.post(
            "/api/v1/bangumi/merge", json={"winner_id": 1, "loser_id": loser_id}
        ).status_code == 200
        assert client.post("/api/v1/merge-history/1/undo").status_code == 200
        assert disable_card(client, loser_id).status_code == 200

        listed = {b["id"]: b["deleted"] for b in get_all_bangumi(client).json()}
        assert listed == {1: False, loser_id: True}
        assert client.patch(f"/api/v1/bangumi/enable/{loser_id}").status_code == 200
        assert _sql(
            "select deleted, active from bangumi where id=?", (loser_id,)
        ) == [(0, 1)]

    def test_enable_refuses_when_the_same_group_was_subscribed_again(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        [(subgroup,)] = _sql("select mikan_subgroup_id from bangumi where id=1")
        assert disable_card(client, 1).status_code == 200
        _add_second_bangumi(client, mikan_subgroup_id=subgroup)

        resp = client.patch("/api/v1/bangumi/enable/1")

        assert resp.status_code == 409
        body = resp.json()
        [(other,)] = _sql("select id from bangumi where id != 1 and deleted = 0")
        assert body["error_type"] == "show_taken"
        assert body["data"] == {"bangumi_id": other}
        assert f"#{other}" in body["msg_zh"] and f"#{other}" in body["msg_en"]
        assert _sql("select deleted from bangumi where id=1") == [(1,)]

    def test_batch_disable_with_files_keeps_files_of_an_already_disabled_rule(
        self, authed_client
    ):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        assert disable_card(client, 1).status_code == 200
        mock_dl.torrents_delete.reset_mock()

        resp = disable_cards(client, [1], file=True)

        assert resp.status_code == 200
        mock_dl.torrents_delete.assert_not_awaited()

    def test_disable_with_files_keeps_files_of_an_already_disabled_rule(
        self, authed_client
    ):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        assert disable_card(client, 1).status_code == 200
        mock_dl.torrents_delete.reset_mock()

        resp = disable_card(client, 1, file=True)

        assert resp.status_code == 200
        mock_dl.torrents_delete.assert_not_awaited()

    def test_disable_with_files_that_fails_leaves_the_rule_to_retry(
        self, authed_client
    ):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        assert _sql("select count(*) from torrent where bangumi_id=1")[0][0] > 0
        mock_dl.torrents_delete.side_effect = RuntimeError("too frequent")

        assert disable_card(client, 1, file=True).status_code >= 500

        assert _sql("select deleted from bangumi where id=1") == [(0,)]
        mock_dl.torrents_delete.side_effect = None
        mock_dl.torrents_delete.reset_mock()
        assert disable_card(client, 1, file=True).status_code == 200
        mock_dl.torrents_delete.assert_awaited_once()
        assert _sql("select deleted from bangumi where id=1") == [(1,)]

    def test_update_does_not_enable_or_disable_a_rule(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        [(subgroup,)] = _sql("select mikan_subgroup_id from bangumi where id=1")
        assert disable_card(client, 1).status_code == 200
        _add_second_bangumi(client, mikan_subgroup_id=subgroup)
        payload = _bangumi_to_update_payload(
            client.get("/api/v1/bangumi/get/1").json()
        )

        resp = client.patch(
            "/api/v1/bangumi/update/1", json={**payload, "deleted": False}
        )
        assert resp.status_code == 200
        assert _sql("select deleted from bangumi where id=1") == [(1,)]

        enabled = _bangumi_to_update_payload(client.get("/api/v1/bangumi/get/2").json())
        resp = client.patch("/api/v1/bangumi/update/2", json={**enabled, "deleted": True})
        assert resp.status_code == 200
        assert _sql("select deleted from bangumi where id=2") == [(0,)]

    def test_a_disabled_card_has_no_count_and_is_never_scanned(self, authed_client):
        from module.scheduler.jobs.cloud_status import cloud_status_job

        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        _sql("update torrent set downloaded = 1, renamed_at = '2026-01-01 00:00:00' where bangumi_id = 1")
        mock_dl.get_hash_status_map.reset_mock()
        client.portal.call(cloud_status_job)
        mock_dl.get_hash_status_map.assert_awaited_once()

        assert disable_card(client, 1).status_code == 200
        mock_dl.get_hash_status_map.reset_mock()
        client.portal.call(cloud_status_job)

        mock_dl.get_hash_status_map.assert_not_awaited()
        [card] = [b for b in client.get("/api/v1/bangumi/get/all").json() if b["id"] == 1]
        assert card["completed_count"] is None

    @pytest.mark.parametrize("other_card", [False, True], ids=["nothing-else-to-scan", "another-card-scanned"])
    def test_a_known_error_is_on_the_card_the_moment_it_is_enabled(self, authed_client, other_card):
        """The card exists to show PikPak errors at a glance. Disabled with
        its files, it is not scanned, and its known error stays: enabling it
        shows that error at once, with no scan in between and no downloader
        on /get/all. PikPak reports every task, so the other card's scan
        also answers the disabled card's hash, unresolved: that never clears
        the error (``.claude/skills/card-status``: ``DropUnscanned.cfg``)."""
        from module.scheduler.jobs.cloud_status import cloud_status_job

        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        _sql("update torrent set downloaded = 1, renamed_at = '2026-01-01 00:00:00' where bangumi_id = 1")
        if other_card:
            _add_done_torrent(client, _add_second_bangumi(client), "f" * 40)

        def card() -> tuple[int | None, int]:
            [shown] = [b for b in client.get("/api/v1/bangumi/get/all").json() if b["id"] == 1]
            return shown["completed_count"], shown["episode_count"]

        broken: list[str] = []

        async def first_scan(tracked, *_):
            broken.append(tracked[0].hash)
            return {t.hash: "error" if t.hash == broken[0] else "completed" for t in tracked}

        mock_dl.get_hash_status_map.side_effect = first_scan
        client.portal.call(cloud_status_job)
        _, episodes = card()
        assert card() == (episodes - 1, episodes)

        assert disable_card(client, 1).status_code == 200
        mock_dl.get_hash_status_map.reset_mock()

        async def later_scan(tracked, *_):
            return {**{t.hash: "completed" for t in tracked}, broken[0]: "completed"}

        mock_dl.get_hash_status_map.side_effect = later_scan
        client.portal.call(cloud_status_job)
        assert mock_dl.get_hash_status_map.await_count == (1 if other_card else 0)

        assert client.patch("/api/v1/bangumi/enable/1").status_code == 200
        mock_dl.reset_mock()
        assert card() == (episodes - 1, episodes)
        assert mock_dl.mock_calls == []


@pytest.mark.e2e
class TestUpdateVersionOnlyMovesOnChange:
    """Issue 13, second review of the optimistic save: a version moves only
    when its row changes, and the response carries the row as stored."""

    def test_disabling_a_disabled_rule_keeps_its_version(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        bangumi_id = get_all_bangumi(client).json()[0]["id"]
        assert disable_cards(client, [bangumi_id]).status_code == 200
        loaded = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()

        again = disable_cards(client, [bangumi_id])
        save = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}",
            json={"filter": "user", "version": loaded["version"]},
        )

        assert again.status_code == 200, again.text
        assert save.status_code == 200, save.text
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert (after["filter"], after["deleted"]) == ("user", True)

    def test_poster_only_save_leaves_the_rule_version(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        url = f"/api/v1/bangumi/update/{loaded['id']}"

        poster = client.patch(
            url,
            json={
                "poster_link": "posters/other.jpg",
                "version": loaded["version"],
                "series_version": loaded["series_version"],
            },
        )
        mid = client.get(f"/api/v1/bangumi/get/{loaded['id']}").json()
        filter_only = client.patch(
            url, json={"filter": "local", "version": loaded["version"]}
        )

        assert poster.status_code == 200, poster.text
        assert (mid["version"], mid["series_version"]) == (
            loaded["version"], loaded["series_version"] + 1,
        )
        assert filter_only.status_code == 200, filter_only.text
        after = client.get(f"/api/v1/bangumi/get/{loaded['id']}").json()
        assert (after["poster_link"], after["filter"]) == ("posters/other.jpg", "local")

    def test_filter_only_save_does_not_stop_a_poster_only_save(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        url = f"/api/v1/bangumi/update/{loaded['id']}"

        filter_only = client.patch(
            url, json={"filter": "local", "version": loaded["version"]}
        )
        poster = client.patch(
            url,
            json={
                "poster_link": "posters/other.jpg",
                "version": loaded["version"],
                "series_version": loaded["series_version"],
            },
        )

        assert (filter_only.status_code, poster.status_code) == (200, 200), poster.text
        after = client.get(f"/api/v1/bangumi/get/{loaded['id']}").json()
        assert (after["poster_link"], after["filter"]) == ("posters/other.jpg", "local")
        assert after["series_version"] == loaded["series_version"] + 1

    def test_unchanged_save_with_an_old_version_returns_the_stored_row(
        self, authed_client
    ):
        """Nothing in the body differs from the stored row, so nothing is
        lost: 200, nothing written, and data is the row as stored now."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        url = f"/api/v1/bangumi/update/{loaded['id']}"
        assert client.patch(url, json=_edit_from(loaded, filter="HEVC")).status_code == 200
        stored = client.get(f"/api/v1/bangumi/get/{loaded['id']}").json()

        resp = client.patch(url, json={**_edit_from(stored), "version": loaded["version"]})

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"] == stored
        assert client.get(f"/api/v1/bangumi/get/{loaded['id']}").json() == stored

    def test_stale_unchanged_save_calls_no_downloader(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        url = f"/api/v1/bangumi/update/{loaded['id']}"
        assert client.patch(url, json=_edit_from(loaded, filter="HEVC")).status_code == 200
        stored = client.get(f"/api/v1/bangumi/get/{loaded['id']}").json()
        mock_dl.reset_mock()

        save = client.patch(url, json=_edit_from(stored, version=0, series_version=0))

        assert save.status_code == 200, save.text
        assert mock_dl.move_torrent.await_count == 0
        assert save.json()["data"] == stored

    def test_first_full_form_poster_save_leaves_the_rule_version(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        url = f"/api/v1/bangumi/update/{loaded['id']}"
        mock_dl.reset_mock()

        save = client.patch(url, json=_edit_from(loaded, poster_link="posters/new.jpg"))

        assert save.status_code == 200, save.text
        after = client.get(f"/api/v1/bangumi/get/{loaded['id']}").json()
        assert after["version"] == loaded["version"]
        assert after["series_version"] == loaded["series_version"] + 1
        assert mock_dl.move_torrent.await_count == 0

    def test_stale_equal_form_of_a_new_rule_is_not_a_conflict(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        url = f"/api/v1/bangumi/update/{loaded['id']}"
        assert client.patch(
            url, json={"filter": "HEVC", "version": loaded["version"]}
        ).status_code == 200
        stored = client.get(f"/api/v1/bangumi/get/{loaded['id']}").json()

        save = client.patch(url, json=_edit_from(stored, version=loaded["version"]))

        assert save.status_code == 200, save.text

    @pytest.mark.parametrize("year", ["0", "-2024", "999999999999999999999999"])
    def test_a_year_out_of_range_is_refused_before_any_move(self, authed_client, year):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        mock_dl.reset_mock()

        save = client.patch(
            f"/api/v1/bangumi/update/{loaded['id']}", json=_edit_from(loaded, year=year)
        )

        assert save.status_code == 422, save.text
        assert mock_dl.move_torrent.await_count == 0

    def test_a_filter_edit_keeps_a_folder_picked_by_hand(self, authed_client):
        from sqlalchemy.orm import Session

        from module.database.engine import sync_engine
        from module.domain.models import Bangumi

        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        bangumi_id = get_all_bangumi(client).json()[0]["id"]
        with Session(sync_engine) as session:
            session.get(Bangumi, bangumi_id).path_override = "/mine/Show"
            session.commit()
        loaded = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        mock_dl.reset_mock()

        save = client.patch(
            f"/api/v1/bangumi/update/{bangumi_id}", json=_edit_from(loaded, filter="HEVC")
        )

        assert save.status_code == 200, save.text
        assert mock_dl.move_torrent.await_count == 0
        after = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert (after["save_path"], after["filter"]) == ("/mine/Show", "HEVC")

    def test_a_padded_year_names_the_same_folder(self, authed_client):
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        url = f"/api/v1/bangumi/update/{loaded['id']}"
        assert client.patch(url, json=_edit_from(loaded, year="2024")).status_code == 200
        stored = client.get(f"/api/v1/bangumi/get/{loaded['id']}").json()
        mock_dl.reset_mock()

        save = client.patch(url, json=_edit_from(stored, year=" 02024 "))

        assert save.status_code == 200, save.text
        assert mock_dl.move_torrent.await_count == 0
        assert client.get(f"/api/v1/bangumi/get/{loaded['id']}").json() == stored

    @staticmethod
    def _disable_during_a_save_move(client, mock_dl, delete_files: bool):
        """Start a title change whose file move waits, send a disable, and
        report whether the disable answered while the move still waited."""
        import asyncio
        import time
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]
        entered, release = Event(), Event()

        async def slow_move(hashes, tracked, path):
            entered.set()
            assert await asyncio.to_thread(release.wait, 8)
            return list(hashes)

        mock_dl.move_torrent.side_effect = slow_move
        file = "true" if delete_files else "false"
        with ThreadPoolExecutor(2) as pool:
            pending = pool.submit(
                client.patch,
                f"/api/v1/bangumi/update/{bangumi_id}",
                json=_edit_from(loaded, official_title="Moved Title"),
            )
            try:
                assert entered.wait(6)
                disabling = pool.submit(
                    client.request,
                    "DELETE",
                    f"/api/v1/bangumi/disable/{bangumi_id}?file={file}",
                    json={"shown": {"cards": {str(bangumi_id): loaded["version"]}}},
                )
                time.sleep(0.5)
                answered_during_move = disabling.done()
            finally:
                release.set()
            save = pending.result(8)
            disabled = disabling.result(8)
        stored = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        return answered_during_move, save, disabled, stored

    def test_a_disable_deleting_files_waits_for_a_save_move(self, authed_client):
        """It waits for the save, then finds the card moved since the page
        showed it: it deletes nothing and asks for a reload."""
        client, mock_dl, token = authed_client
        answered_during_move, save, disabled, stored = self._disable_during_a_save_move(
            client, mock_dl, delete_files=True
        )

        assert not answered_during_move
        assert save.status_code == 200, save.text
        assert disabled.status_code == 409
        assert disabled.json()["error_type"] == "stale_view"
        mock_dl.torrents_delete.assert_not_awaited()
        assert stored["deleted"] is False

    def test_a_disable_keeping_files_waits_for_a_save_move_too(self, authed_client):
        """One change at a time, whatever it touches: the disable runs after
        the save, which saved the row it read."""
        client, mock_dl, token = authed_client
        answered_during_move, save, disabled, stored = self._disable_during_a_save_move(
            client, mock_dl, delete_files=False
        )

        assert not answered_during_move
        assert (save.status_code, disabled.status_code) == (200, 200), save.text
        assert stored["deleted"] is True
        assert "Moved Title" in stored["save_path"]

    def test_every_change_waits_for_the_one_in_flight(self, authed_client):
        """A filter edit and a disable that keeps files wait while a refresh
        submit holds the change queue, then both go through."""
        import asyncio
        import time
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from module.concurrency.mutation import mutation

        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)
        loaded = get_all_bangumi(client).json()[0]
        bangumi_id = loaded["id"]
        held, release = Event(), Event()

        async def hold():
            async with mutation():
                held.set()
                await asyncio.to_thread(release.wait, 8)

        with ThreadPoolExecutor(3) as pool:
            holder = pool.submit(client.portal.call, hold)
            try:
                assert held.wait(6)
                save = pool.submit(
                    client.patch,
                    f"/api/v1/bangumi/update/{bangumi_id}",
                    json=_edit_from(loaded, filter="HEVC"),
                )
                time.sleep(0.3)
                assert not save.done()
            finally:
                release.set()
            holder.result(8)
            assert save.result(8).status_code == 200
        disabled = disable_card(client, bangumi_id)
        assert disabled.status_code == 200


# ---------------------------------------------------------------------------
# DELETE (hard)
# ---------------------------------------------------------------------------
@pytest.mark.e2e
class TestDeleteBangumi:
    """Tests for DELETE /bangumi/delete endpoints."""

    def test_hard_delete(self, authed_client):
        """DELETE /bangumi/delete/{id} removes the bangumi."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumis = get_all_bangumi(client).json()
        assert len(bangumis) >= 1
        bangumi_id = bangumis[0]["id"]

        resp = delete_card(client, bangumi_id)
        assert resp.status_code == 200

        # Verify it's gone
        resp = client.get(f"/api/v1/bangumi/get/{bangumi_id}")
        assert resp.status_code == 404

    def test_delete_with_files(self, authed_client):
        """DELETE with file=true calls downloader.torrents_delete."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumis = get_all_bangumi(client).json()
        bangumi_id = bangumis[0]["id"]

        resp = delete_card(client, bangumi_id, file=True)
        assert resp.status_code == 200

        # Verify bangumi is gone
        resp = client.get(f"/api/v1/bangumi/get/{bangumi_id}")
        assert resp.status_code == 404

    def test_delete_nonexistent(self, authed_client):
        """DELETE /bangumi/delete/999 returns 404."""
        client, mock_dl, token = authed_client
        resp = delete_card(client, 999)
        assert resp.status_code == 404

    def test_delete_many(self, authed_client):
        """DELETE /bangumi/delete with body of IDs removes multiple bangumi."""
        client, mock_dl, token = authed_client
        # Add two different RSS feeds to create two bangumi
        add_non_aggregate_rss(client, name="Wild Boss", url=WILD_BOSS_RSS_URL)

        bangumis = get_all_bangumi(client).json()
        ids = [b["id"] for b in bangumis]
        assert len(ids) >= 1

        resp = delete_cards(client, ids)
        assert resp.status_code == 200

        remaining = get_all_bangumi(client).json()
        assert len(remaining) == 0


# ---------------------------------------------------------------------------
# RESET ALL
# ---------------------------------------------------------------------------
@pytest.mark.e2e
class TestResetAll:
    """Tests for GET /bangumi/reset/all."""

    def test_reset_all_rules(self, authed_client):
        """Reset all removes every bangumi."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumis = get_all_bangumi(client).json()
        assert len(bangumis) >= 1

        resp = client.delete("/api/v1/bangumi/reset/all")
        assert resp.status_code == 200

        remaining = get_all_bangumi(client).json()
        assert len(remaining) == 0


# ---------------------------------------------------------------------------
# REFRESH POSTER
# ---------------------------------------------------------------------------
@pytest.mark.e2e
class TestRefreshPoster:
    """Tests for GET /bangumi/refresh/poster/all."""

    def test_refresh_poster_all(self, authed_client):
        """Refresh all posters succeeds (mikan_parser_with_rss is mocked via fixture)."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        resp = client.post("/api/v1/bangumi/refresh/poster/all")
        assert resp.status_code == 200
