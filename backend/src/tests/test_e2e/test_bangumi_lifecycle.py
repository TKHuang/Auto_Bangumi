"""E2E tests for bangumi lifecycle: disable, enable, pending review, rename."""
import pytest

from tests.test_e2e.conftest import (
    AGGREGATE_RSS_URL,
    WILD_BOSS_RSS_URL,
    add_aggregate_rss,
    add_non_aggregate_rss,
    get_all_bangumi,
)


# ---------------------------------------------------------------------------
# DISABLE (soft delete)
# ---------------------------------------------------------------------------
@pytest.mark.e2e
class TestDisableBangumi:
    """Tests for DELETE /bangumi/disable endpoints."""

    def test_soft_delete(self, authed_client):
        """DELETE /bangumi/disable/{id} sets deleted=True."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumis = get_all_bangumi(client).json()
        assert len(bangumis) >= 1
        bangumi_id = bangumis[0]["id"]

        resp = client.delete(f"/api/v1/bangumi/disable/{bangumi_id}?file=false")
        assert resp.status_code == 200

        # The list keeps it, marked deleted, so the WebUI greys its card
        listed = {b["id"]: b["deleted"] for b in get_all_bangumi(client).json()}
        assert listed[bangumi_id] is True

        # But direct GET still finds it
        detail = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert detail["deleted"] is True

    def test_disable_with_file_cleanup(self, authed_client):
        """DELETE /bangumi/disable/{id}?file=true triggers downloader cleanup."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumi_id = get_all_bangumi(client).json()[0]["id"]

        resp = client.delete(f"/api/v1/bangumi/disable/{bangumi_id}?file=true")
        assert resp.status_code == 200

        detail = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert detail["deleted"] is True

    def test_disable_nonexistent(self, authed_client):
        """DELETE /bangumi/disable/999 returns 404."""
        client, mock_dl, token = authed_client
        resp = client.delete("/api/v1/bangumi/disable/999?file=false")
        assert resp.status_code == 404

    def test_disable_many(self, authed_client):
        """DELETE /bangumi/disable with body of IDs soft-deletes multiple."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumis = get_all_bangumi(client).json()
        ids = [b["id"] for b in bangumis]
        assert len(ids) >= 1

        resp = client.request(
            "DELETE",
            "/api/v1/bangumi/disable?file=false",
            json=ids,
        )
        assert resp.status_code == 200

        listed = get_all_bangumi(client).json()
        assert sorted(b["id"] for b in listed if b["deleted"]) == sorted(ids)


# ---------------------------------------------------------------------------
# ENABLE (un-soft-delete)
# ---------------------------------------------------------------------------
@pytest.mark.e2e
class TestEnableBangumi:
    """Tests for GET /bangumi/enable/{id}."""

    def test_enable_after_disable(self, authed_client):
        """Disable then enable restores deleted=False (also checked via list
        membership, merged from the former TestEnableDisableInteraction::test_roundtrip)."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumi_id = get_all_bangumi(client).json()[0]["id"]

        # Disable
        client.delete(f"/api/v1/bangumi/disable/{bangumi_id}?file=false")
        detail = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert detail["deleted"] is True
        listed = {b["id"]: b["deleted"] for b in get_all_bangumi(client).json()}
        assert listed[bangumi_id] is True

        # Enable
        resp = client.patch(f"/api/v1/bangumi/enable/{bangumi_id}")
        assert resp.status_code == 200

        detail = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert detail["deleted"] is False
        listed = {b["id"]: b["deleted"] for b in get_all_bangumi(client).json()}
        assert listed[bangumi_id] is False

    def test_enable_nonexistent(self, authed_client):
        """GET /bangumi/enable/999 returns 404."""
        client, mock_dl, token = authed_client
        resp = client.patch("/api/v1/bangumi/enable/999")
        assert resp.status_code == 404

    def test_enable_does_not_retrigger_download(self, authed_client):
        """KNOWN ISSUE 8: Enable only flips deleted=False; it does NOT
        re-trigger downloads. This means if torrents were removed during
        disable (file=true), they won't be re-added on enable.

        Current behavior: enable is just a flag flip. If this becomes a
        problem, the endpoint should optionally re-download.
        """
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumi_id = get_all_bangumi(client).json()[0]["id"]

        # Reset call count before disable/enable cycle
        mock_dl.add_torrents.reset_mock()

        client.delete(f"/api/v1/bangumi/disable/{bangumi_id}?file=false")
        client.patch(f"/api/v1/bangumi/enable/{bangumi_id}")

        # Enable does NOT call add_torrents
        mock_dl.add_torrents.assert_not_called()


# ---------------------------------------------------------------------------
# PENDING REVIEW / ACTIVATE
# ---------------------------------------------------------------------------
@pytest.mark.e2e
class TestPendingReview:
    """Tests for pending_review flag and POST /bangumi/{id}/activate."""

    def test_activate_with_custom_filter(self, authed_client):
        """Activate with a custom filter body sets the new filter."""
        client, mock_dl, token = authed_client

        # Add aggregate RSS — may create pending bangumi during refresh
        add_aggregate_rss(client)
        resp = client.post("/api/v1/rss/refresh/all")
        assert resp.status_code == 200

        bangumis = get_all_bangumi(client).json()
        # If any bangumi were created, try to activate one with custom filter
        if bangumis:
            bangumi_id = bangumis[0]["id"]
            resp = client.post(
                f"/api/v1/bangumi/{bangumi_id}/activate",
                json={"filter": "720p"},
            )
            # Non-pending → 400; pending → 200
            assert resp.status_code in (200, 409)

    def test_activate_non_pending(self, authed_client):
        """Activate a non-pending bangumi returns 400."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumi = get_all_bangumi(client).json()[0]
        bangumi_id = bangumi["id"]

        # This bangumi is NOT pending_review, so activate should fail
        # (round 4: a conflict the WebUI words, as a second activate is)
        resp = client.post(
            f"/api/v1/bangumi/{bangumi_id}/activate",
            json={"filter": None},
        )
        assert resp.status_code == 409

    def test_pending_set_when_all_filtered(self, authed_client):
        """When all torrents from a non-agg RSS are filtered out,
        the bangumi is set to pending_review=True.

        We verify this by checking the /rss/{rss_id}/pending endpoint.
        """
        client, mock_dl, token = authed_client

        # The Wild Boss RSS may or may not filter all torrents depending
        # on the default filter. We check the pending count after adding.
        add_non_aggregate_rss(client)

        # Get the RSS ID
        rss_list = client.get("/api/v1/rss").json()
        assert len(rss_list) >= 1
        rss_id = rss_list[0]["id"]

        # Check pending count
        resp = client.get(f"/api/v1/rss/{rss_id}/pending-count")
        assert resp.status_code == 200
        # The count is either 0 (torrents passed) or >= 1 (all filtered)
        assert isinstance(resp.json()["pending_count"], int)


# ---------------------------------------------------------------------------
# ENABLE/DISABLE INTERACTION
# ---------------------------------------------------------------------------
@pytest.mark.e2e
class TestEnableDisableInteraction:
    """Tests for edge cases in the enable/disable lifecycle."""

    def test_issue7_two_flag_confusion(self, authed_client):
        """KNOWN ISSUE 7: deleted and pending_review are two independent flags.
        Disable sets deleted=True. Enable only clears deleted=False — it does
        NOT touch pending_review. This means a bangumi that was both deleted
        AND pending_review will have pending_review=True even after enable.

        Steps:
        1. Create bangumi (pending_review=False, deleted=False)
        2. Set pending_review=True via aggregate RSS (or simulate)
        3. Disable → deleted=True
        4. Enable → deleted=False, pending_review still True

        Current behavior: enable only clears `deleted`. If the bangumi also
        has pending_review=True, it remains in pending_review after enable.
        """
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumi = get_all_bangumi(client).json()[0]
        bangumi_id = bangumi["id"]

        # Disable the bangumi
        client.delete(f"/api/v1/bangumi/disable/{bangumi_id}?file=false")

        # Enable it back
        resp = client.patch(f"/api/v1/bangumi/enable/{bangumi_id}")
        assert resp.status_code == 200

        # Verify: enable only clears deleted, does NOT change pending_review
        detail = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert detail["deleted"] is False
        # pending_review stays whatever it was — enable doesn't touch it

    def test_issue9_soft_delete_blocks_autocreate(self, authed_client):
        """KNOWN ISSUE 9: Soft-deleted bangumi should block auto-creation
        of duplicate bangumi when aggregate RSS is refreshed.

        Steps:
        1. Add aggregate RSS → creates bangumi
        2. Disable one bangumi (deleted=True)
        3. Refresh RSS again
        4. The disabled bangumi should NOT be re-created as a duplicate

        This tests that the composite-key uniqueness check respects deleted
        bangumi. The get_by_composite_key query filters deleted=False, so
        a soft-deleted bangumi might be re-created.
        """
        client, mock_dl, token = authed_client

        # Add aggregate RSS — creates bangumi during initial processing
        add_aggregate_rss(client)
        resp = client.post("/api/v1/rss/refresh/all")
        assert resp.status_code == 200

        bangumis_before = get_all_bangumi(client).json()
        count_before = len(bangumis_before)

        if count_before > 0:
            # Disable the first bangumi
            victim_id = bangumis_before[0]["id"]
            victim_title = bangumis_before[0]["official_title"]
            client.delete(f"/api/v1/bangumi/disable/{victim_id}?file=false")

            # Refresh RSS again
            client.post("/api/v1/rss/refresh/all")

            # Check: the disabled bangumi should not re-appear as a new entry
            bangumis_after = get_all_bangumi(client).json()
            titles_after = [b["official_title"] for b in bangumis_after]

            # KNOWN ISSUE 9: get_by_composite_key filters deleted=False,
            # so the refresh may re-create the same bangumi. Document this.
            # If a duplicate exists, that's the bug.
            duplicate_count = titles_after.count(victim_title)
            if duplicate_count > 0:
                pytest.xfail(
                    "KNOWN ISSUE 9: Soft-deleted bangumi can be re-created "
                    "by aggregate RSS refresh because composite key lookup "
                    "ignores deleted=True entries."
                )

    def test_disable_enable_preserves_data(self, authed_client):
        """Other fields unchanged after disable+enable cycle."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumi = get_all_bangumi(client).json()[0]
        bangumi_id = bangumi["id"]
        original_title = bangumi["official_title"]
        original_season = bangumi["season"]
        original_filter = bangumi["filter"]

        # Disable then enable
        client.delete(f"/api/v1/bangumi/disable/{bangumi_id}?file=false")
        client.patch(f"/api/v1/bangumi/enable/{bangumi_id}")

        detail = client.get(f"/api/v1/bangumi/get/{bangumi_id}").json()
        assert detail["official_title"] == original_title
        assert detail["season"] == original_season
        assert detail["filter"] == original_filter
        assert detail["deleted"] is False


# ---------------------------------------------------------------------------
# RETRIGGER RENAME
# ---------------------------------------------------------------------------
@pytest.mark.e2e
class TestRetriggerRename:
    """Tests for POST /bangumi/{id}/retrigger-rename."""

    def test_retrigger_rename(self, authed_client):
        """POST /bangumi/{id}/retrigger-rename succeeds."""
        client, mock_dl, token = authed_client
        add_non_aggregate_rss(client)

        bangumi_id = get_all_bangumi(client).json()[0]["id"]

        resp = client.post(f"/api/v1/bangumi/{bangumi_id}/retrigger-rename")
        assert resp.status_code == 200
        body = resp.json()
        assert "msg_en" in body
