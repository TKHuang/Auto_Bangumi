"""RELOCATE (Item 37 Wave 2): a card edit of a show's title, season, year or
offset with PikPak opens one op that moves the show's placed files by ID
(first all to the op's ``prepared/`` under names of their own, then each
under its new name into the new Season folder) and flips the rule, the
series and the slots' keys only in the turn that commits it. Against a
SQLite ledger and FakeDrive, every call a checked entry."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import inspect, update

from module.concurrency.mutation import checked_entry, serialized
from module.conf import settings
from module.domain.ledger_states import OpKind, OpState, Placement, Seen, TargetState
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot
from module.domain.models.ledger import CloudFile, LedgerOp
from module.domain.models.merge_history import BangumiMergeHistory
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.domain.relocate import Relocation
from module.models.bangumi import BangumiUpdate
from module.services import bangumi_rules, card_status, relocate, torrent_status
from module.services.bangumi_merge import merge_and_commit, undo_and_commit
from module.services.collector import (
    FeedChoice,
    RecreateRefused,
    SeasonCollectorService,
)
from module.services.download_removal import CardsHeld, removing
from module.services.downloader.interface import TorrentFile
from module.services.downloader.pikpak import PikPakDownloader
from module.services.empty_folder import gap_over
from module.services.ledger_executor import LedgerExecutor
from module.services.ledger_ops import Result
from module.services.legacy_scope import approved_scope
from module.services.mikan_errors import ServiceError
from module.services.relocate import RelocateService
from module.services.rss_feeds import delete_feed, delete_feeds
from module.services.shown import Shown, shown_now
from tests.fake_drive import Crash
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.ledger_ops_helpers import MKV
from tests.legacy_binding_helpers import Librarian
from tests.tidy_helpers import SEASON

SEASON_2 = f"{LIBRARY}/Show/Season 2"
SUB = "text/x-ssa"


class Mover(Librarian):
    async def card_of(self, torrent) -> int:
        return (await self.torrent_row(inspect(torrent).identity[0])).bangumi_id

    async def edit(self, torrent, **changes):
        """The card edit the WebUI sends: with the versions the page showed
        unless ``changes`` names them."""
        bangumi_id = await self.card_of(torrent)
        if "version" not in changes or "series_version" not in changes:
            card = await self.card(bangumi_id)
            series = (await self.rows(Series, Series.id == card.series_id))[0]
            changes = {"version": card.version, "series_version": series.version, **changes}
        with checked_entry("relocate-test:edit"):
            return await bangumi_rules.update_rule(self.session, bangumi_id, BangumiUpdate(**changes))

    async def settle(self, passes: int = 8) -> None:
        for _ in range(passes):
            try:
                await self.tidy_pass()
            except Crash:
                await self.session.rollback()

    async def relocates(self) -> list[LedgerOp]:
        return [op for op in await self.ops() if op.kind is OpKind.RELOCATE]

    async def series(self) -> Series:
        return (await self.rows(Series))[0]

    async def card(self, bangumi_id: int) -> Bangumi:
        return (await self.rows(Bangumi, Bangumi.id == bangumi_id))[0]

    async def official(self) -> dict[str, CloudFile]:
        rows = await self.rows(CloudFile, CloudFile.placement == Placement.OFFICIAL)
        return {r.seen_name: r for r in rows}


async def _mover(session, monkeypatch) -> Mover:
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)
    mover = Mover(session)
    monkeypatch.setattr(bangumi_rules, "_ledger_drive", lambda: mover.drive)
    return mover


@pytest.fixture
async def ow(tmp_path, monkeypatch):
    async with ledger_session(tmp_path / "relocate.db") as session:
        yield await _mover(session, monkeypatch)


async def _episode_with_subtitle(ow: Mover, number: int = 3):
    name = f"[A] Show - {number:02d} [1080p]"
    return await ow.placed(name, files={f"{name}.mkv": (700, MKV), f"{name}.sc.ass": (5, SUB)})


async def _two_of_one_card(ow: Mover, first: int = 1):
    torrent, _ = await ow.placed(f"[A] Show - {first:02d} [1080p].mkv")
    _, attempt = await ow.later(torrent, f"[A] Show - {first + 1:02d} [1080p].mkv")
    await ow.tidy_attempt(attempt)
    return torrent


class TestSeasonChange:
    async def test_the_files_move_by_id_and_the_rule_flips_only_when_the_op_commits(self, ow):
        torrent, _ = await _episode_with_subtitle(ow)
        assert ow.names(SEASON) == ["Show S01E03.mkv", "Show S01E03.sc.ass"]
        before = {r.seen_name: r.file_id for r in await ow.rows(CloudFile, CloudFile.slot_id.is_not(None))}

        answer = await ow.edit(torrent, season=2)

        assert answer.status_code == 202, answer
        relocating = answer.data["relocating"]
        assert (relocating["state"], relocating["total"], relocating["to"]["season"]) == ("planned", 4, 2)
        assert answer.data["season"] == 1
        assert ((await ow.series()).season, (await ow.slot()).season) == (1, 1)
        assert ow.names(SEASON_2) == []

        await ow.settle()

        (op,) = await ow.relocates()
        assert op.state is OpState.COMMITTED
        assert ow.names(SEASON_2) == ["Show S02E03.mkv", "Show S02E03.sc.ass"]
        assert ow.names(SEASON) == []
        after = {r.seen_name: r.file_id for r in await ow.rows(CloudFile, CloudFile.slot_id.is_not(None))}
        assert after == {"Show S02E03.mkv": before["Show S01E03.mkv"],
                         "Show S02E03.sc.ass": before["Show S01E03.sc.ass"]}
        slot = await ow.slot()
        assert (slot.season, slot.episode_key, slot.official_name, slot.op_id) == (2, "E03", "Show S02E03", None)
        series = await ow.series()
        assert (series.season, (await ow.card(await ow.card_of(torrent))).save_path) == (2, "Bangumi-dev/Show/Season 2")
        (target,) = await ow.targets()
        assert (target.season_folder_id, target.state, target.slot_id) == (
            ow.folder(SEASON_2), TargetState.CURRENT, slot.id)
        rel = Relocation.read(op.relocation)
        assert (rel.src.season_folder_id, rel.dst.season_folder_id, rel.cleanup) == (
            ow.folder(SEASON), ow.folder(SEASON_2), "pending")

    async def test_a_title_change_moves_the_show_to_its_new_folder(self, ow):
        torrent, _ = await ow.placed()

        answer = await ow.edit(torrent, official_title="Another Show", year="2026")
        assert answer.status_code == 202, answer
        await ow.settle()

        target = f"{LIBRARY}/Another Show (2026)/Season 1"
        assert ow.names(target) == ["Another Show S01E03.mkv"]
        assert ow.names(SEASON) == []
        series = await ow.series()
        assert (series.canonical_title, series.year, series.root_path) == (
            "Another Show", 2026, f"{LIBRARY}/Another Show (2026)")
        assert (await ow.slot()).official_name == ow.names(target)[0].removesuffix(".mkv")


class TestNewFolderWithNoFileInTheLibrary:
    async def test_the_edit_pins_no_path_and_records_no_moved_torrent(self, ow):
        """qBittorrent would pin the new folder as ``path_override``, move the
        torrent there and record it; with the file ledger none of that happens."""
        torrent = await ow.torrent("[A] Show - 03 [1080p]")
        torrent.pikpak_cloud_path = SEASON
        await ow.session.commit()
        card = await ow.card_of(torrent)
        writes = list(ow.drive.write_calls)

        answer = await ow.edit(torrent, official_title="Renamed")

        assert answer.status_code == 200, answer
        assert (await ow.series()).canonical_title == "Renamed"
        assert (await ow.card(card)).path_override is None
        assert ow.drive.write_calls == writes and await ow.relocates() == []
        assert (await ow.torrent_row(inspect(torrent).identity[0])).pikpak_cloud_path == SEASON


class TestTheFolderADownloadNames:
    """``torrent.pikpak_cloud_path``, written as the card's save path is:
    ``Bangumi-dev/...``, where the op's own paths start at the root."""

    SENT_TO = "Bangumi-dev/Show/Season 1"
    """The card's save path before any edit, which a send writes on the row."""

    @staticmethod
    async def bound(ow: Mover, number: int):
        """An episode from before the ledger, its file confirmed."""
        old = await ow.old_episode(number)
        assert (await ow.audit(old.slot_id)).code == "candidate"
        assert (await ow.bind(old.slot_id, old.file_id)).result is Result.DONE
        return old

    async def sent(self, ow: Mover) -> None:
        """What the refresh writes on the rows PikPak took."""
        await ow.session.execute(update(Torrent).values(downloaded=True, pikpak_cloud_path=self.SENT_TO))
        await ow.session.commit()

    @staticmethod
    async def named(ow: Mover) -> list[str]:
        return [t.pikpak_cloud_path for t in await ow.rows(Torrent)]

    @pytest.mark.parametrize("changes, folder", [
        ({"season": 2}, "Bangumi-dev/Show/Season 2"),
        ({"official_title": "Renamed"}, "Bangumi-dev/Renamed/Season 1"),
        ({"year": "2026"}, "Bangumi-dev/Show (2026)/Season 1"),
    ])
    async def test_every_download_of_a_moved_show_names_its_new_folder(self, ow, monkeypatch, changes, folder):
        monkeypatch.setattr(settings.downloader, "path", LIBRARY.strip("/"))
        old = await self.bound(ow, 3)
        await ow.arrive(old, number=4)
        await self.sent(ow)

        assert (await ow.edit(old.torrent, **changes)).status_code == 202
        assert await self.named(ow) == [self.SENT_TO] * 2
        await ow.settle()

        assert [op.state for op in await ow.relocates()] == [OpState.COMMITTED]
        assert await self.named(ow) == [folder] * 2

    async def test_one_sent_before_an_edit_that_moved_no_file_follows_the_next_move(self, ow):
        torrent = await ow.torrent("[A] Show - 03 [1080p].mkv", length=700)
        attempt = await ow.complete(torrent, {"[A] Show - 03 [1080p].mkv": (700, MKV)})
        await self.sent(ow)
        assert (await ow.edit(torrent, season=2)).status_code == 200
        await ow.tidy_attempt(attempt)
        assert ow.names(SEASON_2) == ["Show S02E03.mkv"]

        assert (await ow.edit(torrent, season=3)).status_code == 202
        await ow.settle()

        assert ow.names(f"{LIBRARY}/Show/Season 3") == ["Show S03E03.mkv"]
        assert await self.named(ow) == ["Bangumi-dev/Show/Season 3"]

    async def test_an_old_download_of_a_moved_show_reads_missing_only_once_its_video_is_gone(self, ow, monkeypatch):
        """Its task names a folder, so its files are looked for by name, and
        ``Show - 03`` is not the name of ``Show S02E03.mkv``."""
        await self.bound(ow, 3)
        await self.sent(ow)
        (row,) = await ow.rows(Torrent)
        card = row.bangumi_id
        task = {"id": "task", "phase": "PHASE_TYPE_COMPLETE", "name": row.name, "file_name": "[A] Show - 03",
                "params": {"url": f"magnet:?xt=urn:btih:{row.hash}"}}

        async def none_in(path, raise_on_error=False):
            return []

        async def files_in(path, raise_on_error=False):
            return [TorrentFile(name, 700, name) for name in ow.names(path)]

        pikpak = PikPakDownloader.__new__(PikPakDownloader)
        pikpak._drive = ow.drive
        pikpak._tasks = SimpleNamespace(get_all=AsyncMock(return_value=[task]))
        pikpak._fs = SimpleNamespace(invalidate_path_cache=lambda: None, list_files_in_folder=none_in,
                                     list_direct_files_in_folder=files_in)
        monkeypatch.setattr(torrent_status, "create_downloader", lambda _settings: pikpak)

        async def status() -> str:
            async with ow.session.begin():
                (shown,) = await torrent_status.bangumi_torrent_status(ow.session, card)
            return shown["status"]

        assert await status() == "completed"
        (row,) = await ow.rows(Torrent)
        assert (await ow.edit(row, season=2)).status_code == 202
        await ow.settle()
        assert ow.names(SEASON_2) == ["Show S02E03.mkv"]
        assert await status() == "archived"

        await ow.session.execute(update(CloudFile).values(seen=Seen.CONFIRMED_GONE))
        await ow.session.commit()
        assert await status() == "missing"


class TestOffsetShift:
    async def test_a_shift_inside_one_folder_never_meets_its_own_names(self, ow):
        torrent = await _two_of_one_card(ow)
        ids = {r.seen_name: r.file_id for r in (await ow.official()).values()}
        assert sorted(ids) == ["Show S01E01.mkv", "Show S01E02.mkv"]

        answer = await ow.edit(torrent, offset=1)
        assert answer.status_code == 202, answer
        await ow.settle()

        (op,) = await ow.relocates()
        assert op.state is OpState.COMMITTED, op.error_detail
        assert ow.names(SEASON) == ["Show S01E02.mkv", "Show S01E03.mkv"]
        now = {r.seen_name: r.file_id for r in (await ow.official()).values()}
        assert now == {"Show S01E02.mkv": ids["Show S01E01.mkv"], "Show S01E03.mkv": ids["Show S01E02.mkv"]}
        assert sorted((await ow.slots())) == ["E02", "E03"]
        assert (await ow.card(await ow.card_of(torrent))).offset == 1
        assert not [c for c in ow.drive.write_calls if c[0] == "rename" and "(1)" in str(c[1])]

    async def test_a_shift_stopped_on_a_name_rolls_back_without_meeting_its_own_names(self, ow):
        ow.session.sync_session.autoflush = False
        torrent = await _two_of_one_card(ow)
        ids = {r.seen_name: r.file_id for r in (await ow.official()).values()}
        mine = ow.drive.put_file(ow.folder(SEASON), "Show S01E03.mkv", size=9, mime_type=MKV)
        assert (await ow.edit(torrent, offset=1)).status_code == 202
        await ow.settle()
        (op,) = await ow.relocates()
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, "name_taken"), op.error_detail

        decision = await ow.op("rollback", op.id)

        assert decision.result is Result.ROLLED_BACK, decision
        assert ow.names(SEASON) == ["Show S01E01.mkv", "Show S01E02.mkv", "Show S01E03.mkv"]
        assert ow.drive.live(mine).parent_id == ow.folder(SEASON)
        assert {r.seen_name: r.file_id for r in (await ow.official()).values()} == ids
        assert sorted(await ow.slots()) == ["E01", "E02"]
        assert (await ow.card(await ow.card_of(torrent))).offset == 0
        assert not [c for c in ow.drive.write_calls if c[0] == "rename" and "(1)" in str(c[1])]


class TestNameTaken:
    async def _stopped(self, ow):
        torrent, _ = await ow.placed()
        mine = ow.drive.put_file(ow.make(SEASON_2), "Show S02E03.mkv", size=9, mime_type=MKV)
        answer = await ow.edit(torrent, season=2)
        assert answer.status_code == 202, answer
        await ow.settle()
        (op,) = await ow.relocates()
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, "name_taken")
        assert mine in op.error_detail
        assert (await ow.series()).season == 1
        (item,) = (await ow.attention())["ops"]
        assert (item["purpose"], item["actions"], item["name_taken"]) == ("relocate", ["retry", "rollback"],
                                                                          "Show S02E03.mkv")
        assert (item["relocate"]["to"]["season"], item["relocate"]["total"]) == (2, 2)
        return torrent, op, mine

    async def test_the_owner_clears_the_name_and_retries(self, ow):
        _, op, mine = await self._stopped(ow)
        ow.drive.vanish(mine)

        decision = await ow.op("retry", op.id)

        assert decision.result is Result.DONE, decision
        assert ow.names(SEASON_2) == ["Show S02E03.mkv"]
        assert (await ow.series()).season == 2

    async def test_the_owner_rolls_it_back_and_nothing_of_the_edit_stays(self, ow):
        torrent, op, mine = await self._stopped(ow)
        slot = await ow.slot()

        decision = await ow.op("rollback", op.id)

        assert decision.result is Result.ROLLED_BACK, decision
        assert ow.names(SEASON) == ["Show S01E03.mkv"]
        assert ow.names(SEASON_2) == ["Show S02E03.mkv"]
        assert ow.drive.live(mine).name == "Show S02E03.mkv"
        slot = await ow.slot()
        assert (slot.season, slot.official_name, slot.op_id) == (1, "Show S01E03", None)
        (target,) = await ow.targets()
        assert (target.season_folder_id, target.state) == (ow.folder(SEASON), TargetState.CURRENT)
        assert ((await ow.series()).season, (await ow.card(await ow.card_of(torrent))).offset) == (1, 0)

    async def test_retry_into_a_new_folder_moved_out_of_the_library_stops_before_the_move(self, ow):
        torrent, op, mine = await self._stopped(ow)
        destination = ow.folder(SEASON_2)
        outside = ow.make("Owner files")
        ow.drive.vanish(mine)
        await ow.drive.move(destination, outside)
        (staged,) = await ow.rows(CloudFile, CloudFile.slot_id.is_not(None))
        writes = len(ow.drive.write_calls)

        decision = await ow.op("retry", op.id)

        (after,) = await ow.relocates()
        assert (after.state, after.error_code) == (OpState.NEEDS_OWNER, "destination_moved"), after.error_detail
        assert decision.result is Result.NEEDS_OWNER
        assert ow.drive.live(staged.file_id).parent_id == after.prepared_folder_id
        assert [c for c in ow.drive.write_calls[writes:] if c[0] == "move"] == []
        assert ow.drive.names_in(destination) == []
        assert (await ow.series()).season == 1 and await ow.official() == {}

        await ow.drive.move(destination, ow.folder(f"{LIBRARY}/Show"))
        assert (await ow.op("retry", op.id)).result is Result.DONE
        assert ow.names(SEASON_2) == ["Show S02E03.mkv"] and (await ow.series()).season == 2

    async def test_a_new_folder_moved_away_after_the_last_move_holds_the_commit(self, ow, monkeypatch):
        torrent, _ = await ow.placed()
        assert (await ow.edit(torrent, season=2)).status_code == 202
        moved: list[str] = []
        monkeypatch.setattr(LedgerExecutor, "_destination_held", _late(LedgerExecutor._destination_held, moved, ow))

        await ow.settle()

        (op,) = await ow.relocates()
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, "destination_moved"), op.error_detail
        assert ow.drive.names_in(moved[0]) == ["Show S02E03.mkv"]
        assert ((await ow.series()).season, (await ow.slot()).season) == (1, 1)

    async def test_retry_into_a_trashed_new_folder_stops_and_rolls_back(self, ow):
        torrent, op, _ = await _stopped_on_a_name(ow)
        destination = ow.folder(SEASON_2)
        await ow.drive.trash(destination)
        assert (await ow.drive.stat(destination)).seen is Seen.TRASHED
        assert not (await ow.drive.children(destination)).exhaustive

        await ow.op("retry", op.id)
        await ow.settle()

        (after,) = await ow.relocates()
        assert (after.state, after.error_code) == (OpState.NEEDS_OWNER, "destination_moved"), after.error_detail
        assert ow.drive.names_in(after.prepared_folder_id) == ["Show S02E03.mkv"]
        decision = await ow.op("rollback", op.id)
        assert decision.result is Result.ROLLED_BACK, decision
        assert ow.names(SEASON) == ["Show S01E03.mkv"]
        assert ((await ow.series()).season, (await ow.slot()).season) == (1, 1)

    async def test_retry_while_the_new_folder_is_not_listed_in_full_waits(self, ow):
        torrent, op, _ = await _stopped_on_a_name(ow)
        ow.drive.break_listing(ow.folder(SEASON_2))

        await ow.op("retry", op.id)
        await ow.settle()

        (after,) = await ow.relocates()
        assert (after.state, after.error_code) == (OpState.RUNNING, None), after.error_detail
        assert ow.names(SEASON) == []


def _late(held, moved: list, ow: Mover):
    """``_destination_held`` once the new folder was moved away after the
    last file landed in it, as if the owner moved it right then."""
    async def check(executor, op_id, places):
        if not moved:
            folder = ow.folder(SEASON_2)
            await ow.drive.move(folder, ow.make("Owner files"))
            moved.append(folder)
        return await held(executor, op_id, places)
    return check


class TestOldVideoTheOwnerBound:
    async def test_its_confirmed_scope_follows_it_to_the_new_folder(self, ow):
        old = await ow.old_episode(3)
        assert (await ow.audit(old.slot_id)).code == "candidate"
        assert (await ow.bind(old.slot_id, old.file_id)).result is Result.DONE

        answer = await ow.edit(old.torrent, season=2)
        assert answer.status_code == 202, answer
        await ow.settle()

        (op,) = await ow.relocates()
        assert op.state is OpState.COMMITTED, op.error_detail
        assert ow.names(SEASON_2) == ["Show S02E03.mkv"]
        (bound,) = await ow.bound()
        async with ow.session.begin():
            scope, rules = await approved_scope(ow.session, bound.id, LIBRARY)
        assert (scope.season_folder_id, scope.season_path) == (ow.folder(SEASON_2), SEASON_2)
        assert rules == frozenset({SEASON_2})

    @staticmethod
    async def half_moved(ow: Mover):
        """Two old videos bound, E03 already in Season 2, E04 stopped on
        the owner's file there."""
        first = await ow.old_episode(3)
        second = await ow.old_episode(4)
        for old in (first, second):
            assert (await ow.audit(old.slot_id)).code == "candidate"
            assert (await ow.bind(old.slot_id, old.file_id)).result is Result.DONE
        mine = ow.drive.put_file(ow.make(SEASON_2), "Show S02E04.mkv", size=9, mime_type=MKV)
        assert (await ow.edit(first.torrent, season=2)).status_code == 202
        await ow.settle()
        (op,) = await ow.relocates()
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, "name_taken"), op.error_detail
        assert ow.drive.live(first.file_id).parent_id == ow.folder(SEASON_2)
        return first, second, op, mine

    async def test_one_the_op_put_in_the_new_folder_rolls_back_from_there(self, ow):
        first, second, op, mine = await self.half_moved(ow)

        decision = await ow.op("rollback", op.id)

        assert decision.result is Result.ROLLED_BACK, decision
        assert ow.names(SEASON) == ["Show S01E03.mkv", "Show S01E04.mkv"]
        assert ow.drive.live(first.file_id).parent_id == ow.folder(SEASON)
        assert ow.drive.live(second.file_id).parent_id == ow.folder(SEASON)
        assert ow.names(SEASON_2) == ["Show S02E04.mkv"] and ow.drive.live(mine).name == "Show S02E04.mkv"
        for bound in await ow.bound():
            async with ow.session.begin():
                scope, _ = await approved_scope(ow.session, bound.id, LIBRARY)
            assert (scope.season_folder_id, scope.season_path) == (ow.folder(SEASON), SEASON)

    async def test_one_whose_new_folder_moved_away_is_left_alone_on_a_rollback(self, ow):
        first, second, op, _ = await self.half_moved(ow)
        new = ow.folder(SEASON_2)
        await ow.drive.move(new, ow.make(f"{LIBRARY}/Unrelated"))

        decision = await ow.op("rollback", op.id)

        (after,) = await ow.relocates()
        assert (after.state, after.error_code) == (OpState.NEEDS_OWNER, "left_confirmed_season"), after.error_detail
        assert decision.result is Result.NEEDS_OWNER
        assert ow.drive.live(first.file_id).parent_id == new

    async def test_one_moved_by_someone_else_is_left_alone_on_a_rollback(self, ow):
        first, second, op, _ = await self.half_moved(ow)
        elsewhere = ow.make(f"{LIBRARY}/Unrelated")
        await ow.drive.move(first.file_id, elsewhere)
        writes = len(ow.drive.write_calls)

        decision = await ow.op("rollback", op.id)

        (after,) = await ow.relocates()
        assert after.state is OpState.NEEDS_OWNER and decision.result is Result.NEEDS_OWNER
        assert after.error_code in ("moved_elsewhere", "left_confirmed_season"), after.error_detail
        assert ow.drive.live(first.file_id).parent_id == elsewhere
        assert [c for c in ow.drive.write_calls[writes:] if first.file_id in map(str, c[1])] == []


class TestCrashAfterAnyCall:
    @staticmethod
    async def run_with_crash(ow, crash_at):
        torrent = await _two_of_one_card(ow)
        answer = await ow.edit(torrent, offset=1, season=2)
        assert answer.status_code == 202, answer
        before = len(ow.drive.calls)
        if crash_at:
            ow.drive.crash_after(crash_at)
        await ow.settle(12)
        return len(ow.drive.calls) - before

    async def test_a_clean_run_takes_this_many_calls(self, ow):
        calls = await self.run_with_crash(ow, 0)
        assert 10 < calls < 40, calls

    @pytest.mark.parametrize("crash_at", range(1, 46))
    async def test_a_crash_after_any_call_converges_to_one_committed_move(self, tmp_path, monkeypatch, crash_at):
        async with ledger_session(tmp_path / f"crash{crash_at}.db") as session:
            ow = await _mover(session, monkeypatch)
            await self.run_with_crash(ow, crash_at)
            (op,) = await ow.relocates()
            assert op.state is OpState.COMMITTED, (op.state, op.error_code, op.error_detail)
            assert ow.names(SEASON_2) == ["Show S02E02.mkv", "Show S02E03.mkv"]
            assert ow.names(SEASON) == []
            assert sorted(await ow.slots()) == ["E02", "E03"]
            assert {s.season for s in (await ow.slots()).values()} == {2}
            assert len(await ow.targets()) == 2

    @pytest.mark.parametrize("crash_at", range(1, 31))
    async def test_a_crash_after_any_call_of_a_shift_rollback_converges(self, tmp_path, monkeypatch, crash_at):
        async with ledger_session(tmp_path / f"undo{crash_at}.db") as session:
            ow = await _mover(session, monkeypatch)
            torrent = await _two_of_one_card(ow)
            ow.drive.put_file(ow.folder(SEASON), "Show S01E03.mkv", size=9, mime_type=MKV)
            assert (await ow.edit(torrent, offset=1)).status_code == 202
            await ow.settle()
            (op,) = await ow.relocates()
            op_id = op.id
            ow.drive.crash_after(crash_at)
            try:
                await ow.op("rollback", op_id)
            except Crash:
                await ow.session.rollback()
            await ow.settle(12)
            (op,) = await ow.relocates()
            assert op.state is OpState.ROLLED_BACK, (op.state, op.error_code, op.error_detail)
            assert ow.names(SEASON) == ["Show S01E01.mkv", "Show S01E02.mkv", "Show S01E03.mkv"]
            assert sorted(await ow.slots()) == ["E01", "E02"]


async def _stopped_on_a_name(ow: Mover):
    """A season change stopped ``name_taken`` by the owner's file in the new
    Season folder: the op holds the show until the owner answers."""
    torrent, _ = await ow.placed()
    mine = ow.drive.put_file(ow.make(SEASON_2), "Show S02E03.mkv", size=9, mime_type=MKV)
    assert (await ow.edit(torrent, season=2)).status_code == 202
    await ow.settle()
    (op,) = await ow.relocates()
    assert op.state is OpState.NEEDS_OWNER
    return await ow.torrent_row(inspect(torrent).identity[0]), op, mine


async def _slot(ow: Mover, key: str, season: int = 1, **values) -> EpisodeSlot:
    slot = EpisodeSlot(series_id=(await ow.series()).id, season=season, episode_key=key,
                       official_name=f"Show S{season:02d}{key}", **values)
    ow.session.add(slot)
    await ow.session.commit()
    return slot


class TestRefusals:
    """Each reason a relocate cannot start answers before any cloud write,
    with nothing saved."""

    @staticmethod
    async def refused(ow: Mover, torrent, code: str, status: int, **changes):
        before = ((await ow.series()).season, (await ow.card(await ow.card_of(torrent))).offset,
                  sorted(await ow.slots()), len(await ow.ops()))
        writes = len(ow.drive.write_calls)
        answer = await ow.edit(torrent, **changes)
        assert (answer.status_code, answer.error_type) == (status, code), answer
        after = ((await ow.series()).season, (await ow.card(await ow.card_of(torrent))).offset,
                 sorted(await ow.slots()), len(await ow.ops()))
        assert after == before
        assert ow.drive.write_calls[writes:] == []
        return answer

    async def test_relocating(self, ow):
        torrent, op, _ = await _stopped_on_a_name(ow)
        await self.refused(ow, torrent, "relocating", 409, season=3)

    async def test_op_in_flight(self, ow):
        torrent, _ = await ow.placed()
        stopped = LedgerOp(account_key=ow.drive.account_key, kind=OpKind.PLACE, trigger="owner",
                           state=OpState.NEEDS_OWNER)
        ow.session.add(stopped)
        await ow.session.flush()
        await _slot(ow, "E04", op_id=stopped.id)
        await self.refused(ow, torrent, "op_in_flight", 409, season=2)

    async def test_folder_taken(self, ow):
        torrent, _ = await ow.placed()
        ow.session.add(Series(canonical_title="Other", normalized_title="other", season=2,
                              root_path="Bangumi-dev/Show"))
        await ow.session.commit()
        await self.refused(ow, torrent, "folder_taken", 409, season=2)

    async def test_legacy_unbound(self, ow):
        old = await ow.old_episode(3)
        answer = await self.refused(ow, old.torrent, "legacy_unbound", 422, season=2)
        assert answer.msg_en.startswith("1 episode(s) are videos from before the file ledger")
        assert answer.msg_en.endswith("then change the season. Nothing was saved.")
        assert answer.msg_zh.endswith("之后再修改季度。本次修改未保存。")

    async def test_a_refusal_reads_as_one_sentence(self, ow):
        torrent, _ = await ow.placed()
        answer = await self.refused(ow, torrent, "episode_below_one", 422, offset=-5)
        assert answer.msg_en.startswith("The offset change -5 puts E03 at episode 0 or below")
        assert answer.msg_en.endswith(". Nothing was saved.")

    async def test_unaccounted_downloads(self, ow):
        torrent, _ = await ow.placed()
        bangumi_id = await ow.card_of(torrent)
        ow.session.add(Torrent(bangumi_id=bangumi_id, name="Show 01-12 合集", hash="b" * 40, url="magnet:?x",
                               downloaded=True))
        await ow.session.commit()
        await self.refused(ow, torrent, "unaccounted_downloads", 422, season=2)

    async def test_episode_below_one(self, ow):
        torrent, _ = await ow.placed()
        await self.refused(ow, torrent, "episode_below_one", 422, offset=-3)

    async def test_episode_key_collision(self, ow):
        torrent, _ = await ow.placed()
        await _slot(ow, "E03.0")
        await self.refused(ow, torrent, "episode_key_collision", 422, offset=1)

    async def test_stray_slots(self, ow):
        torrent, _ = await ow.placed()
        await _slot(ow, "E09", season=2)
        await self.refused(ow, torrent, "stray_slots", 422, season=2)

    async def test_offset_shared(self, ow):
        torrent, _ = await ow.placed()
        await ow.placed("[B] Show - 04 [1080p].mkv", group="B")
        await self.refused(ow, torrent, "offset_shared", 422, offset=1)

    async def test_version_conflict_of_the_page(self, ow):
        torrent, _ = await ow.placed()
        await self.refused(ow, torrent, "version_conflict", 409, season=2,
                           series_version=(await ow.series()).version - 1)

    @pytest.mark.parametrize("missing", [("version",), ("series_version",), ("version", "series_version")])
    async def test_a_location_edit_without_the_page_versions_is_stale(self, ow, missing):
        torrent, _ = await ow.placed()
        bangumi_id = await ow.card_of(torrent)
        card = await ow.card(bangumi_id)
        sent = {"version": card.version, "series_version": (await ow.series()).version}
        for name in missing:
            del sent[name]
        for changes in ({"season": 2}, {"offset": 1}, {"official_title": "Renamed"}):
            with checked_entry("relocate-test:versionless"), pytest.raises(ServiceError) as refused:
                await bangumi_rules.update_rule(ow.session, bangumi_id, BangumiUpdate(**changes, **sent))
            assert (refused.value.status_code, refused.value.error_code) == (409, "stale_view")
        assert await ow.relocates() == []
        assert ((await ow.series()).season, (await ow.card(bangumi_id)).offset, ow.names(SEASON_2)) == (1, 0, [])

    async def test_version_conflict_while_the_folder_was_made(self, ow, monkeypatch):
        torrent, _ = await ow.placed()
        made = RelocateService._destination

        async def edited_meanwhile(service, edit, survey):
            async with serialized(ow.session):
                await ow.session.execute(update(Series).values(year=2030))
                await ow.session.commit()
            return await made(service, edit, survey)

        monkeypatch.setattr(RelocateService, "_destination", edited_meanwhile)
        answer = await ow.edit(torrent, season=2)
        assert (answer.status_code, answer.error_type) == (409, "version_conflict")
        assert ((await ow.series()).season, await ow.relocates()) == (1, [])


class TestWhileItMoves:
    async def test_the_tidy_leaves_a_new_episode_in_the_inbox_until_the_commit(self, ow):
        torrent, op, mine = await _stopped_on_a_name(ow)
        _, attempt = await ow.later(torrent, "[A] Show - 04 [1080p].mkv")
        await ow.settle(2)
        assert sorted(await ow.slots()) == ["E03"]
        assert [f.placement for f in await ow.ledger(attempt)] == [Placement.INBOX]

        ow.drive.vanish(mine)
        assert (await ow.op("retry", op.id)).result is Result.DONE
        await ow.settle(2)

        assert ow.names(SEASON_2) == ["Show S02E03.mkv", "Show S02E04.mkv"]
        assert (await ow.slot("E04")).season == 2

    async def test_a_delete_a_disable_with_files_a_merge_and_an_undo_wait(self, ow):
        torrent, op, _ = await _stopped_on_a_name(ow)
        bangumi_id = await ow.card_of(torrent)
        other, _ = await ow.placed("[B] Show - 05 [1080p].mkv", group="B")
        other_id = await ow.card_of(other)
        shown = Shown(cards={bangumi_id: (await ow.card(bangumi_id)).version})
        ow.session.add(BangumiMergeHistory(winner_bangumi_id=bangumi_id, loser_bangumi_id=other_id,
                                           loser_snapshot="{}", moved_torrent_ids="[]", merge_reason="t",
                                           merged_by="owner", merged_at=datetime(2026, 12, 10),
                                           dropped_torrents="[]"))
        await ow.session.commit()
        (history,) = await ow.rows(BangumiMergeHistory)
        with checked_entry("relocate-test:guards"):
            for answer in (await bangumi_rules.delete_rule(ow.session, bangumi_id, False, shown),
                           await bangumi_rules.delete_rules(ow.session, [bangumi_id], True, shown),
                           await bangumi_rules.disable_rule(ow.session, bangumi_id, True, shown),
                           await bangumi_rules.disable_rules(ow.session, [bangumi_id], True, shown)):
                assert (answer.status_code, answer.error_type) == (409, "relocating"), answer
            with pytest.raises(ValueError, match="relocating"):
                await merge_and_commit(ow.session, winner_id=other_id, loser_id=bangumi_id, merge_reason="test",
                                       merged_by="owner")
            with pytest.raises(ValueError, match="relocating"):
                await undo_and_commit(ow.session, history_id=history.id, undone_by="owner")
            disabled = await bangumi_rules.disable_rule(ow.session, bangumi_id, False)
        assert disabled.status_code == 200, disabled
        assert (await ow.card(bangumi_id)).deleted is True
        assert (await ow.relocates())[0].state is OpState.NEEDS_OWNER

    async def test_the_card_list_shows_the_move_while_it_runs(self, ow):
        torrent, _ = await ow.placed()
        bangumi_id = await ow.card_of(torrent)
        before = {c.id: c.model_dump(mode="json") for c in await card_status.list_cards(ow.session)}
        assert "relocating" not in before[bangumi_id]

        ow.drive.put_file(ow.make(SEASON_2), "Show S02E03.mkv", size=9, mime_type=MKV)
        assert (await ow.edit(torrent, season=2)).status_code == 202
        await ow.settle()
        (op,) = await ow.relocates()
        cards = {c.id: c.model_dump(mode="json") for c in await card_status.list_cards(ow.session)}
        moving = cards[bangumi_id]["relocating"]
        assert (moving["op_id"], moving["state"]) == (op.id, "needs_owner")
        assert (moving["from"]["season"], moving["to"]["season"]) == (1, 2)

    async def test_an_unsubscribe_or_a_feed_delete_that_drops_its_files_waits(self, ow):
        torrent, _, _ = await _stopped_on_a_name(ow)
        bangumi_id = await ow.card_of(torrent)
        feed = RSSItem(url="https://mikan.invalid/RSS/Bangumi?bangumiId=1&subgroupid=2", name="Show")
        ow.session.add(feed)
        await ow.session.flush()
        await ow.session.execute(update(Bangumi).where(Bangumi.id == bangumi_id).values(rss_id=feed.id))
        await ow.session.commit()
        feed_id, url = feed.id, feed.url
        writes = len(ow.drive.write_calls)
        with checked_entry("relocate-test:file-deletes"):
            with pytest.raises(CardsHeld) as kept:
                async with removing(ow.session, [bangumi_id]):
                    await bangumi_rules.bury_cards(ow.session, [bangumi_id])
            assert kept.value.answer.error_type == "relocating"
            shown = await shown_now(ow.session, feeds=[feed_id])
            with pytest.raises(CardsHeld):
                await delete_feed(ow.session, feed_id, True, shown)
            with pytest.raises(CardsHeld):
                await delete_feeds(ow.session, [feed_id], True, shown)
            choice = FeedChoice(feed_id, url, await shown_now(ow.session, feeds=[feed_id], change="recreate"))
            with pytest.raises(RecreateRefused) as refused:
                await SeasonCollectorService.subscribe(
                    ow.session, MagicMock(), feed_id, [], delete_files=True, partial=False, expect=choice)
        assert refused.value.error_type == "relocating"
        assert ow.drive.write_calls[writes:] == []
        card = await ow.card(bangumi_id)
        assert (card.deleted, card.rss_id) == (False, feed_id)
        assert (await ow.relocates())[0].state is OpState.NEEDS_OWNER

    async def test_a_feed_delete_that_keeps_the_files_waits_too(self, ow):
        torrent, op, mine = await _stopped_on_a_name(ow)
        bangumi_id = await ow.card_of(torrent)
        feed = RSSItem(url="https://mikan.invalid/RSS/Bangumi?bangumiId=1&subgroupid=2", name="Show")
        ow.session.add(feed)
        await ow.session.flush()
        await ow.session.execute(update(Bangumi).where(Bangumi.id == bangumi_id).values(rss_id=feed.id))
        await ow.session.commit()
        feed_id, op_id = feed.id, op.id
        slots = {key: (s.id, s.season) for key, s in (await ow.slots()).items()}
        with checked_entry("relocate-test:feed-delete-keep-files"):
            shown = await shown_now(ow.session, feeds=[feed_id])
            with pytest.raises(CardsHeld) as refused:
                await delete_feed(ow.session, feed_id, False, shown)
            assert (refused.value.answer.status_code, refused.value.answer.error_type) == (409, "relocating")
            with pytest.raises(CardsHeld):
                await delete_feeds(ow.session, [feed_id], False, shown)
        await ow.session.rollback()
        card = await ow.card(bangumi_id)
        assert (card.deleted, card.rss_id) == (False, feed_id)
        assert len(await ow.rows(RSSItem)) == 1
        assert {key: (s.id, s.season) for key, s in (await ow.slots()).items()} == slots == {"E03": (slots["E03"][0], 1)}

        ow.drive.vanish(mine)
        assert (await ow.op("retry", op_id)).result is Result.DONE
        (done,) = await ow.relocates()
        assert done.state is OpState.COMMITTED
        assert (await ow.series()).season == 2 and ow.names(SEASON_2) == ["Show S02E03.mkv"]
        assert {s.season for s in (await ow.slots()).values()} == {2}


async def clean_once(ow: Mover) -> Relocation:
    """One pass of the old folders' cleanup, by the test's clock."""
    await ow.run(relocate, "clean_old_folders", ow.session, ow.drive, library_path=LIBRARY, now_fn=ow.clock)
    (op,) = await ow.relocates()
    rel = Relocation.read(op.relocation)
    assert rel is not None and rel.cleanup is not None
    return rel


async def clean_old_folder(ow: Mover) -> str:
    """Passes until the cleanup waits for something else than the day between
    its two looks at an empty folder."""
    while True:
        rel = await clean_once(ow)
        if (not rel.cleanup.startswith("pending") or rel.empty_at is None
                or gap_over(datetime.fromisoformat(rel.empty_at), ow.clock.at)):
            return rel.cleanup
        ow.clock.tick(hours=24)


class TestOldFolderCleanup:
    @staticmethod
    async def moved(ow: Mover, **changes) -> LedgerOp:
        torrent, _ = await ow.placed()
        assert (await ow.edit(torrent, **changes)).status_code == 202
        await ow.settle()
        (op,) = await ow.relocates()
        assert op.state is OpState.COMMITTED
        return op

    clean = staticmethod(clean_old_folder)

    @staticmethod
    def trashes(ow: Mover) -> list:
        return [args[0] for name, args in ow.drive.write_calls if name == "trash"]

    async def test_an_empty_old_folder_goes_to_the_trash_once(self, ow):
        await self.moved(ow, season=2)
        old = ow.folder(SEASON)

        assert await self.clean(ow) == "trashed"
        assert ow.drive._stat(old).seen is Seen.TRASHED
        assert ow.folder(SEASON) is None and self.trashes(ow) == [old]
        assert await self.clean(ow) == "trashed"
        assert self.trashes(ow) == [old]

    async def test_a_folder_found_empty_is_looked_at_again_a_day_later_only(self, ow):
        await self.moved(ow, season=2)
        old = ow.folder(SEASON)
        rel = await clean_once(ow)
        assert (rel.cleanup, rel.empty_at) == ("pending:empty_once", ow.clock.at.isoformat())
        ow.clock.tick(hours=23)
        before = len(ow.drive.calls)
        assert (await clean_once(ow)).cleanup == "pending:empty_once"
        assert ow.drive.calls[before:] == [] and self.trashes(ow) == []
        ow.clock.tick(hours=1)
        assert (await clean_once(ow)).cleanup == "trashed"
        assert self.trashes(ow) == [old]

    async def test_a_file_of_the_owner_keeps_it_for_good(self, ow):
        await self.moved(ow, season=2)
        ow.drive.put_file(ow.make(f"{SEASON}/extra"), "notes.ass", size=3)

        assert await self.clean(ow) == "kept:not_empty (1 files: extra/notes.ass)"
        walks = len([c for c in ow.drive.calls if c[0] == "walk"])
        assert await self.clean(ow) == "kept:not_empty (1 files: extra/notes.ass)"
        assert len([c for c in ow.drive.calls if c[0] == "walk"]) == walks
        assert self.trashes(ow) == [] and ow.names(SEASON) == ["extra"]

    async def test_a_walk_that_is_not_full_looks_again_next_tick(self, ow):
        await self.moved(ow, season=2)
        ow.drive.break_listing(ow.folder(SEASON), after=0)

        assert await self.clean(ow) == "pending:listing_incomplete"
        assert self.trashes(ow) == []
        ow.drive.mend_listing(ow.folder(SEASON))
        assert await self.clean(ow) == "trashed"

    async def test_a_trash_not_taken_is_sent_again_once_two_more_looks_found_it_empty(self, ow):
        await self.moved(ow, season=2)
        old = ow.folder(SEASON)
        ow.drive.fail_next_write("noop")

        assert await self.clean(ow) == "pending:trash_sent"
        rel = await clean_once(ow)
        assert (rel.cleanup, rel.empty_at) == ("pending:empty_once", ow.clock.at.isoformat())
        ow.clock.tick(hours=23)
        await clean_once(ow)
        assert self.trashes(ow) == [old]
        ow.clock.tick(hours=1)
        assert (await clean_once(ow)).cleanup == "trashed"
        assert self.trashes(ow) == [old, old] and ow.folder(SEASON) is None

    async def test_a_file_that_came_after_a_trash_not_taken_keeps_the_folder(self, ow):
        await self.moved(ow, season=2)
        old = ow.folder(SEASON)
        ow.drive.fail_next_write("noop")
        assert await self.clean(ow) == "pending:trash_sent"

        ow.drive.put_file(old, "notes.ass", size=3)
        assert await self.clean(ow) == "kept:not_empty (1 files: notes.ass)"
        assert self.trashes(ow) == [old] and ow.names(SEASON) == ["notes.ass"]

    async def test_a_new_title_also_trashes_the_old_show_folder_once_empty(self, ow):
        await self.moved(ow, official_title="Renamed")
        assert await self.clean(ow) == "trashed (old show folder trashed)"
        assert ow.folder(f"{LIBRARY}/Show") is None
        assert ow.names(f"{LIBRARY}/Renamed/Season 1") == ["Renamed S01E03.mkv"]

    async def test_an_old_folder_moved_under_another_folder_is_kept_with_that_folder(self, ow):
        await self.moved(ow, official_title="Renamed")
        old = ow.folder(SEASON)
        other = ow.make(f"{LIBRARY}/Unrelated")
        sibling = ow.make(f"{LIBRARY}/Unrelated/Empty sibling")
        await ow.drive.move(old, other)

        assert await self.clean(ow) == "kept:moved"
        assert self.trashes(ow) == []
        for folder in (old, other, sibling):
            assert ow.drive._stat(folder).seen is Seen.LIVE
        assert await self.clean(ow) == "kept:moved"
        assert self.trashes(ow) == []

    async def test_an_old_show_folder_moved_elsewhere_is_kept(self, ow):
        await self.moved(ow, official_title="Renamed")
        show = ow.folder(f"{LIBRARY}/Show")
        await ow.drive.rename(show, "Show (old)")
        old = ow.folder(f"{LIBRARY}/Show (old)/Season 1")

        assert await self.clean(ow) == "kept:moved"
        assert self.trashes(ow) == []
        assert ow.drive._stat(old).seen is Seen.LIVE and ow.drive._stat(show).seen is Seen.LIVE

    async def test_a_sent_trash_is_not_sent_again_while_the_folder_cannot_be_read(self, ow):
        await self.moved(ow, season=2)
        old = ow.folder(SEASON)
        ow.drive.fail_next_write("noop")

        assert await self.clean(ow) == "pending:trash_sent"
        ow.drive.blind(old, times=2)
        assert await self.clean(ow) == "pending:trash_sent"
        assert await self.clean(ow) == "pending:trash_sent"
        assert self.trashes(ow) == [old]
        assert await self.clean(ow) == "trashed"
        assert self.trashes(ow) == [old, old]

    async def test_a_drive_error_after_the_trash_keeps_it_sent(self, ow, monkeypatch):
        await self.moved(ow, season=2)
        old = ow.folder(SEASON)
        trash = ow.drive.trash

        async def lost_answer(file_id):
            await trash(file_id)
            raise relocate.DriveError("the answer was lost")

        monkeypatch.setattr(ow.drive, "trash", lost_answer)
        ow.drive.fail_next_write("noop")
        assert await self.clean(ow) == "pending:trash_sent"
        assert self.trashes(ow) == [old]
        monkeypatch.setattr(ow.drive, "trash", trash)
        assert await self.clean(ow) == "trashed"
        assert self.trashes(ow) == [old, old]

    async def test_an_offset_shift_inside_one_folder_leaves_it_alone(self, ow):
        torrent = await _two_of_one_card(ow)
        assert (await ow.edit(torrent, offset=1)).status_code == 202
        await ow.settle()
        assert await self.clean(ow) == "same_folder"
        assert self.trashes(ow) == []
