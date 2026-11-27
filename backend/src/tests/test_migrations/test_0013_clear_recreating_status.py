"""Tests for migration 0013: a feed left "Recreating" by a restart recovers."""
import os
import subprocess
from pathlib import Path

import pytest
import sqlalchemy as sa

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent.parent


def _run_alembic(command: str, target: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["uv", "run", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), command, target],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
    )


def _statuses(db) -> dict:
    engine = sa.create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            rows = conn.execute(sa.text("SELECT id, last_status FROM rssitem ORDER BY id"))
            return dict(rows.all())
    finally:
        engine.dispose()


@pytest.mark.integration
def test_0013_clears_only_recreating(tmp_path):
    db = tmp_path / "mig.db"
    env = os.environ.copy()
    env["AB_ALEMBIC_DB_URL"] = f"sqlite+aiosqlite:///{db}"
    assert _run_alembic("upgrade", "0012_add_rename_status", env).returncode == 0

    engine = sa.create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            for rss_id, status in ((1, "Recreating"), (2, "Success"), (3, "Error")):
                conn.execute(
                    sa.text(
                        "INSERT INTO rssitem (id, name, url, enabled, aggregate, parser, last_status) "
                        "VALUES (:id, 'f', :url, 1, 0, 'mikan', :status)"
                    ),
                    {"id": rss_id, "url": f"https://example.com/{rss_id}", "status": status},
                )
    finally:
        engine.dispose()

    upgraded = _run_alembic("upgrade", "0013_clear_recreating_status", env)
    assert upgraded.returncode == 0, upgraded.stderr
    after_upgrade = _statuses(db)
    downgraded = _run_alembic("downgrade", "0012_add_rename_status", env)
    assert downgraded.returncode == 0, downgraded.stderr

    assert (after_upgrade, _statuses(db)) == (
        {1: None, 2: "Success", 3: "Error"},
        {1: None, 2: "Success", 3: "Error"},
    )
