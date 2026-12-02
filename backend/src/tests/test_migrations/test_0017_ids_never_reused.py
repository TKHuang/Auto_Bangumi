"""Migration 0017: ids are never handed out twice (AUTOINCREMENT), every row,
index and reference kept, at the size a long-running install reaches."""
import os
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent.parent
TABLES = ("rssitem", "series", "bangumi", "torrent", "bangumi_merge_history")
KEPT = TABLES + ("pending_torrent_enrichment", "episode_slot", "slot_member")
NOW = "2026-12-01 00:00:00.000000"


def _alembic(command: str, target: str, db: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["AB_ALEMBIC_DB_URL"] = f"sqlite+aiosqlite:///{db}"
    done = subprocess.run(
        ["uv", "run", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), command, target],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return done


def _seed(db: Path, *, feeds=40, shows=2000, torrents_per_show=30, versions=True) -> None:
    """A large install: feeds, series, a card per show (some disabled), 30
    torrents each, merge history, pending items (they cascade with their
    feed) and version slots (they cascade with their series). The highest
    rows were deleted, as a user's deletes leave them."""
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO rssitem (id, name, url, enabled, aggregate, parser, created_at, updated_at, version)"
            " VALUES (?, ?, ?, 1, 0, 'mikan', ?, ?, 1)",
            [(i, f"feed{i}", f"https://mikanani.me/RSS/Bangumi?bangumiId={i}", NOW, NOW) for i in range(1, feeds + 1)],
        )
        con.executemany(
            "INSERT INTO series (id, mikan_bangumi_id, canonical_title, normalized_title, season, root_path,"
            " default_offset, pending_review, created_at, updated_at, version)"
            " VALUES (?, ?, ?, ?, 1, ?, 0, 0, ?, ?, 1)",
            [(i, i, f"Show {i}", f"show {i}", f"/b/Show {i}", NOW, NOW) for i in range(1, shows + 1)],
        )
        con.executemany(
            "INSERT INTO bangumi (id, series_id, rss_id, mikan_subgroup_id, group_name, eps_collect, offset,"
            " filter, rss_link, added, deleted, pending_review, created_at, updated_at, version)"
            " VALUES (?, ?, ?, ?, 'G', 0, 0, '', '', 1, ?, 0, ?, ?, 1)",
            [(i, i, (i % feeds) + 1, 583, int(i % 7 == 0), NOW, NOW) for i in range(1, shows + 1)],
        )
        rows = []
        for show in range(1, shows + 1):
            for ep in range(torrents_per_show):
                tid = (show - 1) * torrents_per_show + ep + 1
                rows.append((tid, show, (show % feeds) + 1, f"Show {show} - {ep + 1:02d}", f"u{tid}", f"{tid:040x}"))
        con.executemany(
            "INSERT INTO torrent (id, bangumi_id, rss_id, name, url, hash, downloaded, created_at, updated_at, version)"
            " VALUES (?, ?, ?, ?, ?, ?, 1, '2026-12-01', '2026-12-01', 1)",
            rows,
        )
        con.executemany(
            "INSERT INTO bangumi_merge_history (id, winner_bangumi_id, loser_bangumi_id, merged_at, merged_by,"
            " merge_reason, loser_snapshot, moved_torrent_ids, dropped_torrents) VALUES (?, ?, ?, ?, 'u', 'r', '{}', '[]', '[]')",
            [(i, i, i + 1, NOW) for i in range(1, 51)],
        )
        con.executemany(
            "INSERT INTO pending_torrent_enrichment (info_hash, raw_name, homepage, url, rss_id, first_seen_at, attempt_count)"
            " VALUES (?, 'x', 'h', 'u', ?, ?, 0)",
            [(f"p{i:039x}", (i % feeds) + 1, NOW) for i in range(300)],
        )
        if versions:
            con.executemany(
                "INSERT INTO episode_slot (id, series_id, season, episode_key, official_name, created_at, updated_at, version)"
                " VALUES (?, ?, 1, '01', ?, ?, ?, 1)",
                [(i, i, f"Show {i} S01E01", NOW, NOW) for i in range(1, shows + 1)],
            )
            con.executemany(
                "INSERT INTO slot_member (slot_id, torrent_id, title_key, group_key, shape, first_seen_at, created_at, updated_at, version)"
                " VALUES (?, ?, 't', 'g', 'single', ?, ?, ?, 1)",
                [(i, (i - 1) * torrents_per_show + 1, NOW, NOW, NOW) for i in range(1, shows + 1)],
            )
        top = shows * torrents_per_show
        con.execute("DELETE FROM torrent WHERE id > ?", (top - 100,))
        con.execute("DELETE FROM torrent WHERE bangumi_id = ?", (shows,))
        con.execute("DELETE FROM bangumi_merge_history WHERE winner_bangumi_id = ?", (shows,))
        if versions:
            con.execute("DELETE FROM slot_member WHERE slot_id = ?", (shows,))
            con.execute("DELETE FROM episode_slot WHERE id = ?", (shows,))
        con.execute("DELETE FROM bangumi WHERE id = ?", (shows,))


def _dump(db: Path) -> dict:
    with closing(sqlite3.connect(db)) as con:
        tables = {t: con.execute(f'SELECT * FROM "{t}" ORDER BY 1').fetchall() for t in KEPT}
        indexes = sorted(con.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
        ).fetchall())
        return {"tables": tables, "indexes": indexes}


def _schema(db: Path, table: str) -> str:
    with closing(sqlite3.connect(db)) as con:
        return con.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]


def _next_id_after_delete(db: Path) -> tuple[int, int]:
    """Add a card, delete it, add another: the two ids."""
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("PRAGMA foreign_keys=ON")
        add = ("INSERT INTO bangumi (series_id, group_name, eps_collect, offset, filter, rss_link, added, deleted,"
               " pending_review) VALUES (1, 'G', 0, 0, '', '', 1, 1, 0)")
        first = con.execute(add).lastrowid
        con.execute("DELETE FROM bangumi WHERE id = ?", (first,))
        second = con.execute(add).lastrowid
        con.execute("DELETE FROM bangumi WHERE id = ?", (second,))
        return first, second


def _foreign_key_problems(db: Path) -> list:
    with closing(sqlite3.connect(db)) as con:
        return con.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.integration
def test_0017_keeps_a_large_install_whole_and_never_reuses_an_id(tmp_path):
    db = tmp_path / "big.db"
    _alembic("upgrade", "0016_add_torrent_indexes", db)
    _seed(db)
    before = _dump(db)
    assert _next_id_after_delete(db)[0] == _next_id_after_delete(db)[0]

    started = time.monotonic()
    _alembic("upgrade", "0017_ids_never_reused", db)
    seconds = time.monotonic() - started
    print(f"\n[0017] {len(before['tables']['torrent'])} torrents, "
          f"{len(before['tables']['bangumi'])} cards: upgrade {seconds:.1f}s (alembic process included)")

    after = _dump(db)
    assert after == before
    for table in TABLES:
        assert "AUTOINCREMENT" in _schema(db, table).upper()
    assert _foreign_key_problems(db) == []
    first, second = _next_id_after_delete(db)
    assert second > first > 1999

    _alembic("downgrade", "0016_add_torrent_indexes", db)
    assert _dump(db) == before
    assert "AUTOINCREMENT" not in _schema(db, "bangumi").upper()
    assert _foreign_key_problems(db) == []
    first, second = _next_id_after_delete(db)
    assert first == second


@pytest.mark.integration
def test_0017_after_a_migration_that_wrote_in_the_same_run(tmp_path):
    """0013 writes (an UPDATE), so foreign keys cannot be turned off inside
    the run's transaction; 0017 ends it first and nothing cascades."""
    db = tmp_path / "old.db"
    _alembic("upgrade", "0012_add_rename_status", db)
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("INSERT INTO rssitem (id, name, url, enabled, aggregate, parser, last_status, created_at, updated_at, version)"
                    " VALUES (1, 'f', 'u', 1, 0, 'mikan', 'Recreating', ?, ?, 1)", (NOW, NOW))
        con.execute("INSERT INTO series (id, canonical_title, normalized_title, season, root_path, default_offset,"
                    " pending_review, created_at, updated_at, version) VALUES (1, 'S', 's', 1, '/S', 0, 0, ?, ?, 1)", (NOW, NOW))
        con.execute("INSERT INTO bangumi (id, series_id, rss_id, group_name, eps_collect, offset, filter, rss_link, added,"
                    " deleted, pending_review, created_at, updated_at, version) VALUES (5, 1, 1, 'G', 0, 0, '', '', 1, 0, 0, ?, ?, 1)",
                    (NOW, NOW))
        con.execute("INSERT INTO torrent (id, bangumi_id, rss_id, name, url, hash, downloaded, created_at, updated_at, version)"
                    " VALUES (9, 5, 1, 'n', 'u', ?, 1, ?, ?, 1)", ("a" * 40, NOW, NOW))
        con.execute("INSERT INTO pending_torrent_enrichment (info_hash, raw_name, homepage, url, rss_id, first_seen_at, attempt_count)"
                    " VALUES (?, 'x', 'h', 'u', 1, ?, 0)", ("b" * 40, NOW))

    _alembic("upgrade", "head", db)

    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT last_status FROM rssitem").fetchone()[0] != "Recreating"
        assert con.execute("SELECT count(*) FROM pending_torrent_enrichment").fetchone()[0] == 1
        assert con.execute("SELECT bangumi_id FROM torrent WHERE id = 9").fetchone()[0] == 5
    assert "AUTOINCREMENT" in _schema(db, "torrent").upper()
    assert _foreign_key_problems(db) == []


@pytest.mark.integration
def test_0017_on_an_empty_database(tmp_path):
    db = tmp_path / "fresh.db"
    _alembic("upgrade", "head", db)
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("INSERT INTO series (id, canonical_title, normalized_title, season, root_path, default_offset,"
                    " pending_review) VALUES (1, 'S', 's', 1, '/S', 0, 0)")
    for table in TABLES:
        assert "AUTOINCREMENT" in _schema(db, table).upper()
    first, second = _next_id_after_delete(db)
    assert second == first + 1
