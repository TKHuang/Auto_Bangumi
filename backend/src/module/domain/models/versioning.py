"""Every change of what a row decides moves its ``version``.

The WebUI sends back the versions it showed (``services/shown.py``), and
a change that would delete, rebuild or rebind rows runs only while they
are what the owner saw. That holds only when every write of a deciding
column moves the version, so the database moves it: a trigger per table
adds 1 when an UPDATE sets one of the columns below and the statement did
not move the version itself. Status columns the refresh writes on every
run (``last_update``, ``last_status``, a card's ``added``,
``observed_groups`` or ``read_owed``) do not move it, so a page stays current
across a refresh.

``create_all`` (tests, a new database) gets the triggers from here;
migration 0018 creates the same ones on an existing database
(``tests/test_migrations/test_0018_version_triggers.py`` compares them).
"""
from __future__ import annotations

from sqlalchemy import DDL, Table, event

#: table -> the columns whose change moves its version.
DECIDING_COLUMNS: dict[str, tuple[str, ...]] = {
    "bangumi": (
        "rss_id", "series_id", "mikan_subgroup_id", "group_name", "offset", "filter",
        "rss_link", "deleted", "pending_review", "active", "path_override", "mikan_bangumi_url",
    ),
    "rssitem": ("url", "enabled", "aggregate", "parser"),
    "series": ("mikan_bangumi_id", "canonical_title", "season", "year", "root_path"),
}


def trigger_name(table: str) -> str:
    return f"{table}_version_moves"


def trigger_sql(table: str) -> str:
    columns = ", ".join(f'"{column}"' for column in DECIDING_COLUMNS[table])
    return (
        f"CREATE TRIGGER {trigger_name(table)} "
        f"AFTER UPDATE OF {columns} ON {table} "
        f"WHEN NEW.version = OLD.version "
        f"BEGIN UPDATE {table} SET version = OLD.version + 1 WHERE id = NEW.id; END"
    )


def install(table: Table) -> None:
    """Create the trigger with ``table`` (``create_all``)."""
    event.listen(table, "after_create", DDL(trigger_sql(table.name)).execute_if(dialect="sqlite"))
