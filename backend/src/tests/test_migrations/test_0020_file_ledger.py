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
from module.domain.models.ledger import LEDGER_TRIGGERS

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
        # (name, NOT NULL, primary key) of each ledger column; a rowid alias
        # (INTEGER PRIMARY KEY) is never NULL whatever it declares.
        nullability = {t: sorted((r[1], bool(r[3]) or (r[5] == 1 and r[2].upper() == "INTEGER"), r[5])
                                 for r in db.execute(f"PRAGMA table_info({t})"))
                       for t in LEDGER_TABLES}
        return {"names": names, "triggers": triggers, "columns": columns, "nullability": nullability}


@pytest.fixture
def migrated(tmp_path):
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", "0019_add_rename_error")
    ids = _seed(db)
    before = _digest(db)
    _alembic(tmp_path, "upgrade", "0020_file_ledger")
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
    assert after_down["triggers"] == {}
    _alembic(cwd, "upgrade", "0020_file_ledger")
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
    assert got["triggers"] == want["triggers"] == {sql.split()[2]: sql for sql in LEDGER_TRIGGERS}
    assert set(got["triggers"]) == {
        "ledger_step_frozen_add", "ledger_step_frozen_comp", "ledger_step_frozen_replace",
        "ledger_step_frozen_update_replace", "ledger_step_frozen_delete", "ledger_step_frozen_edit",
        "ledger_op_never_replanned", "ledger_op_frozen_delete", "ledger_op_frozen_replace",
        "ledger_op_frozen_update_replace", "ledger_slot_release", "ledger_member_release"}
    assert got["columns"] == want["columns"]
    assert got["nullability"] == want["nullability"]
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


# Regressions of the U1 reviews (2026-12-03).


def _version(path: Path) -> str:
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT version_num FROM alembic_version").fetchone()[0]


def _alembic_fails(cwd: Path, command: str, target: str) -> str:
    env = os.environ.copy()
    env.pop("AB_ALEMBIC_DB_URL", None)
    done = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), command, target],
        cwd=cwd, env=env, capture_output=True, text=True,
    )
    assert done.returncode != 0
    return done.stderr


@pytest.mark.integration
def test_0020_leaves_members_sharing_one_file_id_for_the_owner(tmp_path):
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", "0019_add_rename_error")
    ids = _seed(db)
    with closing(_connect(db)) as con, con:
        con.execute("UPDATE slot_member SET cloud_file_id = 'cf-active' WHERE id = ?", (ids["spare_known"],))
        con.execute("UPDATE slot_member SET cloud_file_id = '' WHERE id = ?", (ids["held"],))
    before = _digest(db)
    _alembic(tmp_path, "upgrade", "0020_file_ledger")
    assert _digest(db) == before and _health(db) == ([], [("ok",)])
    with closing(sqlite3.connect(db)) as con:
        assert [r[0] for r in con.execute("SELECT file_id FROM cloud_file ORDER BY file_id")] == ["cf-trashed"]
        members = dict((m, (cf, ref, binding)) for m, cf, ref, binding in con.execute(
            "SELECT id, cloud_file_id, file_ref, binding FROM slot_member"))
    assert members[ids["active_known"]] == ("cf-active", None, "unverified")
    assert members[ids["spare_known"]] == ("cf-active", None, "unverified")
    assert members[ids["held"]] == ("", None, "unverified")
    trashed = members[ids["trashed"]]
    assert trashed[0] == "cf-trashed" and trashed[1] is not None and trashed[2] == "verified"


@pytest.mark.integration
def test_0020_failing_halfway_leaves_0019_and_runs_again(tmp_path):
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", "0019_add_rename_error")
    _seed(db)
    before, schema_before = _digest(db), _schema(db)["names"]
    with closing(_connect(db)) as con, con:
        con.execute("CREATE TRIGGER block_backfill BEFORE UPDATE OF file_ref ON slot_member"
                    " BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
    assert "injected failure" in _alembic_fails(tmp_path, "upgrade", "0020_file_ledger")
    assert _version(db) == "0019_add_rename_error"
    assert _schema(db)["names"] - {("trigger", "block_backfill")} == schema_before
    assert _digest(db) == before
    with closing(_connect(db)) as con, con:
        con.execute("DROP TRIGGER block_backfill")
    _alembic(tmp_path, "upgrade", "0020_file_ledger")
    assert _version(db) == "0020_file_ledger" and _digest(db) == before
    assert _health(db) == ([], [("ok",)])


@pytest.mark.integration
def test_0020_keeps_deleting_torrents_and_series_as_before(migrated):
    _, db, ids, _ = migrated
    with closing(_connect(db)) as con, con:
        con.execute("DELETE FROM torrent WHERE bangumi_id IS NOT NULL")
        con.execute("DELETE FROM bangumi")
        con.execute("DELETE FROM series")
        assert con.execute("SELECT count(*), count(torrent_id) FROM download_attempt").fetchone() == (2, 0)
        assert con.execute("SELECT file_id, placement, slot_id FROM cloud_file ORDER BY file_id").fetchall() == [
            ("cf-active", "gone", None), ("cf-spare", "shelf", None), ("cf-trashed", "trash", None)]
    assert _health(db) == ([], [("ok",)])


@pytest.mark.integration
def test_0020_freezes_a_running_ops_steps(migrated):
    _, db, ids, _ = migrated
    with closing(_connect(db)) as con:
        files = [r[0] for r in con.execute("SELECT id FROM cloud_file ORDER BY id")]
        op = con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state)"
                         " VALUES ('legacy', 'switch', 'owner', 'planned')").lastrowid
        step = con.execute("INSERT INTO ledger_step(op_id, seq, file_ref, action, to_placement, target_slot_id)"
                           " VALUES (?, 1, ?, 'move', 'shelf', ?)", (op, files[0], ids["slot_one"])).lastrowid
        con.execute("UPDATE ledger_step SET to_name = 'edited while planned' WHERE id = ?", (step,))
        con.execute("UPDATE ledger_op SET state = 'running' WHERE id = ?", (op,))
        for column, value in (("file_ref", files[1]), ("to_placement", "trash"), ("to_name", "x"),
                              ("target_slot_id", ids["slot_two"]), ("required", 0)):
            _raises(con, f"UPDATE ledger_step SET {column} = ? WHERE id = ?", (value, step), "keeps its plan")
        con.execute("UPDATE ledger_step SET state = 'sent', detail = 'sent' WHERE id = ?", (step,))
        _raises(con, "UPDATE ledger_op SET state = 'planned' WHERE id = ?", (op,), "never goes back to planned")
        planned = con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state)"
                              " VALUES ('legacy', 'switch', 'owner', 'planned')").lastrowid
        _raises(con, "INSERT INTO ledger_step(op_id, seq, file_ref, action, to_placement) VALUES (?, 1, ?, 'move', 'nowhere')",
                (planned, files[0]), "CHECK constraint failed")
        _raises(con, "INSERT INTO torrent_manifest(info_hash, source, root_name, file_count, total_size)"
                " VALUES (NULL, 'torrent_file', 'r', 0, 0)", match="NOT NULL")
        con.rollback()


# Regressions of the second U1 review round (2026-12-03): a running op's
# steps can be neither deleted nor replaced, with or without recursive
# triggers, and a compensation names a step of its own op and file.


def _running_op(con: sqlite3.Connection, files: list[int], slot: int) -> tuple[int, int, int]:
    op = con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state)"
                     " VALUES ('legacy', 'switch', 'owner', 'planned')").lastrowid
    add = "INSERT INTO ledger_step(op_id, seq, file_ref, action, to_placement, target_slot_id) VALUES (?, ?, ?, ?, ?, ?)"
    first = con.execute(add, (op, 1, files[0], "move", "official", slot)).lastrowid
    second = con.execute(add, (op, 2, files[1], "move", "shelf", slot)).lastrowid
    con.execute("UPDATE ledger_op SET state = 'running' WHERE id = ?", (op,))
    return op, first, second


@pytest.mark.integration
@pytest.mark.parametrize("recursive", [0, 1])
def test_0020_never_deletes_or_replaces_a_running_ops_steps(migrated, recursive):
    _, db, ids, _ = migrated
    with closing(_connect(db)) as con:
        con.execute(f"PRAGMA recursive_triggers = {recursive}")
        files = [r[0] for r in con.execute("SELECT id FROM cloud_file ORDER BY id")]
        op, first, second = _running_op(con, files, ids["slot_one"])
        _raises(con, "DELETE FROM ledger_step WHERE id = ?", (first,), "never deleted")
        _raises(con, "DELETE FROM ledger_step WHERE op_id = ?", (op,), "never deleted")
        _raises(con, "DELETE FROM ledger_op WHERE id = ?", (op,), "never deleted")
        replace = ("INSERT OR REPLACE INTO ledger_step(id, op_id, seq, file_ref, action, to_placement, required,"
                   " compensates) VALUES (?, ?, ?, ?, 'trash', 'trash', 0, ?)")
        _raises(con, replace, (first, op, 1, files[0], first), "never replaced")
        _raises(con, replace, (None, op, 2, files[1], second), "never replaced")
        _raises(con, replace, (first, op, 9, files[0], None), "never replaced")
        assert con.execute("SELECT id, seq, file_ref, action, required FROM ledger_step WHERE op_id = ? ORDER BY seq",
                           (op,)).fetchall() == [(first, 1, files[0], "move", 1), (second, 2, files[1], "move", 1)]

        other, other_first, _ = _running_op(con, files, ids["slot_two"])
        add_comp = ("INSERT INTO ledger_step(op_id, seq, file_ref, action, to_placement, compensates)"
                    " VALUES (?, ?, ?, 'move', 'recovery', ?)")
        _raises(con, add_comp, (op, 3, files[0], other_first), "already-authorized")
        _raises(con, add_comp, (op, 3, files[1], first), "already-authorized")
        _raises(con, add_comp, (op, 3, files[0], 999_999), "already-authorized")
        con.execute(add_comp, (op, 3, files[0], first))

        planned = con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state)"
                              " VALUES ('legacy', 'switch', 'owner', 'planned')").lastrowid
        con.execute("INSERT INTO ledger_step(op_id, seq, file_ref, action, to_placement) VALUES (?, 1, ?, 'move', 'shelf')",
                    (planned, files[2]))
        con.execute("INSERT OR REPLACE INTO ledger_step(op_id, seq, file_ref, action, to_placement)"
                    " VALUES (?, 1, ?, 'move', 'recovery')", (planned, files[2]))
        con.execute("DELETE FROM ledger_op WHERE id = ?", (planned,))
        assert con.execute("SELECT count(*) FROM ledger_step WHERE op_id = ?", (planned,)).fetchone() == (0,)
        con.commit()
    _alembic(migrated[0], "downgrade", "0019_add_rename_error")
    assert _schema(db)["triggers"] == {} and _health(db) == ([], [("ok",)])


# Regressions of the third U1 review round (2026-12-03): with recursive
# triggers off, REPLACE onto a running op's id, or onto one of its steps'
# id or (op_id, seq), deletes nothing, and a running step keeps its id.


@pytest.mark.integration
@pytest.mark.parametrize("recursive", [0, 1])
def test_0020_never_replaces_a_running_op_or_its_steps_by_their_keys(migrated, recursive):
    _, db, ids, _ = migrated
    with closing(_connect(db)) as con:
        con.execute(f"PRAGMA recursive_triggers = {recursive}")
        files = [r[0] for r in con.execute("SELECT id FROM cloud_file ORDER BY id")]
        op, first, second = _running_op(con, files, ids["slot_one"])
        con.execute("UPDATE episode_slot SET op_id = ? WHERE id = ?", (op, ids["slot_one"]))
        planned = con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state)"
                              " VALUES ('legacy', 'switch', 'owner', 'planned')").lastrowid
        draft = con.execute("INSERT INTO ledger_step(op_id, seq, file_ref, action, to_placement)"
                            " VALUES (?, 1, ?, 'move', 'shelf')", (planned, files[2])).lastrowid
        steps = "SELECT id, op_id, seq, file_ref, action, state FROM ledger_step WHERE op_id = ? ORDER BY seq"
        kept = con.execute(steps, (op,)).fetchall()

        _raises(con, "INSERT OR REPLACE INTO ledger_op(id, account_key, kind, trigger, state)"
                " VALUES (?, 'legacy', 'switch', 'owner', 'planned')", (op,), "never replaced")
        _raises(con, "UPDATE OR REPLACE ledger_op SET id = ? WHERE id = ?", (op, planned), "never replaced")
        _raises(con, "UPDATE ledger_op SET id = 999999 WHERE id = ?", (op,), "never replaced")
        _raises(con, "UPDATE OR REPLACE ledger_step SET id = ? WHERE id = ?", (first, draft), "never replaced")
        _raises(con, "UPDATE OR REPLACE ledger_step SET op_id = ?, seq = 2 WHERE id = ?", (op, draft), "planned")
        _raises(con, "UPDATE OR REPLACE ledger_step SET seq = 1 WHERE id = ?", (second,), "planned")
        _raises(con, "UPDATE ledger_step SET id = 999999 WHERE id = ?", (first,), "keeps its plan")

        assert con.execute("SELECT state FROM ledger_op WHERE id = ?", (op,)).fetchone() == ("running",)
        assert con.execute(steps, (op,)).fetchall() == kept
        assert con.execute("SELECT op_id FROM episode_slot WHERE id = ?", (ids["slot_one"],)).fetchone() == (op,)

        con.execute("UPDATE ledger_step SET id = 999999 WHERE id = ?", (draft,))
        con.execute("UPDATE OR REPLACE ledger_step SET seq = 2 WHERE id = 999999")
        spare = con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state)"
                            " VALUES ('legacy', 'switch', 'owner', 'planned')").lastrowid
        con.execute("INSERT OR REPLACE INTO ledger_op(id, account_key, kind, trigger, state)"
                    " VALUES (?, 'legacy', 'purge', 'owner', 'planned')", (spare,))
        con.execute("UPDATE ledger_op SET id = 888888 WHERE id = ?", (spare,))
        assert con.execute("SELECT kind FROM ledger_op WHERE id = 888888").fetchone() == ("purge",)
        con.commit()
    _alembic(migrated[0], "downgrade", "0019_add_rename_error")
    assert _schema(db)["triggers"] == {} and _health(db) == ([], [("ok",)])
