"""Tests for migration 0015: fallback keys follow opencc 1.4.2."""
import os
import subprocess
from pathlib import Path

import pytest
import sqlalchemy as sa

from module.domain.text.normalize import normalize_title

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent.parent

# id: (mikan_bangumi_id, normalized_title saved by opencc 1.2.0, season, cour_part)
SAVED = {
    1: (None, "舖子", 1, None),
    2: (None, "擡头", 1, None),
    3: (None, "抬头", 1, None),
    4: (None, "擡头", 2, None),
    5: (None, "谿谷", 1, "part"),
    6: (None, "溪谷", 1, "part"),
    7: (None, "谿谷", 1, None),
    8: (9001, "擡头", 1, None),
    9: (None, "葬送的芙莉莲", 1, None),
    10: (None, "苏醒", 1, None),
}


def _run_alembic(command: str, target: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["uv", "run", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), command, target],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
    )


def _keys(db) -> dict:
    engine = sa.create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            rows = conn.execute(sa.text("SELECT id, normalized_title FROM series ORDER BY id"))
            return dict(rows.all())
    finally:
        engine.dispose()


@pytest.mark.integration
def test_0015_converts_keys_and_keeps_a_conflicting_one(tmp_path):
    db = tmp_path / "mig.db"
    env = os.environ.copy()
    env["AB_ALEMBIC_DB_URL"] = f"sqlite+aiosqlite:///{db}"
    assert _run_alembic("upgrade", "0014_add_episode_versions", env).returncode == 0

    engine = sa.create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            for series_id, (mikan_id, key, season, cour) in SAVED.items():
                conn.execute(
                    sa.text(
                        "INSERT INTO series (id, mikan_bangumi_id, canonical_title, "
                        "normalized_title, season, cour_part, root_path, default_offset, "
                        "pending_review) VALUES (:id, :mikan, 'T', :key, :season, :cour, "
                        "'/x', 0, 0)"
                    ),
                    {"id": series_id, "mikan": mikan_id, "key": key, "season": season, "cour": cour},
                )
    finally:
        engine.dispose()

    upgraded = _run_alembic("upgrade", "0015_opencc_normalized_title", env)
    assert upgraded.returncode == 0, upgraded.stderr
    after = _keys(db)

    assert after == {
        1: "铺子",
        2: "擡头",  # 抬头 is series 3's key (same season, no cour): kept
        3: "抬头",
        4: "抬头",  # season 2: no conflict
        5: "谿谷",  # 溪谷 is series 6's key (same season and cour): kept
        6: "溪谷",
        7: "溪谷",  # no cour: no conflict with series 6
        8: "抬头",  # Mikan series are outside the fallback index
        9: "葬送的芙莉莲",
        10: "苏醒",
    }
    assert "series 2 keeps normalized_title" in upgraded.stderr
    assert "series 5 keeps normalized_title" in upgraded.stderr
    assert "4 of 10 series changed, 2 kept on conflict" in upgraded.stderr
    assert normalize_title("舖子")[0] == after[1]

    downgraded = _run_alembic("downgrade", "0014_add_episode_versions", env)
    assert downgraded.returncode == 0, downgraded.stderr
    assert _keys(db) == after
    again = _run_alembic("upgrade", "0015_opencc_normalized_title", env)
    assert again.returncode == 0, again.stderr
    assert _keys(db) == after
