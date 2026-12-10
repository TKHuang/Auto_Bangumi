"""RELOCATE (Item 37 Wave 2): a card edit of a show's title, season, year or
offset with PikPak opens one op that moves the show's placed files by ID
(first all to the op's ``prepared/`` under their new names, then each into
the new Season folder) and flips the rule, the series and the slots' keys
only in the turn that commits it. Against a SQLite ledger and FakeDrive,
every call a checked entry."""

from __future__ import annotations

import pytest
from sqlalchemy import inspect

from module.concurrency.mutation import checked_entry
from module.conf import settings
from module.domain.ledger_states import OpKind, OpState, Placement, TargetState
from module.domain.models.bangumi import Bangumi
from module.domain.models.ledger import CloudFile, LedgerOp
from module.domain.models.series import Series
from module.domain.relocate import Relocation
from module.models.bangumi import BangumiUpdate
from module.services import bangumi_rules
from module.services.ledger_ops import Result
from module.services.legacy_scope import approved_scope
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
        bangumi_id = await self.card_of(torrent)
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
        (row,) = await self.rows(Series)
        return row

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
        assert (item["kind"], item["actions"], item["name_taken"]) == ("relocate", ["retry", "rollback"],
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
