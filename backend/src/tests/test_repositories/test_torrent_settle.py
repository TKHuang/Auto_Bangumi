"""Which torrent rows the settle has to look at, and what marks them."""

from datetime import datetime

import pytest

from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.owed import DownloaderRemoval
from module.domain.models.series import Series
from module.domain.models.torrent import (
    RenameError,
    RenameStatus,
    Torrent,
    TorrentState,
)
from module.repositories.torrent import TorrentRepository

FIRST_THERE = datetime(2026, 1, 1)


class Rows:
    def __init__(self, session):
        self.session = session
        self.repo = TorrentRepository(session)
        self.made = 0

    async def card(self, series: Series | None = None, **columns) -> Bangumi:
        self.made += 1
        if series is None:
            series = Series(canonical_title=f"Show {self.made}", normalized_title=f"show {self.made}", season=1,
                            root_path=f"/lib/Show {self.made}")
            self.session.add(series)
            await self.session.flush()
        card = Bangumi(**{"series_id": series.id, "group_name": "G", "mikan_subgroup_id": self.made} | columns)
        self.session.add(card)
        await self.session.flush()
        return card

    async def torrent(self, card: Bangumi, letter: str, **columns) -> Torrent:
        row = Torrent(**{"bangumi_id": card.id, "name": letter, "url": "u", "hash": letter * 40,
                         "downloaded": True} | columns)
        self.session.add(row)
        await self.session.flush()
        return row

    async def due(self) -> list[str]:
        return [row.torrent.name for row in await self.repo.to_settle()]


@pytest.fixture
def rows(db_session):
    return Rows(db_session)


async def test_what_is_to_settle_is_told_by_the_rename_status_alone(rows):
    card = await rows.card()
    await rows.torrent(card, "a")
    await rows.torrent(card, "b", renamed_at=FIRST_THERE)
    await rows.torrent(card, "c", rename_status=RenameStatus.ERROR)
    await rows.torrent(card, "d", rename_status=RenameStatus.DONE)
    await rows.torrent(card, "e", rename_status=RenameStatus.CONFLICT)
    await rows.torrent(card, "f", state=TorrentState.EXCLUDED)
    await rows.torrent(card, "0", hash=None)

    assert await rows.due() == ["a", "b", "c"]


@pytest.mark.parametrize("off", [{"active": False}, {"deleted": True}])
async def test_a_card_that_is_off_only_keeps_what_was_named_before(rows, off):
    card = await rows.card(**off)
    await rows.torrent(card, "a")
    await rows.torrent(card, "b", renamed_at=FIRST_THERE)

    assert await rows.due() == ["b"]


async def test_a_torrent_that_is_to_be_deleted_is_not_settled(rows):
    card = await rows.card()
    await rows.torrent(card, "a")
    rows.session.add(DownloaderRemoval(info_hash="a" * 40, name="a", folders="[]"))
    await rows.session.flush()

    assert await rows.due() == []


async def test_asking_to_settle_keeps_when_it_was_first_there_and_leaves_replaced_releases(rows):
    card = await rows.card()
    named = await rows.torrent(card, "a", rename_status=RenameStatus.DONE, renamed_at=FIRST_THERE)
    waits = await rows.torrent(card, "b", rename_status=RenameStatus.CONFLICT, rename_conflict_target="x.mkv")
    gone = await rows.torrent(card, "c", rename_status=RenameStatus.DONE, renamed_at=FIRST_THERE)
    not_sent = await rows.torrent(card, "d", downloaded=False)
    slot = EpisodeSlot(series_id=card.series_id, season=1, episode_key="E01", official_name="x")
    rows.session.add(slot)
    await rows.session.flush()
    for torrent_id, state in ((gone.id, MemberFileState.TRASHED), (None, MemberFileState.MISSING)):
        rows.session.add(SlotMember(
            slot_id=slot.id, torrent_id=torrent_id, file_path="", release_version=1, version_marked=False,
            title_key="t", episode_token="01", group_key="g", shape="single", file_state=state,
            first_seen_at=FIRST_THERE))
    await rows.session.flush()

    assert await rows.repo.ask_to_settle([card.id]) == 2

    for row in (named, waits, gone, not_sent):
        await rows.session.refresh(row)
    assert (named.rename_status, named.renamed_at) == (RenameStatus.PENDING, FIRST_THERE)
    assert (waits.rename_status, waits.rename_conflict_target) == (RenameStatus.PENDING, None)
    assert gone.rename_status is RenameStatus.DONE


async def test_of_two_cards_with_one_torrent_the_one_that_named_it_settles_it(rows):
    first, second = await rows.card(), await rows.card()
    other = await rows.torrent(first, "a")
    named = await rows.torrent(second, "a", renamed_at=FIRST_THERE)
    assert (await rows.repo.settlers(["a" * 40]))["a" * 40].torrent is named

    other.rename_status, other.rename_error = RenameStatus.CONFLICT, RenameError.SHARED.value
    await rows.session.flush()
    await rows.repo.release_shared()
    await rows.session.refresh(other)
    assert other.rename_status is RenameStatus.CONFLICT

    named.bangumi_id = None
    await rows.session.flush()
    await rows.repo.release_shared()
    await rows.session.refresh(other)
    assert (other.rename_status, other.rename_error) == (RenameStatus.PENDING, None)


async def test_a_download_that_starts_over_was_never_there(rows):
    card = await rows.card()
    row = await rows.torrent(
        card, "a", rename_status=RenameStatus.CONFLICT, rename_conflict_target="x.mkv",
        rename_error=RenameError.NOT_HELD.value, renamed_at=FIRST_THERE, renamed_file_count=1)

    await rows.repo.queue_again([row.id])
    await rows.session.refresh(row)

    assert (row.downloaded, row.renamed_at, row.renamed_file_count) == (False, None, None)
    assert (row.rename_status, row.rename_conflict_target, row.rename_error) == (RenameStatus.PENDING, None, None)
