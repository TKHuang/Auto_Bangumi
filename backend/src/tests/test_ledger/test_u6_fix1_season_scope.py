"""U6 fix 1: an old video the owner bound stays within the season scope the
confirm approved (the account, the Season folder by its ID, the path the
audit read it at, the rules naming that path alone). A Season folder renamed
or moved whole keeps its ID and its files' parent IDs, so the confirm and
every op that would touch the video later read the folder up its parent
chain by IDs before any cloud write. FakeDrive only; each test asserts what
was bound and every write the drive saw."""

from __future__ import annotations

import pytest
from sqlalchemy import update

from module.domain.ledger_states import OpState, Placement, StepState
from module.domain.legacy_binding import (
    FolderChain,
    OutOfScope,
    SeasonScope,
    out_of_scope,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.ledger import CloudFile, LedgerStep
from module.domain.models.torrent import Torrent
from module.services.ledger_executor import LEFT_SCOPE
from module.services.ledger_ops import Result
from tests.fake_drive import Crash
from tests.inbox_helpers import LIBRARY, ledger_session, torrent_bytes
from tests.ledger_ops_helpers import MKV
from tests.legacy_binding_helpers import Librarian
from tests.tidy_helpers import SEASON

MOVES = {"move", "rename", "trash", "untrash"}


@pytest.fixture
async def lib(tmp_path):
    async with ledger_session(tmp_path / "u6-scope.db") as session:
        yield Librarian(session)


def file_writes(lib, mark: int) -> list:
    return [call for call in lib.drive.write_calls[mark:] if call[0] in MOVES]


def _same_season(lib, old):
    pass


def _file_moved_out(lib, old):
    lib.drive.nodes[old.file_id].parent_id = lib.make(f"{LIBRARY}/Show/Elsewhere")


def _season_renamed(lib, old):
    lib.drive.nodes[lib.season_id()].name = "Season 2"


def _season_moved_whole(lib, old):
    season = lib.season_id()
    lib.drive.nodes[season].parent_id = lib.make(f"{LIBRARY}/Show (old)")


CHANGES = [_file_moved_out, _season_renamed, _season_moved_whole]


async def _rules_to(lib, path: str) -> None:
    await lib.session.execute(update(Bangumi).values(path_override=path))
    await lib.session.commit()


class TestScopeJudge:
    SCOPE = SeasonScope("acc", SEASON, "D1")
    RULES = {SEASON}

    def chain(self, *names_and_ids) -> FolderChain:
        return FolderChain(tuple(names_and_ids))

    def season(self, name: str = "Season 1", folder_id: str = "D1", parent: str = "Show") -> FolderChain:
        return self.chain(("R", "Bangumi-dev"), ("S", parent), (folder_id, name))

    def judge(self, chain, *, scope=SCOPE, account="acc", rules=None, shelf=False):
        return out_of_scope(scope, account_key=account, rule_paths=self.RULES if rules is None else rules,
                            chain=chain, shelf=shelf)

    def test_the_approved_folder_at_the_approved_path_is_in_scope(self):
        assert self.judge(self.season()) is None
        shelf = FolderChain((*self.season().links, ("V", ".versions")))
        assert self.judge(shelf, shelf=True) is None

    @pytest.mark.parametrize("chain, shelf, reason", [
        ("renamed", False, OutOfScope.SEASON_MOVED),
        ("moved_whole", False, OutOfScope.SEASON_MOVED),
        ("same_name_elsewhere", False, OutOfScope.LEFT_SEASON),
        ("unreadable", False, OutOfScope.NOT_VISIBLE),
        ("broken", False, OutOfScope.LEFT_SEASON),
        ("official_on_shelf", False, OutOfScope.LEFT_SEASON),
        ("shelf_not_versions", True, OutOfScope.LEFT_SEASON),
    ])
    def test_anything_else_is_out(self, chain, shelf, reason):
        chains = {
            "renamed": self.season(name="Season 2"),
            "moved_whole": self.season(parent="Show (old)"),
            "same_name_elsewhere": self.season(folder_id="D2"),
            "unreadable": None,
            "broken": FolderChain(self.season().links, broken=True),
            "official_on_shelf": FolderChain((*self.season().links, ("V", ".versions"))),
            "shelf_not_versions": FolderChain((*self.season().links, ("X", "extras"))),
        }
        assert self.judge(chains[chain], shelf=shelf) is reason

    def test_the_account_the_rules_and_a_missing_scope_are_checked_first(self):
        assert self.judge(self.season(), account="other") is OutOfScope.ACCOUNT_CHANGED
        assert self.judge(self.season(), rules={SEASON, f"{LIBRARY}/Show/S1"}) is OutOfScope.RULES_CHANGED
        assert self.judge(self.season(), rules=set()) is OutOfScope.RULES_CHANGED
        assert self.judge(self.season(), scope=None) is OutOfScope.SCOPE_UNKNOWN
        assert self.judge(None, account="other") is OutOfScope.ACCOUNT_CHANGED


class TestTheConfirm:
    @pytest.mark.parametrize("change", [_season_renamed, _season_moved_whole], ids=lambda f: f.__name__.strip("_"))
    @pytest.mark.parametrize("when", ["season_read", "file_read"])
    async def test_a_season_folder_renamed_or_moved_whole_during_the_confirm_binds_nothing(self, lib, change, when):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        shown = await lib.view(old.slot_id)
        season = lib.season_id()
        watched = season if when == "season_read" else old.file_id

        def on_call(name, args):
            if name == "stat" and args == (watched,):
                lib.drive.on_call = None
                change(lib, old)

        lib.drive.on_call = on_call
        mark = len(lib.drive.write_calls)
        decision = await lib.bind(old.slot_id, old.file_id, shown=shown)
        assert decision.result is Result.CONFLICT, decision
        assert decision.code == ("listing_changed" if when == "season_read" else "season_folder_moved"), decision
        assert lib.drive.write_calls[mark:] == []
        assert await lib.bound() == []

    async def test_a_folder_renamed_with_its_rule_after_the_audit_binds_nothing(self, lib):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        shown = await lib.view(old.slot_id)
        _season_renamed(lib, old)
        await _rules_to(lib, f"{LIBRARY}/Show/Season 2")
        decision = await lib.bind(old.slot_id, old.file_id, shown=shown)
        assert (decision.result, decision.code) == (Result.CONFLICT, "listing_changed"), decision
        assert await lib.bound() == [] and lib.drive.write_calls == []

    async def test_the_same_season_still_binds(self, lib):
        old = await lib.old_episode()
        await lib.audit(old.slot_id)
        decision = await lib.bind(old.slot_id, old.file_id)
        assert decision.result is Result.DONE, decision
        assert [r.file_id for r in await lib.bound()] == [old.file_id]
        assert lib.drive.write_calls == []


async def _bound(lib, *, arrive: bool = False):
    old = await lib.old_episode()
    if arrive:
        await lib.arrive(old)
    else:
        await lib.audit(old.slot_id)
    decision = await lib.bind(old.slot_id, old.file_id)
    assert decision.result is Result.DONE, decision
    return old


class TestDeletingTheCard:
    @pytest.mark.parametrize("change", CHANGES, ids=lambda f: f.__name__.strip("_"))
    async def test_a_bound_video_out_of_its_season_is_left_to_the_owner(self, lib, change):
        old = await _bound(lib)
        change(lib, old)
        mark = len(lib.drive.write_calls)
        decision = await lib.op("purge", [old.torrent.id])
        assert decision.result is Result.DONE, decision
        assert lib.drive.write_calls[mark:] == []
        assert not lib.drive.nodes[old.file_id].trashed
        (step,) = await lib.rows(LedgerStep)
        assert step.state is StepState.SKIPPED
        assert step.detail.startswith(LEFT_SCOPE), step.detail

    async def test_rules_changed_after_the_confirm_leave_it_too(self, lib):
        old = await _bound(lib)
        await _rules_to(lib, f"{LIBRARY}/Show/Season 1 (new)")
        mark = len(lib.drive.write_calls)
        decision = await lib.op("purge", [old.torrent.id])
        assert decision.result is Result.DONE, decision
        assert lib.drive.write_calls[mark:] == [] and not lib.drive.nodes[old.file_id].trashed
        (step,) = await lib.rows(LedgerStep)
        assert step.detail.startswith(f"{LEFT_SCOPE}: season_rules_changed"), step.detail

    async def test_a_season_folder_that_cannot_be_read_waits(self, lib):
        old = await _bound(lib)
        lib.drive.blind(lib.season_id(), 10)
        mark = len(lib.drive.write_calls)
        decision = await lib.op("purge", [old.torrent.id])
        assert decision.result is Result.WAITING, decision
        assert lib.drive.write_calls[mark:] == [] and not lib.drive.nodes[old.file_id].trashed

    async def test_in_its_own_season_it_is_trashed(self, lib):
        old = await _bound(lib)
        mark = len(lib.drive.write_calls)
        decision = await lib.op("purge", [old.torrent.id])
        assert decision.result is Result.DONE, decision
        assert lib.drive.write_calls[mark:] == [("trash", (old.file_id,))]


class TestReplacingIt:
    @pytest.mark.parametrize("change", CHANGES, ids=lambda f: f.__name__.strip("_"))
    async def test_a_replace_is_refused_before_any_write(self, lib, change):
        old = await _bound(lib, arrive=True)
        shown = await lib.view(old.slot_id)
        (waiting,) = shown["awaiting"]
        change(lib, old)
        where = lib.drive.path_of(old.file_id)
        mark = len(lib.drive.write_calls)
        decision = await lib.op("replace", old.slot_id, waiting["member_id"], shown["slot_version"])
        assert (decision.result, decision.code) == (Result.REFUSED, LEFT_SCOPE), decision
        assert lib.drive.write_calls[mark:] == []
        assert lib.drive.path_of(old.file_id) == where and await lib.ops() == []

    async def test_a_change_after_the_check_stops_the_op_before_any_file_moves(self, lib):
        old = await _bound(lib, arrive=True)
        shown = await lib.view(old.slot_id)
        (waiting,) = shown["awaiting"]

        def on_call(name, args):
            if name == "create_child_folder":
                lib.drive.on_call = None
                _season_renamed(lib, old)

        lib.drive.on_call = on_call
        mark = len(lib.drive.write_calls)
        decision = await lib.op("replace", old.slot_id, waiting["member_id"], shown["slot_version"])
        assert (decision.result, decision.code) == (Result.NEEDS_OWNER, LEFT_SCOPE), decision
        assert file_writes(lib, mark) == []
        assert lib.drive.path_of(old.file_id) == f"{LIBRARY}/Show/Season 2/Show S01E03.mkv"
        (op,) = await lib.ops()
        assert (op.state, op.error_code) == (OpState.NEEDS_OWNER, LEFT_SCOPE)

    async def test_in_its_own_season_the_owner_replaces_it(self, lib):
        old = await _bound(lib, arrive=True)
        shown = await lib.view(old.slot_id)
        (waiting,) = shown["awaiting"]
        decision = await lib.op("replace", old.slot_id, waiting["member_id"], shown["slot_version"])
        assert decision.result is Result.DONE, decision
        assert lib.drive.path_of(old.file_id) == f"{SEASON}/.versions/Show S01E03 - Previous.mkv"


class TestOnTheShelf:
    async def _shelved(self, lib):
        old = await _bound(lib, arrive=True)
        shown = await lib.view(old.slot_id)
        (waiting,) = shown["awaiting"]
        assert (await lib.op("replace", old.slot_id, waiting["member_id"], shown["slot_version"])).result is Result.DONE
        return old, await lib.view(old.slot_id)

    @pytest.mark.parametrize("action", ["switch", "reject"])
    @pytest.mark.parametrize("change", [_season_renamed, _season_moved_whole], ids=lambda f: f.__name__.strip("_"))
    async def test_switching_back_or_rejecting_it_is_refused(self, lib, action, change):
        old, shown = await self._shelved(lib)
        (shelved,) = shown["shelf"]
        assert shelved["file"]["file_id"] == old.file_id
        change(lib, old)
        mark, ops = len(lib.drive.write_calls), len(await lib.ops())
        decision = await lib.op(action, old.slot_id, shelved["member_id"], shown["slot_version"])
        assert (decision.result, decision.code) == (Result.REFUSED, LEFT_SCOPE), decision
        assert lib.drive.write_calls[mark:] == [] and len(await lib.ops()) == ops

    async def test_in_its_own_season_it_switches_back(self, lib):
        old, shown = await self._shelved(lib)
        (shelved,) = shown["shelf"]
        decision = await lib.op("switch", old.slot_id, shelved["member_id"], shown["slot_version"])
        assert decision.result is Result.DONE, decision
        assert lib.drive.path_of(old.file_id) == f"{SEASON}/Show S01E03.mkv"
        (row,) = await lib.bound()
        assert row.placement is Placement.OFFICIAL


async def test_an_op_resumed_after_the_folder_moved_sends_nothing_of_it(lib):
    """A card delete opened in scope and cut off before its first write: the
    next pass reads the scope again."""
    old = await _bound(lib)
    lib.drive.crash_after(1)
    with pytest.raises(Crash):
        await lib.op("purge", [old.torrent.id])
    await lib.session.rollback()
    (op,) = await lib.ops()
    _season_renamed(lib, old)
    mark = len(lib.drive.write_calls)
    await lib.settle()
    assert lib.drive.write_calls[mark:] == [] and not lib.drive.nodes[old.file_id].trashed
    (step,) = await lib.rows(LedgerStep)
    assert step.state is StepState.SKIPPED and step.detail.startswith(f"{LEFT_SCOPE}: season_folder_moved")


async def _release(lib, old, video_name: str, files: dict) -> int:
    """A later torrent of the same rule with these files, finished and tidied."""
    sizes = {path: size for path, (size, _) in files.items()}
    data, info_hash = torrent_bytes(video_name, sizes, salt=video_name)
    lib.torrents[info_hash] = data
    row = Torrent(bangumi_id=old.torrent.bangumi_id, name=video_name, hash=info_hash,
                  url=f"https://mikan.invalid/Download/{info_hash}.torrent")
    lib.session.add(row)
    await lib.session.commit()
    attempt_id = await lib.complete(row, files, root_name=video_name)
    await lib.tidy_attempt(attempt_id)
    return attempt_id


class TestAnOldSubtitleIsShownNeverTaken:
    async def test_the_page_says_where_it_stays_and_what_it_blocks(self, lib):
        old = await lib.old_episode()
        old_sub = lib.drive.put_file(lib.season_id(), "Show S01E03.zh.ass", size=7)
        video = "[A] Show - 03v2 [1080p].mkv"
        await _release(lib, old, video, {video: (710, MKV), "[A] Show - 03v2 [1080p].zh.ass": (21, "text/plain")})
        assert (await lib.view(old.slot_id))["legacy_subtitles"] is None
        assert (await lib.bind(old.slot_id, old.file_id)).result is Result.DONE
        page = await lib.view(old.slot_id)
        assert page["legacy_subtitles"]["official"] is True
        assert page["legacy_subtitles"]["season_path"] == SEASON
        assert page["legacy_subtitles"]["files"] == [{"file_id": old_sub, "name": "Show S01E03.zh.ass", "size": 7}]
        assert await lib.rows(CloudFile, CloudFile.file_id == old_sub) == []

        (waiting,) = page["awaiting"]
        assert (await lib.op("replace", old.slot_id, waiting["member_id"], page["slot_version"])).result is Result.DONE
        after = await lib.view(old.slot_id)
        assert after["legacy_subtitles"]["official"] is False
        (item,) = (await lib.attention())["subtitles"]
        (blocked,) = [f["blocked_by"] for f in item["files"]]
        assert blocked == {"name": "Show S01E03.zh.ass", "file_id": old_sub, "in_ledger": False}
        await lib.op("retry_subtitles", old.slot_id)
        assert lib.drive.path_of(old_sub) == f"{SEASON}/Show S01E03.zh.ass"
        assert [call for call in lib.drive.write_calls if old_sub in call[1]] == []
        assert await lib.rows(CloudFile, CloudFile.file_id == old_sub) == []

    async def test_an_episode_bound_with_no_subtitle_beside_it_says_nothing(self, lib):
        old = await _bound(lib)
        assert (await lib.view(old.slot_id))["legacy_subtitles"] is None
