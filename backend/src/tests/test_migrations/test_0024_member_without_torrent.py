"""Migration 0024: ``slot_member.torrent_id`` may be NULL (a file the owner
kept over a duplicate, which no torrent brought). The rebuild runs through
the project's own engine, which turns foreign keys on: had it rebuilt the
table with them on, every slot would lose its active, pinned and lineage
member and every legacy audit its row. Up keeps every row of every table,
its indexes and its trigger; down deletes only the members with no torrent
(their official video let go) and puts the NOT NULL back."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from module.domain.models import Base
from tests.test_migrations.test_0020_file_ledger import (
    _alembic,
    _connect,
    _health,
    _insert,
    _seed,
)
from tests.test_migrations.test_0021_member_kept_current import _tables, _version

BEFORE = "0023_member_release"
HEAD = "0024_member_without_torrent"


def _digest(path: Path) -> dict[str, tuple[int, str]]:
    with closing(sqlite3.connect(path)) as db:
        out = {}
        for table in _tables(path):
            rows = db.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
            out[table] = (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())
        return out


def _not_null(path: Path) -> dict[str, bool]:
    with closing(sqlite3.connect(path)) as db:
        return {r[1]: bool(r[3]) for r in db.execute("PRAGMA table_info(slot_member)")}


def _extras(path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(path)) as db:
        return dict(db.execute("SELECT name, sql FROM sqlite_master WHERE tbl_name = 'slot_member'"
                               " AND type IN ('index', 'trigger') AND sql IS NOT NULL"))


def _seeded(tmp_path: Path) -> tuple[Path, dict[str, int]]:
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", "0019_add_rename_error")
    ids = _seed(db)
    _alembic(tmp_path, "upgrade", BEFORE)
    with closing(_connect(db)) as con, con:
        ids["audit"] = _insert(con, "legacy_bind_candidate", slot_member_id=ids["active_unknown"],
                               audit_state="missing")
    return db, ids


@pytest.mark.integration
def test_0024_up_keeps_every_row_link_index_and_trigger(tmp_path):
    db, ids = _seeded(tmp_path)
    before, extras = _digest(db), _extras(db)
    assert _not_null(db)["torrent_id"] is True
    assert set(extras) == {"ix_slot_member_torrent", "uq_member_file", "ledger_member_release"}

    _alembic(tmp_path, "upgrade", HEAD)

    assert _version(db) == HEAD
    assert _digest(db) == before
    assert _extras(db) == extras
    assert _health(db) == ([], [("ok",)])
    not_null = _not_null(db)
    assert not_null["torrent_id"] is False
    assert {k: v for k, v in not_null.items() if k != "torrent_id"} == {
        k: v for k, v in _not_null_of_0023(tmp_path).items() if k != "torrent_id"}
    with closing(_connect(db)) as con, con:
        assert con.execute("SELECT active_member_id, pinned_member_id FROM episode_slot WHERE id = ?",
                           (ids["slot_one"],)).fetchone() == (ids["active_known"], ids["active_known"])
        member = _insert(con, "slot_member", slot_id=ids["slot_two"], torrent_id=None, title_key="show",
                         group_key="", shape="single", first_seen_at="2026-12-09 00:00:00")
        assert con.execute("SELECT torrent_id FROM slot_member WHERE id = ?", (member,)).fetchone() == (None,)


def _not_null_of_0023(tmp_path: Path) -> dict[str, bool]:
    other = tmp_path / "other"
    (other / "data").mkdir(parents=True)
    _alembic(other, "upgrade", BEFORE)
    return _not_null(other / "data" / "bangumi.db")


@pytest.mark.integration
def test_0024_down_deletes_only_members_with_no_torrent_and_lets_go_of_their_video(tmp_path):
    db, ids = _seeded(tmp_path)
    _alembic(tmp_path, "upgrade", HEAD)
    with closing(_connect(db)) as con, con:
        slot = _insert(con, "episode_slot", series_id=1, season=1, episode_key="E03", official_name="Show S01E03")
        video = _insert(con, "cloud_file", account_key="pikpak:a", file_id="F-kept", origin="legacy_known",
                        kind="video", placement="official", slot_id=slot)
        member = _insert(con, "slot_member", slot_id=slot, torrent_id=None, title_key="show", group_key="",
                         shape="single", first_seen_at="2026-12-09 00:00:00", file_ref=video,
                         binding="verified", file_state="ready", cloud_file_id="F-kept")
        con.execute("UPDATE episode_slot SET active_member_id = ?, lineage_member_id = ? WHERE id = ?",
                    (member, member, slot))
    kept = _digest(db)

    _alembic(tmp_path, "downgrade", BEFORE)

    assert _version(db) == BEFORE and _not_null(db)["torrent_id"] is True
    assert _health(db) == ([], [("ok",)])
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT count(*) FROM slot_member WHERE id = ?", (member,)).fetchone() == (0,)
        assert con.execute("SELECT active_member_id, lineage_member_id FROM episode_slot WHERE id = ?",
                           (slot,)).fetchone() == (None, None)
        assert con.execute("SELECT placement, slot_id FROM cloud_file WHERE id = ?", (video,)).fetchone() == (
            "gone", None)
        assert con.execute("SELECT active_member_id FROM episode_slot WHERE id = ?",
                           (ids["slot_one"],)).fetchone() == (ids["active_known"],)
        assert con.execute("SELECT count(*) FROM legacy_bind_candidate").fetchone() == (1,)
    after = _digest(db)
    assert after["torrent"] == kept["torrent"] and after["version_swap"] == kept["version_swap"]

    _alembic(tmp_path, "upgrade", "head")
    assert _not_null(db)["torrent_id"] is False and _health(db) == ([], [("ok",)])


@pytest.mark.integration
def test_0024_makes_the_column_create_all_makes(tmp_path):
    (tmp_path / "data").mkdir()
    _alembic(tmp_path, "upgrade", "head")
    created = tmp_path / "created.db"
    engine = create_engine(f"sqlite:///{created}")
    Base.metadata.create_all(engine)
    engine.dispose()
    assert _not_null(tmp_path / "data" / "bangumi.db") == _not_null(created)
