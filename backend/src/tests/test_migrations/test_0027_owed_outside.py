"""Migration 0027: what a decision still owes outside is kept. Up changes no
row but a ``conflict`` nobody is asked about, a torrent the settle has to look
at and a folder cleanup that was given up, and freezes a step's scope with its
plan; down refuses while anything is owed, and otherwise puts 0026 back."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from tests.fake_qbittorrent import FakeClient
from tests.show_rig import LIBRARY, rig_on
from tests.test_migrations.test_0020_file_ledger import (
    BACKEND_DIR,
    _alembic,
    _alembic_fails,
    _connect,
    _health,
    _insert,
    _raises,
    _seed,
)
from tests.test_migrations.test_0021_member_kept_current import _tables, _version

BEFORE = "0026_jellyfin_titles"
HEAD = "0027_owed_outside"
ADDED = {"unwanted", "scope", "picked", "read_owed", "moving_to", "held"}
DROPPED = {"old_subtitles_retired"}


def _rows(path: Path, leave_out: set[str] = ADDED) -> dict[str, str]:
    with closing(sqlite3.connect(path)) as db:
        out = {}
        for table in _tables(path):
            columns = sorted(r[1] for r in db.execute(f'PRAGMA table_info("{table}")') if r[1] not in leave_out)
            rows = db.execute(f'SELECT {", ".join(columns)} FROM "{table}" ORDER BY rowid').fetchall()
            out[table] = hashlib.sha256(repr(rows).encode()).hexdigest()
        return out


def _triggers(path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(path)) as db:
        return dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"))


def _seeded(tmp_path: Path) -> tuple[Path, dict[str, int]]:
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", "0019_add_rename_error")
    ids = _seed(db)
    _alembic(tmp_path, "upgrade", BEFORE)
    with closing(_connect(db)) as con, con:
        ids["attempt"] = con.execute(
            "INSERT INTO download_attempt(torrent_id, info_hash, account_key, state)"
            " VALUES (?, ?, 'pikpak:a', 'downloading')", (ids["pending"], "b" * 40)).lastrowid
        ids["op"] = con.execute("INSERT INTO ledger_op(account_key, kind, trigger, state)"
                                " VALUES ('pikpak:a', 'purge', 'owner', 'planned')").lastrowid
        file = con.execute("SELECT id FROM cloud_file ORDER BY id").fetchone()[0]
        ids["step"] = con.execute("INSERT INTO ledger_step(op_id, seq, file_ref, action, to_placement)"
                                  " VALUES (?, 1, ?, 'trash', 'trash')", (ids["op"], file)).lastrowid
    return db, ids


@pytest.mark.integration
def test_0027_up_changes_no_row_and_down_puts_0026_back(tmp_path):
    db, _ = _seeded(tmp_path)
    before, triggers = _rows(db), _triggers(db)
    kept = _rows(db, ADDED | DROPPED)

    _alembic(tmp_path, "upgrade", HEAD)

    after = _rows(db)
    assert _version(db) == HEAD and _health(db) == ([], [("ok",)])
    assert {t: after[t] for t in kept if t != "alembic_version"} == {
        t: h for t, h in kept.items() if t != "alembic_version"}
    assert set(_triggers(db)) == set(triggers)
    with closing(_connect(db)) as con:
        assert con.execute("SELECT DISTINCT unwanted FROM download_attempt").fetchall() == [(0,)]
        assert con.execute("SELECT DISTINCT read_owed FROM bangumi").fetchall() == [(None,)]

    _alembic(tmp_path, "downgrade", BEFORE)

    assert _version(db) == BEFORE and _rows(db) == before and _triggers(db) == triggers


@pytest.mark.integration
def test_0027_lets_a_conflict_rest_that_nobody_is_asked_about(tmp_path):
    """Until 0027 a blocked release with a slot and no hold was on no page."""
    db, _ = _seeded(tmp_path)
    member = {"title_key": "show", "group_key": "g", "shape": "single"}
    with closing(_connect(db)) as con, con:
        show = _insert(con, "series", canonical_title="Else", normalized_title="else", season=1)
        card = _insert(con, "bangumi", series_id=show)

        def blocked(name: str, **columns) -> int:
            return _insert(con, "torrent", bangumi_id=card, name=name, hash=name * 40, rename_status="conflict",
                           **columns)

        torrents = {"d": blocked("d", rename_conflict_target="Else S01E01.mkv"),
                    "e": blocked("e", rename_conflict_target="Else S01E01.mkv"),
                    "f": blocked("f", rename_conflict_target="Else S01E01.mkv"),
                    "0": blocked("0", rename_error="not_held"),
                    "1": blocked("1", rename_conflict_target="Else S01E02.mkv")}
        slot = _insert(con, "episode_slot", series_id=show, season=1, episode_key="E01", official_name="Else S01E01")
        ids = {name: _insert(con, "slot_member", slot_id=slot, torrent_id=torrents[name], **member,
                             **({"hold_reason": "other_group"} if name == "e" else {})) for name in "def0"}
        con.execute("UPDATE episode_slot SET active_member_id = ? WHERE id = ?", (ids["f"], slot))
        waiting = _insert(con, "episode_slot", series_id=show, season=1, episode_key="E02",
                          official_name="Else S01E02")
        _insert(con, "slot_member", slot_id=waiting, torrent_id=torrents["1"], **member)

    def told() -> dict[str, tuple]:
        with closing(_connect(db)) as con:
            return {name: con.execute("SELECT rename_status, rename_conflict_target, rename_error FROM torrent"
                                      " WHERE id = ?", (row,)).fetchone() for name, row in torrents.items()}

    before = told()
    _alembic(tmp_path, "upgrade", HEAD)
    assert told() == before | {"d": ("standby", None, None)}

    _alembic(tmp_path, "downgrade", BEFORE)
    assert told() == before | {"d": ("pending", None, None)}


@pytest.mark.integration
@pytest.mark.parametrize("second, told", [
    ("in use there", "conflict"), ("no file in use there", "conflict"), ("another in use there", "standby")])
def test_0027_lets_no_release_stand_by_that_an_episode_may_still_need(tmp_path, second, told):
    """An older program left a release in two episodes. In one another release
    is in use; the other one says whether it stands by."""
    (tmp_path / "data").mkdir()
    _alembic(tmp_path, "upgrade", BEFORE)
    db = tmp_path / "data" / "bangumi.db"
    with closing(_connect(db)) as con, con:
        show = _insert(con, "series", canonical_title="Show", normalized_title="show", season=1)
        card = _insert(con, "bangumi", series_id=show)
        ours, theirs = (
            _insert(con, "torrent", bangumi_id=card, name=f"Show - 0{n}", hash=str(n) * 40, downloaded=1,
                    rename_status=status, rename_conflict_target=target, renamed_at=named)
            for n, status, target, named in (
                (1, "conflict", "Show S01E02.mkv", None), (2, "done", None, "2026-01-01 00:00:00")))
        for n, used in ((1, {"in use there": ours, "another in use there": theirs}.get(second)), (2, theirs)):
            slot = _insert(con, "episode_slot", series_id=show, season=1, episode_key=f"E0{n}",
                           official_name=f"Show S01E0{n}")
            members = {torrent: _insert(con, "slot_member", slot_id=slot, torrent_id=torrent, group_key="g",
                                        title_key="show", shape="single", file_path="", file_state="ready")
                       for torrent in (ours, theirs)}
            con.execute("UPDATE episode_slot SET active_member_id = ? WHERE id = ?", (members.get(used), slot))

    _alembic(tmp_path, "upgrade", HEAD)

    assert _health(db) == ([], [("ok",)])
    with closing(_connect(db)) as con:
        rows = dict(con.execute("SELECT id, rename_status || coalesce(' ' || rename_conflict_target, '')"
                                " FROM torrent").fetchall())
    assert rows == {ours: "conflict Show S01E02.mkv" if told == "conflict" else "standby", theirs: "done"}


def _with_a_release(tmp_path: Path, info_hash: str, status: str, version: str, *, named: bool = False,
                    other: str | None = None) -> tuple[Path, int]:
    """A database of 0026 with one release and its version, and what a card of
    another show says of the same torrent."""
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "bangumi.db"
    _alembic(tmp_path, "upgrade", BEFORE)

    def release(con, title: str, state: str, status: str, version: str | None, named: bool) -> int:
        show = _insert(con, "series", canonical_title=title, normalized_title=title.lower(), season=1,
                       root_path=f"{LIBRARY}/{title}")
        card = _insert(con, "bangumi", series_id=show, group_name="G", filter="", active=1)
        torrent = _insert(con, "torrent", bangumi_id=card, name="[Group] Show - 06 [1080P]", hash=info_hash, url="u",
                          downloaded=1, state=state, rename_status=status,
                          rename_conflict_target=f"{title} S01E06.mkv" if status == "conflict" else None,
                          renamed_at="2026-01-01 00:00:00" if named else None,
                          renamed_file_count=1 if named else None, pikpak_cloud_path=f"{LIBRARY}/{title}/Season 1")
        if version is not None:
            slot = _insert(con, "episode_slot", series_id=show, season=1, episode_key="E06",
                           official_name=f"{title} S01E06")
            _insert(con, "slot_member", slot_id=slot, torrent_id=torrent, group_key="group", title_key="show",
                    shape="single", file_path="", file_state=version)
        return torrent

    with closing(_connect(db)) as con, con:
        torrent = release(con, "Show", "pending", status, version, named)
        if other is not None:
            release(con, "Else", "excluded" if other == "left out" else "pending", "done",
                    {"has it": "ready", "deleted": "trashed"}.get(other), True)
    return db, torrent


@pytest.mark.integration
@pytest.mark.parametrize("status, version, named, other, told", [
    ("done", "ready", True, None, ("done", None)),
    ("done", "ready", False, None, ("pending", None)),
    ("done", "trashed", True, None, ("pending", None)),
    ("conflict", "trashed", False, None, ("pending", None)),
    ("pending", "trashed", False, None, ("pending", None)),
    ("done", "trashed", True, "has it", ("done", 0)),
    ("conflict", "trashed", False, "has it", ("done", 0)),
    ("done", "trashed", True, "left out", ("pending", None)),
    ("done", "trashed", True, "deleted", ("pending", None)),
])
def test_0027_has_the_settle_look_at_what_0026_cannot_tell(tmp_path, status, version, named, other, told):
    """0026 deleted releases and downloaded some of them again, and left on
    each what it had said before."""
    db, torrent = _with_a_release(tmp_path, "a" * 40, status, version, named=named, other=other)
    _alembic(tmp_path, "upgrade", HEAD)
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT rename_status, held, rename_conflict_target FROM torrent WHERE id = ?",
                           (torrent,)).fetchone() == (*told, None)


@pytest.mark.integration
@pytest.mark.parametrize("version", ["ready", "trashed"])
@pytest.mark.parametrize("other", [None, "left out"])
async def test_0027_names_what_was_downloaded_again_before_it(tmp_path, monkeypatch, version, other):
    client, folder = FakeClient("5.1.4"), f"{LIBRARY}/Show/Season 1"
    info_hash = client.serve("u", [("[Group] Show - 06 [1080P].mkv", b"1" * 1000)])
    client.hold("u", folder)
    db, torrent = _with_a_release(tmp_path, info_hash, "done", version, other=other)
    _alembic(tmp_path, "upgrade", HEAD)
    async with rig_on(create_async_engine(f"sqlite+aiosqlite:///{db}"), client, monkeypatch) as rig:
        for _ in range(4):
            await rig.tick()
        assert list(client.disk) == [f"{folder}/Show S01E06.mkv"]
        assert (await rig.torrent(torrent)).held


@pytest.mark.integration
def test_0027_takes_up_a_folder_whose_trash_was_given_up(tmp_path):
    db, _ = _seeded(tmp_path)
    again = {"kept:trash_not_taken": "pending:trash_not_taken",
             "trashed (old show folder kept:trash_not_taken)": "pending:show_folder"}
    noted = [*again, "kept:moved", "trashed", None]
    with closing(_connect(db)) as con, con:
        ops = [_insert(con, "ledger_op", account_key="a", kind="relocate", trigger="owner", state="committed",
                       relocation=json.dumps({"cleanup": cleanup, "empty_at": "2026-12-01", "title": "進撃"}))
               for cleanup in noted]
        ops.append(_insert(con, "ledger_op", account_key="a", kind="relocate", trigger="owner", state="committed",
                           relocation="not JSON"))

    _alembic(tmp_path, "upgrade", HEAD)

    with closing(_connect(db)) as con:
        now = [con.execute("SELECT relocation FROM ledger_op WHERE id = ?", (op,)).fetchone()[0] for op in ops]
    assert now.pop() == "not JSON"
    assert [json.loads(text) for text in now] == [
        {"cleanup": again.get(cleanup, cleanup), "empty_at": None if cleanup in again else "2026-12-01",
         "title": "進撃"} for cleanup in noted]


@pytest.mark.integration
def test_0027_leaves_no_half_when_it_fails(tmp_path):
    db, _ = _seeded(tmp_path)
    with closing(_connect(db)) as con, con:
        con.execute("CREATE TABLE mikan_command (id INTEGER)")
    before = _rows(db, set())

    assert "mikan_command" in _alembic_fails(tmp_path, "upgrade", HEAD)

    assert _version(db) == BEFORE and _rows(db, set()) == before


@pytest.mark.integration
def test_a_new_revision_would_add_and_drop_no_table_and_no_column(tmp_path):
    """Autogenerate offers to drop the table of a model ``alembic/env.py``
    does not import."""
    (tmp_path / "data").mkdir()
    _alembic(tmp_path, "upgrade", "head")
    env = {name: value for name, value in os.environ.items() if name != "AB_ALEMBIC_DB_URL"}

    compared = subprocess.run([sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "check"],
                              cwd=tmp_path, env=env, capture_output=True, text=True).stderr

    assert "alembic.autogenerate" in compared
    assert [line for line in compared.splitlines() if re.search(r"Detected (added|removed) (table|column)", line)] == []


@pytest.mark.integration
def test_0027_freezes_the_scope_of_a_step_with_its_plan(tmp_path):
    db, ids = _seeded(tmp_path)
    _alembic(tmp_path, "upgrade", HEAD)
    with closing(_connect(db)) as con:
        con.execute("UPDATE ledger_step SET scope = '{}' WHERE id = ?", (ids["step"],))
        con.execute("UPDATE ledger_op SET state = 'running' WHERE id = ?", (ids["op"],))
        _raises(con, "UPDATE ledger_step SET scope = NULL WHERE id = ?", (ids["step"],), "keeps its plan")
        con.execute("UPDATE ledger_step SET state = 'sent' WHERE id = ?", (ids["step"],))


@pytest.mark.integration
@pytest.mark.parametrize("owed, sql", [
    ("live unwanted downloads", "UPDATE download_attempt SET unwanted = 1, torrent_id = NULL"),
    ("unfinished ops with a frozen scope", "UPDATE ledger_step SET scope = '{}'"),
    ("qBittorrent removals", "INSERT INTO downloader_removal(info_hash, name, folders)"
                             " VALUES ('" + "a" * 40 + "', 'Show - 01', '[\"/lib/Show/Season 1\"]')"),
    ("qBittorrent removals", "INSERT INTO downloader_removal(info_hash, name, folders, files, left_at)"
                             " VALUES ('" + "a" * 40 + "', 'Show - 01', '[]', '[\"/lib/x.mkv\"]', '2026-12-30')"),
    ("Mikan commands", "INSERT INTO mikan_command(login_id, mikan_bangumi_id, wanted, local)"
                       " VALUES ('login', 3519, 'unsubscribed', '{}')"),
    ("first reads of a card's feed", "UPDATE bangumi SET read_owed = 'subscribed'"),
])
def test_0027_down_refuses_while_something_is_owed(tmp_path, owed, sql):
    db, _ = _seeded(tmp_path)
    _alembic(tmp_path, "upgrade", HEAD)
    with closing(_connect(db)) as con, con:
        con.execute(sql)
    kept = _rows(db)

    assert owed in _alembic_fails(tmp_path, "downgrade", BEFORE)

    assert _version(db) == HEAD and _rows(db) == kept


@pytest.mark.integration
@pytest.mark.parametrize("sql", [
    "INSERT INTO mikan_command(login_id, mikan_bangumi_id, wanted, local, state, sent_at)"
    " VALUES ('login', 3519, 'unsubscribed', '{}', 'over', '2026-12-30 12:00:00')",
    "INSERT INTO downloader_add(info_hash, may_arrive_until, several)"
    " VALUES ('" + "a" * 40 + "', '2026-12-30 12:00:00', 0)",
], ids=["a Mikan request of a choice that is over", "an add of a torrent nobody gave up"])
def test_0027_down_does_not_wait_for_what_nobody_owes(tmp_path, sql):
    db, _ = _seeded(tmp_path)
    _alembic(tmp_path, "upgrade", HEAD)
    with closing(_connect(db)) as con, con:
        con.execute(sql)

    _alembic(tmp_path, "downgrade", BEFORE)

    assert _version(db) == BEFORE
