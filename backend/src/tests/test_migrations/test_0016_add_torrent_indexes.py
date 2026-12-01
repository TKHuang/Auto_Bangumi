"""Tests for migration 0016: indexes on torrent.bangumi_id/state and rss_id."""
import os
import subprocess
from pathlib import Path

import pytest
import sqlalchemy as sa

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent.parent
NEW_INDEXES = {"ix_torrent_bangumi_state", "ix_torrent_rss_id"}


def _run_alembic(command: str, target: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["uv", "run", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), command, target],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
    )


def _torrent_indexes(db) -> dict[str, list[str]]:
    engine = sa.create_engine(f"sqlite:///{db}")
    try:
        return {
            index["name"]: index["column_names"]
            for index in sa.inspect(engine).get_indexes("torrent")
        }
    finally:
        engine.dispose()


def _plan(db, sql: str) -> str:
    engine = sa.create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            return " ".join(row[-1] for row in conn.execute(sa.text("EXPLAIN QUERY PLAN " + sql)))
    finally:
        engine.dispose()


@pytest.mark.integration
def test_0016_adds_and_drops_the_torrent_indexes(tmp_path):
    db = tmp_path / "mig.db"
    env = os.environ.copy()
    env["AB_ALEMBIC_DB_URL"] = f"sqlite+aiosqlite:///{db}"
    assert _run_alembic("upgrade", "0015_opencc_normalized_title", env).returncode == 0
    before = _torrent_indexes(db)
    assert NEW_INDEXES.isdisjoint(before)

    upgraded = _run_alembic("upgrade", "0016_add_torrent_indexes", env)
    assert upgraded.returncode == 0, upgraded.stderr
    after = _torrent_indexes(db)
    assert after["ix_torrent_bangumi_state"] == ["bangumi_id", "state"]
    assert after["ix_torrent_rss_id"] == ["rss_id"]
    assert "ix_torrent_bangumi_state" in _plan(
        db, "SELECT * FROM torrent WHERE bangumi_id = 1 AND state != 'EXCLUDED'"
    )
    assert "ix_torrent_rss_id" in _plan(db, "SELECT * FROM torrent WHERE rss_id = 1")

    downgraded = _run_alembic("downgrade", "0015_opencc_normalized_title", env)
    assert downgraded.returncode == 0, downgraded.stderr
    assert _torrent_indexes(db) == before
    assert _run_alembic("upgrade", "head", env).returncode == 0
    assert NEW_INDEXES <= set(_torrent_indexes(db))
