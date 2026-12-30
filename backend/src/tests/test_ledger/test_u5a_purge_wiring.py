"""A PikPak card deleted with its files goes to the ledger's PURGE: only
the ledger files of its torrents are trashed, by file ID; the owner's files
in the Season folder, and a file the owner moved out of the library, are
never touched. No write looks a file up by its name or path (#2)."""

from __future__ import annotations

import pathlib
from unittest.mock import MagicMock

import pytest

from module.concurrency.mutation import checked_entry, downloader_lane
from module.conf import settings
from module.domain.ledger_states import OpKind, OpState, Placement, StepState
from module.domain.models.bangumi import Bangumi
from module.domain.models.ledger import CloudFile
from module.services import bangumi_rules, download_removal
from module.services.ledger_executor import LedgerExecutor
from module.services.ledger_ops import Result
from module.services.shown import shown_now
from tests.inbox_helpers import INBOX, LIBRARY, ledger_session
from tests.ledger_ops_helpers import Owner
from tests.tidy_helpers import SEASON


@pytest.fixture
async def ow(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)
    async with ledger_session(tmp_path / "purge.db") as session:
        owner = Owner(session)
        monkeypatch.setattr(download_removal, "ledger_drive", lambda _config: owner.drive)
        monkeypatch.setattr(bangumi_rules, "create_downloader", lambda _config: MagicMock())
        yield owner


class TestRc02NoLookupByName:
    def test_no_lookup_of_a_file_by_name_or_path_is_left(self):
        root = pathlib.Path(__file__).resolve().parents[2] / "module"
        offenders = [str(p) for p in root.rglob("*.py")
                     if "find_file_or_folder_id_by_name" in p.read_text() or "resolve_file_id" in p.read_text()]
        assert offenders == []


async def test_deleting_a_card_with_its_files_purges_only_its_ledger_files(ow):
    torrent, _ = await ow.placed()
    _, a4 = await ow.single("[A] Show - 04 [1080p].mkv")
    await ow.tidy_attempt(a4)
    season = ow.folder(SEASON)
    manual = ow.drive.put_file(season, "Show S01E03.mine.ass", size=5)
    shown = await shown_now(ow.session, cards=[torrent.bangumi_id])
    await ow.session.commit()
    with checked_entry("api: delete rule"):
        response = await bangumi_rules.delete_rule(ow.session, torrent.bangumi_id, True, shown)
    assert response.status, response
    assert sorted(ow.names(SEASON)) == ["Show S01E03.mine.ass", "Show S01E04.mkv"]
    assert manual not in {a[0] for n, a in ow.drive.write_calls if n == "trash"}
    assert await ow.session.get(Bangumi, torrent.bangumi_id) is None
    (op,) = [op for op in await ow.ops() if op.kind is OpKind.PURGE]
    assert op.state is OpState.COMMITTED


async def test_a_purge_skips_a_file_the_owner_moved_out_of_the_library(ow):
    torrent, attempt = await ow.placed()
    (row,) = await ow.ledger(attempt)
    season = row.seen_parent_id
    personal = await ow.drive.ensure_folder("/Personal")
    with checked_entry("owner"):
        async with downloader_lane():
            await ow.drive.move(row.file_id, personal)
    decision = await ow.op("purge", [torrent.id])
    assert decision.result is Result.DONE
    assert ow.drive.path_of(row.file_id) == f"/Personal/{row.seen_name}"
    assert not [a for n, a in ow.drive.write_calls if n == "trash"]
    op = (await ow.ops())[-1]
    (step,) = await ow.steps(op.id)
    assert step.state is StepState.SKIPPED and step.detail.startswith("moved_elsewhere")
    (row,) = await ow.rows(CloudFile, CloudFile.id == row.id)
    assert row.placement is Placement.OFFICIAL and row.seen_parent_id == season != personal


async def test_a_purge_the_drive_cannot_finish_goes_on_without_the_card(ow, monkeypatch):
    torrent, attempt = await ow.placed()
    ow.drive.ghost_after_trash = (99, "live")
    use_drive_of(ow, monkeypatch)
    with checked_entry("api: delete rule"):
        response = await bangumi_rules.delete_rule(
            ow.session, torrent.bangumi_id, True, await _shown(ow, torrent.bangumi_id))
    assert response.status and "still on its way out" in response.msg_en
    assert await ow.session.get(Bangumi, torrent.bangumi_id) is None
    (op,) = [op for op in await ow.ops() if op.kind is OpKind.PURGE]
    assert op.state is OpState.RUNNING
    ow.drive.ghost_after_trash = None
    ow.drive._ghosts.clear()
    await ow.tidy_pass()
    (op,) = [op for op in await ow.ops() if op.kind is OpKind.PURGE]
    assert op.state is OpState.COMMITTED


def use_drive_of(ow, monkeypatch) -> None:
    """A delete of a card purges on the test's drive, without real sleeps."""
    monkeypatch.setattr(settings.downloader, "type", "pikpak")
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.downloader, "inbox_path", INBOX)
    monkeypatch.setattr(download_removal, "ledger_drive", lambda _config: ow.drive)
    monkeypatch.setitem(LedgerExecutor.__init__.__kwdefaults__, "sleep", ow._sleep)


async def _shown(ow, card):
    shown = await shown_now(ow.session, cards=[card])
    await ow.session.commit()
    return shown
