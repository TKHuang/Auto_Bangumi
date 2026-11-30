"""Migration 0014: episode slot tables, their constraints, and a clean downgrade."""
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent.parent
TABLES = {"episode_slot", "slot_member", "version_swap"}


def _run_alembic(command: str, target: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["uv", "run", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), command, target],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
    )


def _connect(db) -> sqlite3.Connection:
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _names(db, kind: str) -> set[str]:
    with _connect(db) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = ?", (kind,))}


def _seed(db) -> None:
    with _connect(db) as conn:
        conn.execute(
            "INSERT INTO series (id, canonical_title, normalized_title, season, root_path, default_offset, pending_review, version) "
            "VALUES (1, 'S', 's', 1, 'Bangumi/S', 0, 0, 1)"
        )
        conn.execute(
            "INSERT INTO bangumi (id, series_id, group_name, eps_collect, \"offset\", filter, rss_link, added, deleted, active, pending_review, global_filter_matches, version) "
            "VALUES (1, 1, 'G', 0, 0, '', '', 0, 0, 1, 0, '', 1)"
        )
        for torrent_id in (1, 2):
            conn.execute(
                "INSERT INTO torrent (id, bangumi_id, name, url, hash, state, downloaded, rename_status, version) "
                "VALUES (?, 1, 't', 'u', ?, 'pending', 1, 'done', 1)",
                (torrent_id, f"h{torrent_id}"),
            )


@pytest.mark.integration
def test_0014_creates_tables_and_downgrades_cleanly(tmp_path):
    db = tmp_path / "mig.db"
    env = os.environ.copy()
    env["AB_ALEMBIC_DB_URL"] = f"sqlite+aiosqlite:///{db}"
    assert _run_alembic("upgrade", "0013_clear_recreating_status", env).returncode == 0
    _seed(db)

    upgraded = _run_alembic("upgrade", "0014_add_episode_versions", env)
    assert upgraded.returncode == 0, upgraded.stderr
    assert TABLES <= _names(db, "table")
    assert {"uq_swap_inflight", "ix_slot_member_torrent"} <= _names(db, "index")

    with _connect(db) as conn:
        conn.execute("INSERT INTO episode_slot (id, series_id, season, episode_key, official_name) VALUES (1, 1, 1, 'E06', 'S S01E06')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO episode_slot (series_id, season, episode_key, official_name) VALUES (1, 1, 'E06', 'dup')")
        for member_id, torrent_id in ((1, 1), (2, 2)):
            conn.execute(
                "INSERT INTO slot_member (id, slot_id, torrent_id, title_key, group_key, shape, first_seen_at) "
                "VALUES (?, 1, ?, 'k', 'g', 'single', '2026-11-30')",
                (member_id, torrent_id),
            )
        conn.execute("UPDATE episode_slot SET active_member_id = 1, lineage_member_id = 1 WHERE id = 1")
        conn.execute("INSERT INTO version_swap (slot_id, to_member_id, \"trigger\", step) VALUES (1, 2, 'auto_upgrade', 'done')")
        conn.execute("INSERT INTO version_swap (slot_id, to_member_id, \"trigger\", step) VALUES (1, 2, 'manual_switch', 'fetching')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO version_swap (slot_id, to_member_id, \"trigger\", step) VALUES (1, 1, 'manual_switch', 'requested')")
        conn.execute("DELETE FROM slot_member WHERE id = 1")
        assert conn.execute("SELECT active_member_id, lineage_member_id FROM episode_slot").fetchone() == (None, None)
        conn.execute("DELETE FROM torrent WHERE id = 2")
        assert conn.execute("SELECT count(*) FROM slot_member").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM version_swap").fetchone() == (0,)

    downgraded = _run_alembic("downgrade", "0013_clear_recreating_status", env)
    assert downgraded.returncode == 0, downgraded.stderr
    assert not TABLES & _names(db, "table")
    with _connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM torrent").fetchone() == (1,)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    reupgraded = _run_alembic("upgrade", "head", env)
    assert reupgraded.returncode == 0, reupgraded.stderr
    assert TABLES <= _names(db, "table")
