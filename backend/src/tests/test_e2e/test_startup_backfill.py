"""The app fills the episode slots once after its migrations, before it serves."""

from unittest.mock import patch

import pytest

from module.repositories.episode_version import EpisodeVersionRepository


@pytest.fixture
def startup_backfill():
    calls = []

    async def fake(session, policy, rename_method):
        calls.append((await EpisodeVersionRepository(session).has_slots(), policy, rename_method))
        return None

    with patch("module.services.episode_backfill.backfill_on_first_start", side_effect=fake):
        yield calls


@pytest.fixture
def failing_backfill():
    with patch(
        "module.services.episode_backfill.backfill_on_first_start",
        side_effect=RuntimeError("boom"),
    ) as failing:
        yield failing


@pytest.mark.e2e
class TestStartupBackfill:
    def test_runs_once_after_migrations(self, startup_backfill, e2e_client):
        from module.conf import settings

        assert len(startup_backfill) == 1
        has_slots, policy, rename_method = startup_backfill[0]
        assert has_slots is False
        assert rename_method == settings.bangumi_manage.rename_method
        assert policy.retire_action == settings.bangumi_manage.replaced_file_action

    def test_a_failed_backfill_does_not_stop_the_app(self, failing_backfill, e2e_client):
        client, _ = e2e_client

        resp = client.post("/api/v1/auth/login", data={"username": "admin", "password": "adminadmin"})

        assert failing_backfill.await_count == 1
        assert resp.status_code == 200
