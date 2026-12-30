"""What an owner's edit, a feed and the owner's own folder moves may do while
the ledger moves a show's files (``.scratch/decide-then-do/spec.md`` E; audit
C5, C6, C15): a RELOCATE holds its new identity until it ends, the tidy never
places by a rule that changed since it was read, a PLACE never makes a video
official in a Season folder that left its path, and an old folder is noted
trashed only once it reads so."""

from __future__ import annotations

import pytest
from sqlalchemy import update

from module.concurrency.mutation import checked_entry, serialized
from module.domain.ledger_states import OpState, Placement, Seen
from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.domain.relocate import Relocation
from module.services import relocate
from module.services.downloader.cloud_drive import WriteOutcomeUnknown
from module.services.identity_resolver import resolve_series_for_rss
from module.services.ledger_ops import Result
from module.services.relocate import RelocateService
from tests.fake_drive import Crash
from tests.inbox_helpers import LIBRARY, ledger_session
from tests.ledger_ops_helpers import MKV
from tests.test_ledger.test_relocate import SEASON_2, Mover, _mover, _stopped_on_a_name
from tests.tidy_helpers import SEASON

EP3 = "[A] Show - 03 [1080p].mkv"
RENAMED = f"{LIBRARY}/Renamed/Season 1"
OUTSIDE = "Owner files"
FEED = "https://feed.invalid/rss"


@pytest.fixture
async def ow(tmp_path, monkeypatch):
    async with ledger_session(tmp_path / "moves.db") as session:
        yield await _mover(session, monkeypatch)


async def _series(ow: Mover, title: str, normalized: str, season: int, **values) -> int:
    row = Series(canonical_title=title, normalized_title=normalized, season=season,
                 root_path=f"Bangumi-dev/{title} other", **values)
    ow.session.add(row)
    await ow.session.commit()
    return row.id


async def _feed(ow: Mover, title: str, season: int):
    """What a feed item with no Mikan show does: find its series or make one."""
    with checked_entry("moves-test:feed"):
        async with serialized(ow.session):
            found = await resolve_series_for_rss(ow.session, rss_link=FEED, parsed_title=title,
                                                 parsed_season=season)
            result = (found.series.id, found.newly_created)
            await ow.session.commit()
    return result


async def _identity(ow: Mover, series_id: int) -> tuple:
    (row,) = await ow.rows(Series, Series.id == series_id)
    return row.normalized_title, row.season, row.cour_part


class TestTheNewIdentityIsTaken:
    async def test_the_commit_writes_the_identity_of_the_new_title(self, ow):
        """Before, the old normalized title stayed: with the new season it was
        another show's, and the commit failed for ever, the files moved."""
        torrent, _ = await ow.placed()
        other = await _series(ow, "Show", "show", 2)
        moving = (await ow.rows(Series))[0].id

        assert (await ow.edit(torrent, official_title="Renamed 后半部分", season=2)).status_code == 202
        await ow.settle()

        (op,) = await ow.relocates()
        assert op.state is OpState.COMMITTED, (op.state, op.error_code)
        assert await _identity(ow, moving) == ("renamed", 2, "latter")
        assert await _identity(ow, other) == ("show", 2, None)

    async def test_an_edit_with_no_file_in_the_library_writes_it_too(self, ow):
        torrent = await ow.torrent(EP3)
        assert (await ow.edit(torrent, official_title="Renamed Part 2")).status_code == 200
        assert await _identity(ow, 1) == ("renamed", 1, "part")

    @pytest.mark.parametrize("cour, title", [(None, "Show"), ("latter", "Show 后半部分")])
    @pytest.mark.parametrize("placed", [True, False])
    async def test_an_edit_to_another_shows_identity_is_refused_before_anything(self, ow, cour, title, placed):
        torrent = (await ow.placed())[0] if placed else await ow.torrent(EP3)
        await _series(ow, title, "show", 2, cour_part=cour)
        writes = len(ow.drive.write_calls)

        answer = await ow.edit(torrent, official_title=title, season=2, year="2026")

        assert (answer.status_code, answer.error_type) == (409, "identity_taken"), answer
        assert ow.drive.write_calls[writes:] == [] and await ow.relocates() == []
        assert await _identity(ow, 1) == ("show", 1, None)

    async def test_another_cour_of_the_show_is_another_identity(self, ow):
        torrent, _ = await ow.placed()
        await _series(ow, "Show 后半部分", "show", 2, cour_part="latter")
        assert (await ow.edit(torrent, season=2)).status_code == 202
        await ow.settle()
        assert (await ow.relocates())[0].state is OpState.COMMITTED

    @pytest.mark.parametrize("title, cour", [("Renamed", None), ("Renamed 后半部分", "latter")])
    async def test_a_feed_item_finds_the_moving_show_by_either_identity(self, ow, title, cour):
        torrent, _ = await ow.placed()
        assert (await ow.edit(torrent, official_title=title)).status_code == 202

        assert await _feed(ow, title, 1) == (1, False)
        assert await _feed(ow, "Show", 1) == (1, False)
        await ow.settle()

        assert (await ow.relocates())[0].state is OpState.COMMITTED
        assert await _identity(ow, 1) == ("renamed", 1, cour)
        assert await _feed(ow, title, 1) == (1, False)
        assert (await _feed(ow, "Show", 1))[1] is True

    async def test_a_second_show_gets_neither_identity_of_one_that_moves(self, ow):
        await _stopped_on_a_name(ow)  # Show, season 1 to 2
        other = await _series(ow, "Other", "other", 5)
        card = Bangumi(series_id=other, group_name="B")
        ow.session.add(card)
        await ow.session.flush()
        row = Torrent(bangumi_id=card.id, name="[B] Other - 01.mkv", hash="c" * 40, url="magnet:?x")
        ow.session.add(row)
        await ow.session.commit()
        for season in (1, 2):
            answer = await ow.edit(row, official_title="Show", season=season, year="2030")
            assert (answer.status_code, answer.error_type) == (409, "identity_taken"), answer
        assert await _identity(ow, other) == ("other", 5, None)

    async def test_a_second_show_does_not_get_the_folder_one_moves_to(self, ow):
        await _stopped_on_a_name(ow)
        other = await _series(ow, "Show", "show", 9, cour_part="latter")
        await ow.session.execute(update(Series).where(Series.id == other).values(root_path="Bangumi-dev/Show"))
        card = Bangumi(series_id=other, group_name="B")
        ow.session.add(card)
        await ow.session.flush()
        row = Torrent(bangumi_id=card.id, name="[B] Show - 01.mkv", hash="d" * 40, url="magnet:?y")
        ow.session.add(row)
        await ow.session.commit()
        answer = await ow.edit(row, season=2)
        assert (answer.status_code, answer.error_type) == (409, "folder_taken"), answer

    async def test_a_rollback_always_gets_its_old_identity_back(self, ow):
        _, op, _ = await _stopped_on_a_name(ow)
        assert await _feed(ow, "Show", 1) == (1, False)
        assert await _feed(ow, "Show", 2) == (1, False)

        assert (await ow.op("rollback", op.id)).result is Result.ROLLED_BACK

        assert await _identity(ow, 1) == ("show", 1, None)
        assert (await _feed(ow, "Show", 2))[1] is True

    async def test_a_show_with_a_mikan_id_neither_holds_nor_needs_one(self, ow):
        torrent, _ = await ow.placed()
        await ow.session.execute(update(Series).values(mikan_bangumi_id=77))
        await ow.session.commit()
        await _series(ow, "Renamed", "renamed", 1)
        assert (await ow.edit(torrent, official_title="Renamed", year="2026")).status_code == 202
        assert (await _feed(ow, "Renamed", 1))[0] != 1
        await ow.settle()
        assert (await ow.relocates())[0].state is OpState.COMMITTED
        assert await _identity(ow, 1) == ("renamed", 1, None)

    async def test_a_feed_that_takes_it_while_the_folder_is_made_refuses_the_edit(self, ow, monkeypatch):
        torrent, _ = await ow.placed()
        made = RelocateService._destination

        async def meanwhile(service, edit, survey):
            assert (await _feed(ow, "Renamed", 1))[1] is True
            return await made(service, edit, survey)

        monkeypatch.setattr(RelocateService, "_destination", meanwhile)
        answer = await ow.edit(torrent, official_title="Renamed", year="2026")
        assert (answer.status_code, answer.error_type) == (409, "identity_taken"), answer
        assert await ow.relocates() == [] and await _identity(ow, 1) == ("show", 1, None)

    async def test_a_move_from_before_the_reservation_stops_for_the_owner(self, ow):
        """An op the previous version opened to an identity another show had
        already: its commit can never be written, so the owner rolls it back."""
        torrent, _ = await ow.placed()
        assert (await ow.edit(torrent, season=2)).status_code == 202
        await _series(ow, "Show", "show", 2)
        await ow.settle()
        (op,) = await ow.relocates()
        assert op.state is OpState.NEEDS_OWNER, op.state
        assert (await ow.op("rollback", op.id)).result is Result.ROLLED_BACK
        assert ow.names(SEASON) == ["Show S01E03.mkv"]
        assert await _identity(ow, 1) == ("show", 1, None)

    @pytest.mark.parametrize("crash_at", range(1, 21))
    async def test_a_crash_after_any_call_keeps_it_reserved(self, tmp_path, monkeypatch, crash_at):
        async with ledger_session(tmp_path / f"id{crash_at}.db") as session:
            ow = await _mover(session, monkeypatch)
            torrent, _ = await ow.placed()
            assert (await ow.edit(torrent, official_title="Renamed")).status_code == 202
            ow.drive.crash_after(crash_at)
            for _ in range(12):
                await ow.settle(1)
                assert await _feed(ow, "Renamed", 1) == (1, False)
            assert (await ow.relocates())[0].state is OpState.COMMITTED
            assert ow.names(RENAMED) == ["Renamed S01E03.mkv"]


def _folder(ow: Mover, path: str) -> str:
    folder = ow.folder(path)
    assert folder is not None, path
    return folder


async def _downloaded(ow: Mover):
    torrent = await ow.torrent(EP3, length=700)
    return torrent, await ow.complete(torrent, {EP3: (700, MKV)})


def _once(ow: Mover, monkeypatch, method: str, action) -> list:
    """``action`` runs once, right before the drive's next ``method``."""
    call, ran = getattr(ow.drive, method), []

    async def hooked(*args, **kwargs):
        if not ran:
            ran.append(method)
            await action()
        return await call(*args, **kwargs)

    monkeypatch.setattr(ow.drive, method, hooked)
    return ran


class TestTheTidyPlacesByTheRuleAsItIs:
    @pytest.mark.parametrize("changes, name, key", [
        ({"official_title": "Renamed"}, "Renamed S01E03.mkv", "E03"),
        ({"season": 2}, "Show S02E03.mkv", "E03"),
        ({"offset": 1}, "Show S01E04.mkv", "E04"),
        ({"year": "2026"}, "Show S01E03.mkv", "E03"),
    ])
    async def test_an_edit_while_the_tidy_reads_the_cloud_is_what_it_places_by(self, ow, monkeypatch, changes,
                                                                                name, key):
        torrent, attempt = await _downloaded(ow)

        async def edit():
            assert (await ow.edit(torrent, **changes)).status_code == 200

        ran = _once(ow, monkeypatch, "stat", edit)
        assert await ow.tidy_attempt(attempt) is None and ran
        assert await ow.slots() == {} and await ow.ops() == []
        if "offset" not in changes:
            assert ow.folder(SEASON) is None

        await ow.settle(2)

        (slot,) = (await ow.slots()).values()
        series = await ow.series()
        assert ow.names(f"/{series.root_path.strip('/')}/Season {series.season}") == [name]
        assert (slot.episode_key, slot.official_name) == (key, name[:-4])

    async def test_a_torrent_moved_to_another_card_while_its_folder_is_made_is_not_placed(self, ow, monkeypatch):
        torrent, attempt = await _downloaded(ow)
        torrent_id = torrent.id
        other = await _series(ow, "Winner", "winner", 1)
        card = Bangumi(series_id=other, group_name="B")
        ow.session.add(card)
        await ow.session.commit()
        card_id = card.id

        async def merged():
            async with serialized(ow.session):
                await ow.session.execute(update(Torrent).where(Torrent.id == torrent_id).values(bangumi_id=card_id))
                await ow.session.commit()

        _once(ow, monkeypatch, "ensure_folder", merged)
        assert await ow.tidy_attempt(attempt) is None
        assert await ow.slots() == {} and await ow.ops() == []

        await ow.settle(2)
        assert ow.names(f"{LIBRARY}/Winner other/Season 1") == ["Winner S01E03.mkv"]
        assert {s.series_id for s in (await ow.slots()).values()} == {other}

    @pytest.mark.parametrize("crash_at", range(1, 13))
    async def test_a_crash_then_an_edit_never_leaves_the_old_name(self, tmp_path, monkeypatch, crash_at):
        async with ledger_session(tmp_path / f"tidy{crash_at}.db") as session:
            ow = await _mover(session, monkeypatch)
            torrent, _ = await _downloaded(ow)
            ow.drive.crash_after(crash_at)
            await ow.settle(1)
            answer = await ow.edit(torrent, official_title="Renamed")
            if answer.status_code == 409:
                assert answer.error_type == "op_in_flight", answer
                await ow.settle(4)
                answer = await ow.edit(torrent, official_title="Renamed")
            assert answer.status_code in (200, 202), answer
            await ow.settle(8)
            assert ow.names(RENAMED) == ["Renamed S01E03.mkv"]
            assert ow.names(SEASON) == []
            assert [s.official_name for s in (await ow.slots()).values()] == ["Renamed S01E03"]


class TestAPlaceIntoAFolderTheOwnerMoved:
    @staticmethod
    def move_away(ow: Mover) -> str:
        """The owner moves the Season folder, by its ID, out of the library."""
        folder = _folder(ow, SEASON)
        ow.drive.nodes[folder].parent_id = ow.make(OUTSIDE)
        return folder

    @staticmethod
    def put_back(ow: Mover, folder: str) -> None:
        ow.drive.nodes[folder].parent_id = _folder(ow, f"{LIBRARY}/Show")

    @staticmethod
    async def stopped(ow: Mover, attempt: int):
        (op,) = await ow.ops()
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, "destination_moved"), op.error_detail
        (row,) = await ow.ledger(attempt)
        assert Placement(row.placement) is not Placement.OFFICIAL
        assert (await ow.slots())["E03"].active_member_id is None
        return op

    async def test_no_file_enters_it(self, ow, monkeypatch):
        _, attempt = await _downloaded(ow)
        moved: list[str] = []

        async def away():
            moved.append(self.move_away(ow))

        _once(ow, monkeypatch, "rename", away)
        await ow.settle(2)

        op = await self.stopped(ow, attempt)
        assert ow.drive.names_in(moved[0]) == []

        self.put_back(ow, moved[0])
        assert (await ow.op("retry", op.id)).result is Result.DONE
        assert ow.names(SEASON) == ["Show S01E03.mkv"]

    @pytest.mark.parametrize("answered", [True, False])
    @pytest.mark.parametrize("answer", ["retry", "discard"])
    async def test_a_video_that_landed_after_it_moved_is_not_official(self, ow, monkeypatch, answered, answer):
        _, attempt = await _downloaded(ow)
        move, moved = ow.drive.move, []

        async def late(file_id, to):
            await move(file_id, to)
            if to == ow.folder(SEASON):
                moved.append(self.move_away(ow))
                if not answered:
                    raise WriteOutcomeUnknown("the answer was lost")

        monkeypatch.setattr(ow.drive, "move", late)
        await ow.settle(2)

        op = await self.stopped(ow, attempt)
        assert ow.drive.names_in(moved[0]) == ["Show S01E03.mkv"]
        monkeypatch.setattr(ow.drive, "move", move)
        if answer == "retry":
            self.put_back(ow, moved[0])
            assert (await ow.op("retry", op.id)).result is Result.DONE
            assert (await ow.slots())["E03"].active_member_id is not None
            assert ow.names(SEASON) == ["Show S01E03.mkv"]
        else:
            assert (await ow.op("discard", op.id)).result is Result.DONE
            assert ow.drive.names_in(moved[0]) == []

    async def test_a_renamed_folder_is_a_moved_one(self, ow, monkeypatch):
        _, attempt = await _downloaded(ow)

        async def renamed():
            ow.drive.nodes[_folder(ow, SEASON)].name = "Season 1 (old)"

        _once(ow, monkeypatch, "rename", renamed)
        await ow.settle(2)
        await self.stopped(ow, attempt)

    async def test_a_folder_that_cannot_be_read_waits(self, ow, monkeypatch):
        await _downloaded(ow)

        async def blind():
            ow.drive.blind(_folder(ow, SEASON), times=1)

        _once(ow, monkeypatch, "rename", blind)
        await ow.settle(1)
        (op,) = await ow.ops()
        assert (op.state, op.error_code) == (OpState.RUNNING, None)
        assert ow.names(SEASON) == []
        await ow.settle(1)
        assert (await ow.ops())[0].state is OpState.COMMITTED and ow.names(SEASON) == ["Show S01E03.mkv"]

    @pytest.mark.parametrize("crash_at", range(1, 21))
    async def test_a_crash_after_any_call_then_a_moved_folder(self, tmp_path, monkeypatch, crash_at):
        async with ledger_session(tmp_path / f"place{crash_at}.db") as session:
            ow = await _mover(session, monkeypatch)
            _, attempt = await _downloaded(ow)
            ow.drive.crash_after(crash_at)
            await ow.settle(1)
            ops = await ow.ops()
            official = [f for f in await ow.ledger(attempt) if Placement(f.placement) is Placement.OFFICIAL]
            if not ops or official:
                await ow.settle(3)
                assert ow.names(SEASON) == ["Show S01E03.mkv"]
                return
            folder = self.move_away(ow)
            await ow.settle(3)
            op = await self.stopped(ow, attempt)
            self.put_back(ow, folder)
            assert (await ow.op("retry", op.id)).result is Result.DONE
            assert ow.names(SEASON) == ["Show S01E03.mkv"]


class TestAnOldFolderIsTrashedOnceItReadsSo:
    SHOW = f"{LIBRARY}/Show"

    @staticmethod
    async def renamed(ow: Mover) -> str:
        """A show under a new title; its old show folder's ID."""
        torrent, _ = await ow.placed()
        assert (await ow.edit(torrent, official_title="Renamed")).status_code == 202
        await ow.settle()
        assert (await ow.relocates())[0].state is OpState.COMMITTED
        return _folder(ow, TestAnOldFolderIsTrashedOnceItReadsSo.SHOW)

    @staticmethod
    async def clean(ow: Mover) -> str:
        await ow.run(relocate, "clean_old_folders", ow.session, ow.drive, library_path=LIBRARY)
        (op,) = await ow.relocates()
        rel = Relocation.read(op.relocation)
        assert rel is not None and rel.cleanup is not None
        return rel.cleanup

    @staticmethod
    def trashes(ow: Mover, folder: str) -> int:
        return ow.drive.write_calls.count(("trash", (folder,)))

    async def test_a_show_folder_whose_trash_did_not_land_is_not_noted_trashed(self, ow, monkeypatch):
        show = await self.renamed(ow)
        trash = ow.drive.trash

        async def not_the_show(file_id):
            if file_id == show:
                ow.drive.fail_next_write("noop")
            await trash(file_id)

        monkeypatch.setattr(ow.drive, "trash", not_the_show)
        assert await self.clean(ow) == "pending:show_trash_sent"
        assert await self.clean(ow) == "trashed (old show folder kept:trash_not_taken)"
        assert ow.drive._stat(show).seen is Seen.LIVE and self.trashes(ow, show) == 1

    @pytest.mark.parametrize("seen", [Seen.LIVE, Seen.NOT_VISIBLE])
    async def test_a_season_trash_seen_late_still_leads_to_the_show_folder(self, ow, seen):
        show = await self.renamed(ow)
        ow.drive.ghost_after_trash = (1, seen)
        assert await self.clean(ow) == "pending:trash_sent"
        ow.drive.ghost_after_trash = None
        assert await self.clean(ow) == "trashed (old show folder trashed)"
        assert ow.drive._stat(show).seen is Seen.TRASHED

    async def test_a_show_folder_that_cannot_be_listed_is_looked_at_again(self, ow):
        show = await self.renamed(ow)
        ow.drive.break_listing(show)
        assert (await self.clean(ow)).startswith("pending:show")
        assert self.trashes(ow, show) == 0
        ow.drive.mend_listing(show)
        assert await self.clean(ow) == "trashed (old show folder trashed)"

    async def test_a_file_of_the_owner_keeps_the_show_folder(self, ow):
        show = await self.renamed(ow)
        ow.drive.put_file(show, "notes.txt", size=3)
        assert await self.clean(ow) == "trashed (old show folder kept:not_empty (1 files: notes.txt))"
        assert self.trashes(ow, show) == 0

    @pytest.mark.parametrize("mode", ["phantom", "lost", "unsent", "refuse"])
    @pytest.mark.parametrize("which", ["season", "show"])
    async def test_a_trash_with_no_answer_is_only_read_back(self, ow, monkeypatch, mode, which):
        show, season = await self.renamed(ow), _folder(ow, SEASON)
        target = season if which == "season" else show
        trash = ow.drive.trash

        async def failing(file_id):
            if file_id == target:
                ow.drive.fail_next_write(mode)
            await trash(file_id)

        monkeypatch.setattr(ow.drive, "trash", failing)
        assert (await self.clean(ow)).startswith("pending:")
        done = await self.clean(ow)
        assert self.trashes(ow, target) == 1
        landed = ow.drive._stat(target).seen is Seen.TRASHED
        assert landed is (mode == "phantom")
        if landed:
            assert done == "trashed (old show folder trashed)"
        else:
            assert "kept:trash_not_taken" in done

    @pytest.mark.parametrize("crash_at", range(1, 25))
    async def test_a_crash_after_any_call_ends_with_both_folders_trashed(self, tmp_path, monkeypatch, crash_at):
        async with ledger_session(tmp_path / f"clean{crash_at}.db") as session:
            ow = await _mover(session, monkeypatch)
            show, season = await self.renamed(ow), _folder(ow, SEASON)
            ow.drive.crash_after(crash_at)
            try:
                await self.clean(ow)
            except Crash:
                await ow.session.rollback()
            await self.clean(ow)
            assert await self.clean(ow) == "trashed (old show folder trashed)"
            assert (self.trashes(ow, season), self.trashes(ow, show)) == (1, 1)
            assert ow.drive._stat(show).seen is Seen.TRASHED


async def test_a_refused_new_folder_says_an_empty_one_may_be_left(ow):
    torrent, _ = await ow.placed()
    ow.drive.fail_next_write("phantom")
    answer = await ow.edit(torrent, season=2)
    assert (answer.status_code, answer.error_type) == (502, "drive_error")
    assert ow.folder(SEASON_2) is not None
    assert "nothing was changed" not in answer.msg_en and "empty" in answer.msg_en
    assert "什么都没有改" not in answer.msg_zh and "空文件夹" in answer.msg_zh
