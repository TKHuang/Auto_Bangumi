"""When the torrent of a collection is marked renamed (``rename_status``,
``renamed_file_count``): never while a replace or place of the same download is
unfinished, and always once the last of them ended, however it ended."""

from __future__ import annotations

import pytest

from module.domain.ledger_states import AttemptState, OpState, Placement
from module.domain.models.ledger import DownloadAttempt
from module.domain.models.torrent import RenameStatus
from module.repositories.torrent import TorrentRepository
from module.services.ledger_ops import Result
from tests.inbox_helpers import ledger_session
from tests.pack_helpers import Packs, episode_file
from tests.test_ledger.test_lost_ledger_writes import heal, kept, lose, trashes
from tests.tidy_helpers import SEASON

ALL = (1, 2, 3, 4)


class Season(Packs):
    """Four old episodes and a collection of the four, waiting for the owner."""

    async def begin(self, old=ALL) -> None:
        self.old = {n: o.file_id for n, o in (await self.old_season(old)).items()}
        self.torrent_id = (torrent := await self.pack()).id
        self.attempt_id = await self.full(torrent)
        self.slot_ids = {n: (await self.slot(f"E{n:02d}")).id for n in ALL}
        files = {r.source_rel_path.rsplit("/", 1)[-1]: r for r in await self.ledger(self.attempt_id)}
        self.new = {n: kept(files[episode_file(n)], "file_id") for n in ALL}

    async def replace(self, numbers=ALL):
        pack = await self.the_pack()
        return await self.one("replace", pack, episodes=self.picks(pack, numbers))

    async def done(self):
        """The files the torrent counts once it is marked renamed, else None."""
        row = await self.torrent_row(self.torrent_id)
        assert (row.rename_status is RenameStatus.DONE) == (row.renamed_at is not None)
        return row.renamed_file_count if row.renamed_at is not None else None

    async def stopped(self) -> list[int]:
        return [o.id for o in await self.ops() if o.state is OpState.NEEDS_OWNER]

    async def answer(self, method: str, number: int):
        (member,) = await self.awaiting(self.slot_ids[number])
        return await self.op(method, self.slot_ids[number], member.id, None)

    async def replace_all_but(self, number: int) -> None:
        """Every episode goes in but this one: a file of the owner's takes its
        name while the old video is out, so it is put back and waits again."""
        planted = []

        def take_name(name, args):
            if name == "move" and args[0] == self.old[number] and not planted:
                planted.append(self.drive.put_file(self.folder(SEASON), f"Show S01E{number:02d}.mkv", size=3))

        self.drive.on_call = take_name
        await self.replace()
        self.drive.on_call = None
        (op_id,) = await self.stopped()
        assert await self.done() is None
        self.drive.vanish(planted[0])
        assert (await self.op("retry", op_id)).result is Result.ROLLED_BACK
        assert await self.done() is None and len(await self.awaiting(self.slot_ids[number])) == 1


@pytest.fixture
async def season(tmp_path):
    async with ledger_session(tmp_path / "season.db") as session:
        yield Season(session)


LOST = {
    "the new video's place": ("cloud_file", "OLD.id = {new} AND OLD.placement = 'prepared'"),
    "the sent mark": ("ledger_step", "NEW.state = 'sent' AND NEW.to_placement = 'official' "
                                     "AND NEW.target_slot_id = {slot}"),
    "only the claim": ("cloud_file", "OLD.id = {new} AND OLD.op_id IS NOT NULL AND NEW.op_id IS NULL"),
}


@pytest.mark.parametrize("table,when", LOST.values(), ids=LOST)
async def test_a_stopped_episode_keeps_the_pack_undone_until_its_retry(season, table, when):
    await season.begin()
    await lose(season, table, when.format(new=season.new[2].id, slot=season.slot_ids[2]))
    assert (await season.replace()).code == "partial"
    writes = len(season.drive.write_calls)
    assert await season.done() is None
    for _ in range(3):
        await season.tidy_pass()
        await season.service.clean_inbox_folders()
    # Nothing else reads the mark: no file moves, nothing is sent again and the card counts the same.
    assert await season.done() is None and len(season.drive.write_calls) == writes and not trashes(season)
    assert await TorrentRepository(season.session).sendable_with_owner(season.torrent_id) is None
    assert await season.card() == (4, 4)
    await heal(season)
    (op_id,) = await season.stopped()
    assert (await season.op("retry", op_id)).result is Result.DONE
    assert await season.done() == 4 and await season.card() == (4, 4)


async def test_the_pack_is_done_only_after_the_last_of_two_stopped_episodes(season):
    await season.begin()
    await lose(season, "cloud_file", f"OLD.id IN ({season.new[2].id}, {season.new[3].id}) "
                                     "AND OLD.placement = 'prepared'")
    await season.replace()
    second, third = await season.stopped()
    await heal(season)
    assert (await season.op("retry", second)).result is Result.DONE
    assert await season.done() is None
    assert (await season.op("retry", third)).result is Result.DONE
    assert await season.done() == 4


@pytest.mark.parametrize("answer,count", [("replace", 4), ("reject", 3)])
async def test_an_episode_put_back_waits_for_the_owner_then_the_pack_is_done(season, answer, count):
    await season.begin()
    await season.replace_all_but(2)
    assert (await season.answer(answer, 2)).result is Result.DONE
    assert await season.done() == count and await season.card() == (4, 4)


async def test_a_rollback_with_nothing_left_waiting_ends_the_pack(season):
    """The new video is gone and the old one is back: no later op would mark it."""
    await season.begin()

    def lose_new(name, args):
        if name == "move" and args[0] == season.old[2]:
            season.drive.nodes[season.new[2].file_id].trashed = True

    season.drive.on_call = lose_new
    await lose(season, "cloud_file", "OLD.file_id = '%s' AND OLD.op_id IS NOT NULL AND NEW.op_id IS NULL"
               % season.old[2])
    await season.replace()
    season.drive.on_call = None
    (op_id,) = await season.stopped()
    assert await season.done() is None
    await heal(season)
    assert (await season.op("retry", op_id)).op_state == "rolled_back"
    assert season.drive.path_of(season.old[2]) == f"{SEASON}/Show S01E02.mkv"
    assert await season.done() == 3


async def test_a_stopped_place_of_the_same_pack_holds_it_until_the_owner_discards_it(season):
    season.drive.put_file(await season.drive.ensure_folder(SEASON), "Show S01E04.mkv", size=5)
    await season.begin(old=(1, 2, 3))
    (op_id,) = await season.stopped()
    await season.replace((1, 2, 3))
    assert await season.done() is None
    assert (await season.op("discard", op_id)).result is Result.DONE
    (gone,) = [f for f in await season.ledger(season.attempt_id) if f.id == season.new[4].id]
    assert gone.placement is Placement.TRASH and await season.done() == 3


async def test_a_pack_with_only_some_episodes_taken_is_done_with_those(season):
    await season.begin()
    await season.replace((1, 2))
    assert await season.done() == 2


async def test_a_pack_rejected_whole_is_never_done(season):
    await season.begin()
    for number in ALL:
        assert (await season.answer("reject", number)).result is Result.DONE
    assert await season.done() is None


@pytest.mark.parametrize("newer", [
    None, AttemptState.DOWNLOADING, AttemptState.COMPLETE, AttemptState.FAILED, AttemptState.ABANDONED])
async def test_a_reject_never_marks_a_pack_that_is_downloaded_again(season, newer):
    """``newer``: the later download's state, None while it is only queued.
    One that failed or was given up is still the one the torrent is about."""
    await season.begin()
    await season.replace_all_but(2)
    torrent = await season.torrent_row(season.torrent_id)
    torrent.downloaded = newer is not None
    if newer is not None:
        first = await season.attempt(season.attempt_id)
        season.session.add(DownloadAttempt(account_key=first.account_key, torrent_id=torrent.id,
                                           info_hash=first.info_hash, state=newer))
    await season.session.commit()
    assert (await season.answer("reject", 2)).result is Result.DONE
    assert await season.done() is None
