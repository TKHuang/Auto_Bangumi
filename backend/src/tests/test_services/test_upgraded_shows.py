"""The upgrade of a show an older program (``e80e798c``) edited with
qBittorrent: it moved and named the files of the edited card at once, pinned
the new folder on that card, and left the slots with the old season and name.

Each test makes such a library on a database built by the migrations up to
0026, upgrades it with alembic, runs what the app runs at its start, and then
lets the rename job and new releases at it."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import AsyncExitStack, closing
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import main as program
from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.series import SeriesRepository
from module.services import version_center
from tests.show_rig import LIBRARY, NAME, Died, ShowRig, rig_on
from tests.test_migrations.test_0020_file_ledger import _alembic, _health, _insert

pytestmark = pytest.mark.integration

DONE = ("done", None, None)
V2 = "[Group] Show - 01v2 [1080P]"


# The old program


@pytest.fixture(scope="module")
def at_0026(tmp_path_factory) -> Path:
    folder = tmp_path_factory.mktemp("at_0026")
    (folder / "data").mkdir()
    _alembic(folder, "upgrade", "0026_jellyfin_titles")
    return folder / "data" / "bangumi.db"


async def edited_by_the_old_program(rig: ShowRig, card: int, *, title: str | None = None,
                                    season: int | None = None) -> str:
    """The save of a new title or season; the folder it pinned."""
    row = await rig.card(card)
    new_title, new_season = title or row.title, season or row.season
    old, new = (f"{t} S{s:02d}E" for t, s in ((row.title, row.season), (new_title, new_season)))
    folder = f"{LIBRARY}/{new_title}/Season {new_season}"
    async with rig.maker() as s:
        await s.execute(update(Series).where(Series.id == row.series_id)
                        .values(canonical_title=new_title, season=new_season))
        await s.execute(update(Bangumi).where(Bangumi.id == card).values(path_override=folder))
        await s.commit()
        hashes = list(await s.scalars(Torrent.__table__.select().with_only_columns(Torrent.hash)
                                      .where(Torrent.bangumi_id == card)))
    rig.client.torrents_set_location(folder, hashes)
    for info_hash in hashes:
        for name in list(rig.client.torrents[info_hash].names):
            rig.client.torrents_rename_file(info_hash, name, name.replace(old, new))
    rig.client.settle()
    return folder


def copied(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(source)) as there, closing(sqlite3.connect(target)) as here:
        there.backup(here)


def carried_over(now: Path, old: Path) -> None:
    """The rows of ``now`` in ``old``, a database of 0026."""
    with closing(sqlite3.connect(old)) as db:
        db.execute("ATTACH ? AS now", (str(now),))

        def columns(schema: str, table: str) -> list[str]:
            return [row[1] for row in db.execute(f'PRAGMA {schema}.table_info("{table}")')]

        with db:
            for (table,) in db.execute("SELECT name FROM now.sqlite_master WHERE type = 'table'"
                                       " AND name NOT LIKE 'sqlite_%'").fetchall():
                both = ", ".join(f'"{c}"' for c in columns("now", table) if c in columns("main", table))
                if both:
                    db.execute(f'INSERT INTO main."{table}" ({both}) SELECT {both} FROM now."{table}"')
            db.execute("UPDATE torrent SET rename_status = 'pending' WHERE rename_status = 'standby'")


# The upgrade


@pytest_asyncio.fixture
async def upgraded(rig, at_0026, tmp_path, monkeypatch):
    """``await upgraded()``: the library of ``rig`` after the migrations, with
    no start of the app yet."""
    monkeypatch.setattr(version_center, "_wake", lambda: None)
    async with AsyncExitStack() as opened:

        async def open_at(db: Path) -> ShowRig:
            engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
            event.listen(engine.sync_engine, "connect", lambda con, _: con.execute("PRAGMA foreign_keys=ON"))
            after = await opened.enter_async_context(rig_on(engine, rig.client, monkeypatch))
            after.names = rig.names
            monkeypatch.setattr(program, "AsyncSessionLocal", after.maker)
            return after

        async def upgrade(change=None) -> ShowRig:
            db = tmp_path / "data" / "bangumi.db"
            db.parent.mkdir()
            copied(at_0026, db)
            carried_over(tmp_path / "ab.db", db)
            if change is not None:
                with closing(sqlite3.connect(db)) as con, con:
                    change(con)
            await asyncio.to_thread(_alembic, tmp_path, "upgrade", "head")
            assert _health(db) == ([], [("ok",)])
            return await open_at(db)

        upgrade.open_at = open_at
        yield upgrade


async def start() -> None:
    """What the app does before its first job."""
    await program._name_folders()
    await program._unpin_shows()
    await program._backfill_episode_slots()


async def ticks(rig: ShowRig, count=3) -> None:
    for _ in range(count):
        await rig.tick()


def path_of(rig: ShowRig) -> Path:
    return Path(rig.maker.kw["bind"].url.database)


def rows(rig: ShowRig) -> dict[str, list[tuple]]:
    """Every row but when it was last written."""
    with closing(sqlite3.connect(path_of(rig))) as db:
        found = {}
        for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")') if r[1] != "updated_at"]
            found[table] = db.execute(f'SELECT {", ".join(columns)} FROM "{table}" ORDER BY rowid').fetchall()
        return found


# Shows that are unpinned


async def test_a_new_release_replaces_the_file_of_a_show_whose_title_was_edited(rig, upgraded):
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    named_at = (await rig.torrent(v1)).renamed_at
    await edited_by_the_old_program(rig, card, title="New Show")
    assert rig.disk() == {"New Show/Season 1/New Show S01E01.mkv": "v1"}

    after = await upgraded()
    await start()
    await ticks(after)

    assert (await after.card(card)).path_override is None
    assert (await after.card(card)).save_path == f"{LIBRARY}/New Show/Season 1"
    assert [slot[1:] for slot in await after.slots()] == [(1, "E01", "New Show S01E01")]
    assert after.disk() == {"New Show/Season 1/New Show S01E01.mkv": "v1"}
    assert await after.status(v1) == DONE and (await after.torrent(v1)).renamed_at == named_at

    v2 = await after.release(card, V2, minutes=60, label="v2")
    await ticks(after)

    assert after.disk() == {"New Show/Season 1/New Show S01E01.mkv": "v2"}
    assert await after.status(v2) == DONE and len(await after.slots()) == 1


async def test_a_pin_on_a_release_is_kept_over_an_edit_of_the_season(rig, upgraded):
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    async with rig.maker() as s:
        slot = await rig.slot(v1)
        await EpisodeVersionRepository(s).set_pinned(slot.id, slot.active_member_id, slot.version)
        await s.commit()
    await edited_by_the_old_program(rig, card, season=2)

    after = await upgraded()
    await start()
    v2 = await after.release(card, V2, minutes=60, label="v2")
    await ticks(after)

    assert [slot[1:] for slot in await after.slots()] == [(2, "E01", "Show S02E01")]
    kept = await after.slot(v2)
    assert kept.pinned_member_id == kept.active_member_id == (await after.member(v1)).id
    assert after.disk() == {"Show/Season 2/Show S02E01.mkv": "v1", f"Show/Season 2/{V2}.mkv": "v2"}


async def test_the_other_card_of_a_show_whose_season_was_edited_follows(rig, upgraded):
    edited, other = await rig.show("Show", 1, "Group", "Else")
    await rig.release(edited, NAME.format(ep=1), label="ep1")
    two = await rig.release(other, "[Else] Show - 02 [1080P]", subgroup=2, label="ep2")
    await rig.tick()
    await edited_by_the_old_program(rig, edited, season=2)
    assert "Show/Season 1/Show S01E02.mkv" in rig.disk()

    after = await upgraded()
    await start()
    await ticks(after)

    assert after.disk() == {"Show/Season 2/Show S02E01.mkv": "ep1", "Show/Season 2/Show S02E02.mkv": "ep2"}
    assert await after.status(two) == DONE
    assert [slot[1:] for slot in await after.slots()] == [(2, "E01", "Show S02E01"), (2, "E02", "Show S02E02")]


async def test_a_card_a_merge_buried_does_not_decide(rig, upgraded):
    edited, buried = await rig.show("Show", 1, "Group", "Else")
    await rig.release(edited, NAME.format(ep=1), label="ep1")
    await rig.tick()
    await edited_by_the_old_program(rig, edited, title="New Show")

    def merged(con):
        con.execute("UPDATE bangumi SET deleted = 1, active = 0, path_override = '/somewhere/else' WHERE id = ?",
                    (buried,))

    after = await upgraded(merged)
    await start()
    await ticks(after)

    assert [(await after.card(card)).path_override for card in (edited, buried)] == [None, None]
    assert [slot[1:] for slot in await after.slots()] == [(1, "E01", "New Show S01E01")]


async def test_a_release_that_came_while_the_show_was_pinned_takes_its_place(rig, upgraded):
    """The old program managed no versions of a pinned show: v2 found its name taken."""
    [card] = await rig.show()
    await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    await edited_by_the_old_program(rig, card, title="New Show")
    v2 = await rig.release(card, V2, minutes=60, label="v2", rename_status=RenameStatus.CONFLICT,
                           rename_conflict_target="New Show S01E01.mkv")

    after = await upgraded()
    await start()
    await ticks(after)

    assert after.disk() == {"New Show/Season 1/New Show S01E01.mkv": "v2"}
    assert await after.status(v2) == DONE


# Shows that stay pinned


def _two_slots_of_one_episode(con, series: int, card: int) -> None:
    torrent = _insert(con, "torrent", bangumi_id=card, hash="e" * 40, name=V2, downloaded=1, rename_status="done",
                      pikpak_cloud_path=f"{LIBRARY}/Show/Season 2")
    slot = _insert(con, "episode_slot", series_id=series, season=2, episode_key="E01", official_name="Show S02E01")
    member = _insert(con, "slot_member", slot_id=slot, torrent_id=torrent, title_key="show", group_key="g",
                     shape="single", file_path="")
    con.execute("UPDATE episode_slot SET active_member_id = ? WHERE id = ?", (member, slot))


def _another_show_there(con, _series: int, _card: int) -> None:
    _insert(con, "series", canonical_title="Show", normalized_title="else", season=2, root_path=f"{LIBRARY}/Show/")


def _another_show_pinned_there(con, _series: int, _card: int) -> None:
    other = _insert(con, "series", canonical_title="Else", normalized_title="else", season=1,
                    root_path=f"{LIBRARY}/Else")
    _insert(con, "bangumi", series_id=other, active=1, path_override=f"{LIBRARY}/Show/Season 2")


def _in_two_folders(con, series: int, _card: int) -> None:
    _insert(con, "bangumi", series_id=series, active=1, path_override=f"{LIBRARY}/Else/Season 2",
            mikan_subgroup_id=9)


def _pinned_to(folder: str):
    def change(con, _series: int, card: int) -> None:
        con.execute("UPDATE bangumi SET path_override = ? WHERE id = ?", (folder, card))

    return change


def _with_an_offset_no_file_follows(con, _series: int, card: int) -> None:
    con.execute("UPDATE bangumi SET offset = 1 WHERE id = ?", (card,))


def _with_a_pikpak_download(con, _series: int, card: int) -> None:
    torrent = _insert(con, "torrent", bangumi_id=card, hash="d" * 40, name="other", downloaded=1,
                      pikpak_cloud_path=f"{LIBRARY}/Show/Season 2")
    _insert(con, "download_attempt", torrent_id=torrent, info_hash="d" * 40, account_key="pikpak:a",
            state="complete")


@pytest.mark.parametrize("change", [
    pytest.param(_two_slots_of_one_episode, id="two slots would be one episode"),
    pytest.param(_another_show_there, id="another show has the folder"),
    pytest.param(_another_show_pinned_there, id="another show is pinned to the folder"),
    pytest.param(_in_two_folders, id="its cards have two folders"),
    pytest.param(_pinned_to("/my/own folder"), id="a folder of the owner's"),
    pytest.param(_pinned_to(f"{LIBRARY}/Show/Season 1"), id="the folder of another season"),
    pytest.param(_pinned_to("Show/Season 2"), id="a relative folder"),
    pytest.param(_pinned_to("/Season 2"), id="no folder above it"),
    pytest.param(_pinned_to("D:/Season 2"), id="no folder above it on a drive"),
    pytest.param(_with_a_pikpak_download, id="PikPak has files of it"),
    pytest.param(_with_an_offset_no_file_follows, id="an episode is not the one its name and offset give"),
])
async def test_a_show_it_cannot_be_done_for_stays_as_it_was(rig, upgraded, change):
    [card] = await rig.show()
    v1 = await rig.release(card, NAME.format(ep=1), label="v1")
    await rig.tick()
    await edited_by_the_old_program(rig, card, season=2)
    series = (await rig.card(card)).series_id
    after = await upgraded(lambda con: change(con, series, card))
    before, on_disk = rows(after), after.disk()

    await start()

    assert rows(after) == before and (await after.card(card)).path_override
    await ticks(after)
    assert after.disk() == on_disk and await after.status(v1) == DONE


async def test_a_title_edit_that_left_the_other_card_behind_stays_as_it_was(rig, upgraded):
    edited, other = await rig.show("Show", 1, "Group", "Else")
    await rig.release(edited, NAME.format(ep=1), label="ep1")
    await rig.release(other, "[Else] Show - 02 [1080P]", subgroup=2, label="ep2")
    await rig.tick()
    await edited_by_the_old_program(rig, edited, title="New Show")
    after = await upgraded()
    before = rows(after)

    await start()
    await ticks(after)

    assert rows(after) == before
    assert after.disk() == {"New Show/Season 1/New Show S01E01.mkv": "ep1", "Show/Season 1/Show S01E02.mkv": "ep2"}


# Whenever it stops


def dies_at(monkeypatch, nth: int) -> list[str]:
    """The process is killed before the ``nth`` call to the database from now
    on, or right after it when that is a commit; the calls made."""
    calls: list[str] = []

    def counted(name: str):
        original = getattr(AsyncSession, name)

        async def call(self, *args, **kwargs):
            calls.append(name)
            if len(calls) == nth and name != "commit":
                raise Died
            answer = await original(self, *args, **kwargs)
            if len(calls) == nth:
                raise Died
            return answer

        return call

    for name in ("execute", "scalar", "scalars", "get", "flush", "commit"):
        monkeypatch.setattr(AsyncSession, name, counted(name))
    return calls


async def test_a_crash_at_any_point_and_a_second_start_end_the_same(rig, upgraded, tmp_path, monkeypatch):
    for title, new_title, season in (("Show", "New Show", 1), ("Other", "Other", 3), ("Third", "Show", 1)):
        [card] = await rig.show(title)
        await rig.release(card, f"[Group] {title} - 01 [1080P]", label=f"{title}1")
        await rig.release(card, f"[Group] {title} - 02 [1080P]", minutes=60, label=f"{title}2")
        await rig.tick()
        await edited_by_the_old_program(rig, card, title=new_title, season=season)
    after = await upgraded()
    fresh = tmp_path / "fresh.db"
    copied(path_of(after), fresh)
    await start()
    whole = rows(after)
    async with after.maker() as s:
        assert not await SeriesRepository(s).pinned()

    await start()
    assert rows(after) == whole

    nth, died = 0, True
    while died:
        nth += 1
        again = tmp_path / f"{nth}.db"
        copied(fresh, again)
        run = await upgraded.open_at(again)
        with monkeypatch.context() as killing:
            calls = dies_at(killing, nth)
            try:
                await start()
                died = False
            except Died:
                assert len(calls) == nth
        await start()
        assert rows(run) == whole, (nth, calls)
        await run.maker.kw["bind"].dispose()
    assert calls.count("commit") >= 3
