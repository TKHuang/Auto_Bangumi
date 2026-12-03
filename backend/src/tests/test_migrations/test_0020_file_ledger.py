"""Migration 0020: the file ledger.

Runs through the project's own engine (no ``AB_ALEMBIC_DB_URL``), which
turns SQLite foreign keys on, over slots whose active, pinned and lineage
members and swaps point at members: a downgrade that rebuilt ``slot_member``
or ``episode_slot`` would fire ``ON DELETE`` on all of them.
"""
import hashlib
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from module.domain.models import Base
from module.domain.models.ledger import FROZEN_ADD_TRIGGER, FROZEN_COMP_TRIGGER

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent.parent
STAMP = "2026-12-01 00:00:00"
KEPT = ("bangumi", "rssitem", "series", "torrent", "episode_slot", "slot_member", "version_swap")
ADDED_COLUMNS = {"op_id", "file_ref", "binding", "edition_kind", "edition_label", "disposition"}
LEDGER_TABLES = {"torrent_manifest", "manifest_entry", "download_attempt", "ledger_op", "cloud_file",
                 "official_target", "ledger_step", "legacy_bind_candidate"}
LEDGER_INDEXES = {"uq_attempt_inbox_folder", "uq_attempt_task", "uq_attempt_live", "uq_attempt_relpath",
                  "uq_attempt_manifest", "uq_one_official_video", "uq_official_target_current",
                  "uq_official_target_reserved", "uq_member_file"}


def _alembic(cwd: Path, command: str, target: str) -> None:
    env = os.environ.copy()
    env.pop("AB_ALEMBIC_DB_URL", None)
    done = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), command, target],
        cwd=cwd, env=env, capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stderr[-2000:]


def _connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.execute("PRAGMA foreign_keys = ON")
    return db


def _insert(db: sqlite3.Connection, table: str, **values) -> int:
    for _, name, kind, notnull, default, pk in db.execute(f'pragma table_info("{table}")'):
        if name in values or pk or not notnull or default is not None:
            continue
        kind = kind.upper()
        if "INT" in kind or "BOOL" in kind:
            values[name] = 0
        elif "DATE" in kind or "TIME" in kind:
            values[name] = STAMP
        else:
            values[name] = f"{table}-{name}"
    columns = ", ".join(f'"{c}"' for c in values)
    marks = ", ".join("?" for _ in values)
    return db.execute(f'INSERT INTO "{table}" ({columns}) VALUES ({marks})', list(values.values())).lastrowid


def _seed(path: Path) -> dict[str, int]:
    with closing(_connect(path)) as db, db:
        series = _insert(db, "series", canonical_title="Show", normalized_title="show", season=1)
        rule = _insert(db, "bangumi", series_id=series)
        ids = {}
        for name, extra in (
            ("done", dict(hash="a" * 40, rename_status="done", pikpak_cloud_path="Bangumi/Show/Season 1")),
            ("pending", dict(hash="b" * 40)),
            ("excluded", dict(hash="c" * 40, state="excluded", downloaded=1)),
            ("no_hash", dict(hash=None)),
        ):
            ids[name] = _insert(db, "torrent", bangumi_id=rule, name=f"Show {name}", **extra)
        member = dict(title_key="show", group_key="g", shape="single", first_seen_at=STAMP)
        one = _insert(db, "episode_slot", series_id=series, season=1, episode_key="E01", official_name="Show S01E01")
        two = _insert(db, "episode_slot", series_id=series, season=1, episode_key="E02", official_name="Show S01E02")
        ids["active_known"] = _insert(db, "slot_member", slot_id=one, torrent_id=ids["done"], file_state="ready",
                                      cloud_file_id="cf-active", file_size=700, **member)
        ids["trashed"] = _insert(db, "slot_member", slot_id=one, torrent_id=ids["pending"], file_state="trashed",
                                 cloud_file_id="cf-trashed", file_path="b", **member)
        ids["held"] = _insert(db, "slot_member", slot_id=one, torrent_id=ids["pending"], hold_reason="other_group",
                              file_path="c", **member)
        ids["active_unknown"] = _insert(db, "slot_member", slot_id=two, torrent_id=ids["done"], file_state="ready",
                                        **member)
        ids["spare_known"] = _insert(db, "slot_member", slot_id=two, torrent_id=ids["pending"], file_state="ready",
                                     cloud_file_id="cf-spare", file_path="d", **member)
        db.execute("UPDATE episode_slot SET active_member_id = ?, pinned_member_id = ?, lineage_member_id = ?"
                   " WHERE id = ?", (ids["active_known"], ids["active_known"], ids["trashed"], one))
        db.execute("UPDATE episode_slot SET active_member_id = ?, lineage_member_id = ? WHERE id = ?",
                   (ids["active_unknown"], ids["spare_known"], two))
        _insert(db, "version_swap", slot_id=one, from_member_id=ids["trashed"], to_member_id=ids["active_known"],
                trigger="manual_switch", step="failed", retired_file_id="cf-trashed", error_code="name_taken")
        ids["slot_one"], ids["slot_two"] = one, two
        return ids


def _digest(path: Path) -> dict[str, tuple[int, str]]:
    """Every row of the tables that were there before, sorted, without the added columns."""
    with closing(sqlite3.connect(path)) as db:
        out = {}
        for table in KEPT:
            columns = [r[1] for r in db.execute(f"PRAGMA table_info({table})") if r[1] not in ADDED_COLUMNS]
            rows = db.execute(f"SELECT {', '.join(columns)} FROM {table} ORDER BY id").fetchall()
            out[table] = (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())
        return out


def _health(path: Path) -> tuple[list, list]:
    with closing(sqlite3.connect(path)) as db:
        return db.execute("PRAGMA foreign_key_check").fetchall(), db.execute("PRAGMA integrity_check").fetchall()


def _schema(path: Path) -> dict:
    with closing(sqlite3.connect(path)) as db:
        names = {(t, n) for t, n in db.execute("SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
        triggers = dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'ledger%'"))
        columns = {t: sorted(r[1] for r in db.execute(f"PRAGMA table_info({t})"))
                   for t in LEDGER_TABLES | {"slot_member", "episode_slot"}}
        return {"names": names, "triggers": triggers, "columns": columns}


@pytest.fixture
def migrated(tmp_path):
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", "0019_add_rename_error")
    ids = _seed(db)
    before = _digest(db)
    _alembic(tmp_path, "upgrade", "head")
    return tmp_path, db, ids, before


@pytest.mark.integration
def test_0020_records_old_rows_without_one_guess(migrated):
    _, db, ids, before = migrated
    assert _digest(db) == before
    with closing(sqlite3.connect(db)) as con:
        attempts = con.execute("SELECT torrent_id, info_hash, account_key, state, legacy_rename_status,"
                               " legacy_save_path FROM download_attempt ORDER BY torrent_id").fetchall()
        assert attempts == [(ids["done"], "a" * 40, "legacy", "legacy", "done", "Bangumi/Show/Season 1"),
                            (ids["pending"], "b" * 40, "legacy", "legacy", "pending", None)]
        files = con.execute("SELECT file_id, origin, kind, slot_id, placement, seen, attempt_id FROM cloud_file"
                            " ORDER BY file_id").fetchall()
        assert files == [
            ("cf-active", "legacy_known", "video", ids["slot_one"], "official", "not_visible", None),
            ("cf-spare", "legacy_known", "video", ids["slot_two"], "shelf", "not_visible", None),
            ("cf-trashed", "legacy_known", "video", ids["slot_one"], "trash", "trashed", None),
        ]
        members = dict((m, (cf, binding, disposition)) for m, cf, binding, disposition in con.execute(
            "SELECT m.id, c.file_id, m.binding, m.disposition FROM slot_member m"
            " LEFT JOIN cloud_file c ON c.id = m.file_ref"))
        assert members == {
            ids["active_known"]: ("cf-active", "verified", "kept"),
            ids["trashed"]: ("cf-trashed", "verified", "retired"),
            ids["held"]: (None, "unverified", "awaiting_owner"),
            ids["active_unknown"]: (None, "unverified", "kept"),
            ids["spare_known"]: ("cf-spare", "verified", "kept"),
        }
        assert con.execute("SELECT step, error_code FROM version_swap").fetchall() == [("failed", "name_taken")]
        assert con.execute("SELECT count(*) FROM ledger_op").fetchone() == (0,)
    assert _health(db) == ([], [("ok",)])


@pytest.mark.integration
def test_0020_round_trip_keeps_every_row_and_slot_link(migrated):
    cwd, db, _, before = migrated
    with closing(sqlite3.connect(db)) as con:
        links = con.execute("SELECT id, active_member_id, pinned_member_id, lineage_member_id FROM episode_slot").fetchall()
    _alembic(cwd, "downgrade", "0019_add_rename_error")
    assert _digest(db) == before
    assert _health(db) == ([], [("ok",)])
    after_down = _schema(db)
    assert not LEDGER_TABLES & {name for _, name in after_down["names"]}
    assert not ADDED_COLUMNS & {*after_down["columns"]["slot_member"], *after_down["columns"]["episode_slot"]}
    _alembic(cwd, "upgrade", "head")
    assert _digest(db) == before
    assert _health(db) == ([], [("ok",)])
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT id, active_member_id, pinned_member_id, lineage_member_id FROM episode_slot"
                           ).fetchall() == links
        assert con.execute("SELECT count(*) FROM cloud_file").fetchone() == (3,)


@pytest.mark.integration
def test_0020_makes_what_create_all_makes(tmp_path):
    (tmp_path / "data").mkdir()
    migrated = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", "head")
    created = tmp_path / "created.db"
    engine = create_engine(f"sqlite:///{created}")
    Base.metadata.create_all(engine)
    engine.dispose()
    got, want = _schema(migrated), _schema(created)
    assert got["triggers"] == want["triggers"] == {
        "ledger_step_frozen_add": FROZEN_ADD_TRIGGER, "ledger_step_frozen_comp": FROZEN_COMP_TRIGGER}
    assert got["columns"] == want["columns"]
    ledger_indexes = {name for kind, name in got["names"] if kind == "index"} & LEDGER_INDEXES
    assert ledger_indexes == LEDGER_INDEXES
    assert ledger_indexes <= {name for kind, name in want["names"] if kind == "index"}


def _raises(db: sqlite3.Connection, sql: str, params=(), match: str = "") -> str:
    with pytest.raises(sqlite3.IntegrityError) as caught:
        db.execute(sql, params)
    assert match in str(caught.value)
    return str(caught.value)


@pytest.mark.integration
def test_0020_database_guards(migrated):
    _, db, ids, _ = migrated
    slot = ids["slot_two"]
    with closing(_connect(db)) as con:
        add_file = ("INSERT INTO cloud_file(account_key, file_id, origin, kind, slot_id, placement)"
                    " VALUES ('a', ?, 'attempt', 'video', ?, ?)")
        _raises(con, add_file, ("no-slot", None, "official"), "CHECK constraint failed")
        con.execute(add_file, ("e02.mkv", slot, "official"))
        _raises(con, add_file, ("e02.mp4", slot, "official"), "UNIQUE constraint failed: cloud_file.slot_id")
        con.execute(add_file, ("e02-tv.mp4", slot, "shelf"))

        mine = con.execute("SELECT id FROM cloud_file WHERE file_id = 'e02.mkv'").fetchone()[0]
        stranger = con.execute("SELECT id FROM cloud_file WHERE file_id = 'e02-tv.mp4'").fetchone()[0]
        op = con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state)"
                         " VALUES ('a', 'replace', 'owner', 'planned')").lastrowid
        add_step = "INSERT INTO ledger_step(op_id, seq, file_ref, action, to_placement, compensates) VALUES (?, ?, ?, ?, ?, ?)"
        first = con.execute(add_step, (op, 1, mine, "move", "recovery", None)).lastrowid
        con.execute("UPDATE ledger_op SET state = 'running' WHERE id = ?", (op,))
        _raises(con, add_step, (op, 2, stranger, "trash", "trash", None), "frozen once an op leaves planned")
        _raises(con, add_step, (op, 2, stranger, "move", "official", first), "already-authorized")
        con.execute(add_step, (op, 2, mine, "move", "official", first))

        add_target = "INSERT INTO official_target(account_key, season_folder_id, stem_key, slot_id, state) VALUES (?, ?, ?, ?, ?)"
        con.execute(add_target, ("a", "season-1", "Show S01E02", slot, "current"))
        _raises(con, add_target, ("a", "season-1", "Show S01E02", ids["slot_one"], "reserved"), "UNIQUE")
        _raises(con, add_target, ("a", "season-9", "Other", slot, "current"), "UNIQUE")
        con.execute("UPDATE slot_member SET file_ref = ? WHERE id = ?", (stranger, ids["held"]))
        _raises(con, "UPDATE slot_member SET file_ref = ? WHERE id = ?", (stranger, ids["active_unknown"]),
                "UNIQUE constraint failed: slot_member.file_ref")
        _raises(con, "DELETE FROM cloud_file WHERE id = ?", (mine,), "FOREIGN KEY")
