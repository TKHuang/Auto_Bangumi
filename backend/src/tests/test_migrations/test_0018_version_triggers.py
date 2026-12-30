"""Migration 0018: a card, a feed or a series moves its version with every
change of a deciding column, the same triggers ``create_all`` makes."""
import sqlite3
from contextlib import closing
from pathlib import Path

from sqlalchemy import create_engine

from module.domain.models import Base
from module.domain.models.versioning import DECIDING_COLUMNS
from tests.test_migrations.test_0017_ids_never_reused import NOW, _alembic

#: Columns no change decides by: a write of one leaves the open pages current.
TIMESTAMPS = {"created_at", "updated_at"}
STATUS_COLUMNS = {
    "bangumi": TIMESTAMPS | {
        "id", "version", "dpi", "source", "subtitle", "eps_collect", "added", "rule_name",
        "global_filter_matches", "observed_groups", "read_owed",
    },
    "rssitem": TIMESTAMPS | {"id", "version", "name", "last_update", "last_status", "last_error"},
    "series": TIMESTAMPS | {
        "id", "version", "normalized_title", "cour_part", "poster_url", "default_filter",
        "default_offset", "pending_review",
    },
}


def test_every_column_either_decides_or_is_a_status():
    unsorted = [
        f"{table}.{column}"
        for table, deciding in DECIDING_COLUMNS.items()
        for column in Base.metadata.tables[table].columns.keys()
        if (column in deciding) == (column in STATUS_COLUMNS[table])
    ]
    assert not unsorted, (
        "A column that decides what a delete, rebuild or rebind does goes in "
        "DECIDING_COLUMNS (domain/models/versioning.py) with a new migration of the "
        "trigger; one only the refresh writes goes in STATUS_COLUMNS here, so a "
        "refresh does not make every page stale:\n" + "\n".join(unsorted)
    )


def _triggers(db: Path) -> dict[str, str]:
    with closing(sqlite3.connect(db)) as con:
        return dict(con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'").fetchall())


def _version_triggers(db: Path) -> dict[str, str]:
    return {name: sql for name, sql in _triggers(db).items() if name.endswith("_version_moves")}


def test_0018_makes_the_triggers_create_all_makes(tmp_path):
    migrated, created = tmp_path / "migrated.db", tmp_path / "created.db"
    _alembic("upgrade", "head", migrated)
    engine = create_engine(f"sqlite:///{created}")
    Base.metadata.create_all(engine)
    engine.dispose()

    assert set(_version_triggers(migrated)) == {f"{table}_version_moves" for table in DECIDING_COLUMNS}
    assert _version_triggers(migrated) == _version_triggers(created)


def test_0018_moves_a_version_once_per_change_and_never_for_status(tmp_path):
    db = tmp_path / "ab.db"
    _alembic("upgrade", "head", db)
    with closing(sqlite3.connect(db)) as con, con:
        con.execute(
            "INSERT INTO rssitem (id, name, url, enabled, aggregate, parser, created_at, updated_at, version)"
            " VALUES (1, 'f', 'https://a.invalid/rss', 1, 0, 'mikan', ?, ?, 1)", (NOW, NOW),
        )
        con.execute(
            "INSERT INTO series (id, canonical_title, normalized_title, season, root_path, default_offset,"
            " pending_review, created_at, updated_at, version) VALUES (1, 'S', 's', 1, '/b/S', 0, 0, ?, ?, 1)",
            (NOW, NOW),
        )
        con.execute(
            "INSERT INTO bangumi (id, series_id, rss_id, group_name, eps_collect, offset, filter, rss_link,"
            " added, deleted, pending_review, created_at, updated_at, version)"
            " VALUES (1, 1, 1, 'G', 0, 0, '', '', 0, 0, 0, ?, ?, 1)", (NOW, NOW),
        )

        def version(table: str) -> int:
            return con.execute(f"SELECT version FROM {table} WHERE id = 1").fetchone()[0]

        con.execute("UPDATE bangumi SET filter = 'x' WHERE id = 1")
        assert version("bangumi") == 2
        con.execute("UPDATE bangumi SET rss_id = NULL, version = version + 1 WHERE id = 1")
        assert version("bangumi") == 3
        con.execute("UPDATE bangumi SET added = 1, observed_groups = 'G' WHERE id = 1")
        assert version("bangumi") == 3

        con.execute("UPDATE rssitem SET url = 'https://b.invalid/rss' WHERE id = 1")
        con.execute("UPDATE rssitem SET last_status = 'ok', last_update = 'now' WHERE id = 1")
        assert version("rssitem") == 2

        con.execute("UPDATE series SET root_path = '/b/T' WHERE id = 1")
        con.execute("UPDATE series SET poster_url = 'p' WHERE id = 1")
        assert version("series") == 2


def test_0018_downgrade_removes_only_its_triggers(tmp_path):
    db = tmp_path / "ab.db"
    _alembic("upgrade", "0018_version_triggers", db)
    others = {name for name in _triggers(db) if not name.endswith("_version_moves")}
    _alembic("downgrade", "0017_ids_never_reused", db)
    assert set(_triggers(db)) == others
    _alembic("upgrade", "head", db)
    assert len(_version_triggers(db)) == len(DECIDING_COLUMNS)
