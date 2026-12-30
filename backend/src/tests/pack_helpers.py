"""What the collection (pack) tests share: the owner of a ``Librarian`` with a
show whose episodes play from before the ledger, and a torrent holding the
whole season that PikPak hands over in full or in part."""

from __future__ import annotations

from typing import Optional

from module.domain.ledger_states import AttemptState
from module.domain.models.bangumi import Bangumi
from module.domain.models.torrent import Torrent
from module.repositories.torrent import TorrentRepository
from module.services.inbox_leftovers import InboxLeftovers
from module.services.ledger_center import AttemptActions
from module.services.ledger_ops import Decision
from module.services.pack_actions import (
    Bind,
    EpisodePick,
    PackActions,
    PackItem,
)
from module.services.pack_view import Pack, PackAction, packs
from tests.inbox_helpers import torrent_bytes
from tests.ledger_ops_helpers import MKV
from tests.legacy_binding_helpers import Librarian, Old

NAME = "[A] Show [01-04][1080P HEVC-10bit]"
SIZES = {1: 1100, 2: 1200, 3: 1300, 4: 1400}


def episode_file(number: int) -> str:
    return f"[A] Show - {number:02d} [1080P HEVC-10bit].mkv"


class Packs(Librarian):
    """Every torrent belongs to one rule, so its card counts the show."""

    rule_id: Optional[int] = None

    async def torrent(self, name: str, *args, **kwargs) -> Torrent:
        row = await super().torrent(name, *args, **kwargs)
        if self.rule_id is None:
            self.rule_id = row.bangumi_id
            (await self.rule()).filter = ""
        row.bangumi_id = self.rule_id
        await self.session.commit()
        return row

    async def sent(self, torrent_id: int) -> None:
        """As the dispatch records a send: the row no longer waits."""
        row = await self.torrent_row(torrent_id)
        row.downloaded = True
        await self.session.commit()

    async def card(self) -> tuple[int, int]:
        """The rule's card: ``(episodes, completed)``."""
        cards = await TorrentRepository(self.session).card_episodes([self.rule_id])
        await self.session.commit()
        episodes = cards[self.rule_id].episodes
        return len(episodes), sum(facts.done_since is not None for facts in episodes)

    async def excluded(self, torrent_id: int) -> bool:
        return TorrentRepository.is_excluded(await self.torrent_row(torrent_id))

    async def rule(self) -> Bangumi:
        row = await self.session.get(Bangumi, self.rule_id, populate_existing=True)
        await self.session.commit()
        return row

    def actions(self) -> PackActions:
        attempts = AttemptActions(self.session, self.service, self.tidy)
        return PackActions(self.session, self.tidy.ops, attempts, self.tidy.legacy)

    def leftovers(self) -> InboxLeftovers:
        return InboxLeftovers(self.session, self.tidy.ops, self.service)

    async def decide(self, *items: PackItem) -> list[Decision]:
        actions = self.actions()
        return [await self.run(actions, "run", item) for item in items]

    async def one(self, action: str, pack: Pack, *, trash: bool = True, episodes=()) -> Decision:
        item = PackItem(pack.torrent.id, pack.attempt.id, PackAction[action.upper()],
                        self.confirmed(pack, action, episodes) if trash else None, tuple(episodes))
        (reply,) = await self.decide(item)
        return reply

    def confirmed(self, pack: Pack, action: str, episodes=()) -> frozenset[str]:
        """The files the confirm dialog counts for the trash, of those the
        page is sent (``webui/src/utils/ledger-pack.ts`` ``trashFiles``)."""
        picked = {p.slot_id for p in episodes}
        return frozenset(f.file_id for f in pack.inbox
                         if not f.held and (action == "drop" or (f.spare and f.slot_id not in picked)))

    def picks(self, pack: Pack, numbers, *, bind: bool = True) -> list[EpisodePick]:
        """The confirm dialog's picks of the episodes ``numbers``."""
        picked = []
        for e in pack.episodes:
            if e.number in numbers:
                chosen = Bind(e.bind["member_id"], e.bind["file_id"], e.bind["fingerprint"]) if (
                    bind and e.bind) else None
                picked.append(EpisodePick(e.slot.id, e.member_id, e.slot.version, chosen))
        return picked

    async def old_season(self, numbers=(1, 2, 3, 4)) -> dict[int, Old]:
        """The episodes of ``numbers`` playing since before the ledger, their
        files in the Season folder and their torrents downloaded and renamed
        long ago."""
        old = {}
        for number in numbers:
            old[number] = await self.old_episode(number, size=900 + number,
                                                 name=f"Show S01E{number:02d}.mkv")
            row = await self.torrent_row(old[number].torrent.id)
            row.downloaded, row.renamed_at = True, self.clock().replace(tzinfo=None)
            await self.session.commit()
        return old

    async def pack(self, numbers=(1, 2, 3, 4), *, name: str = NAME) -> Torrent:
        return await self.torrent(name, {episode_file(n): SIZES[n] for n in numbers}, group="P")

    async def another_pack(self, name: str, sizes: dict[str, int]) -> Torrent:
        data, info_hash = torrent_bytes(name, sizes)
        self.torrents[info_hash] = data
        row = Torrent(bangumi_id=self.rule_id, name=name, hash=info_hash,
                      url=f"https://mikan.invalid/Download/{info_hash}.torrent")
        self.session.add(row)
        await self.session.commit()
        return row

    def arrived(self, numbers) -> dict[str, tuple[int, str]]:
        return {episode_file(n): (SIZES[n], MKV) for n in numbers}

    async def full(self, torrent: Torrent, numbers=(1, 2, 3, 4)) -> int:
        """PikPak hands every file over; the tidy runs."""
        attempt_id = await self.complete(torrent, self.arrived(numbers), root_name=torrent.name)
        await self.sent(torrent.id)
        await self.tidy_attempt(attempt_id)
        return attempt_id

    async def partial(self, torrent: Torrent, files: Optional[dict] = None, *, root_name: Optional[str] = None,
                      ticks: int = 4) -> int:
        """PikPak calls the task done with only ``files`` in it (one file of
        a hash name by default, the size of episode 3): the attempt stays
        ``inventorying`` with a listing problem."""
        attempt_id = await self.call("submit", torrent.id)
        await self.sent(torrent.id)
        attempt = await self.attempt(attempt_id)
        files = files if files is not None else {torrent.hash: (SIZES[3], MKV)}
        self.drive.finish_task(attempt.pikpak_task_id, files, root_name=root_name)
        for _ in range(ticks):
            state = await self.call("advance", attempt_id)
            assert state is AttemptState.INVENTORYING, state
            self.clock.tick(hours=1)
        return attempt_id

    async def packs(self) -> list[Pack]:
        found = await packs(self.session)
        await self.session.commit()
        return found

    async def the_pack(self) -> Pack:
        (found,) = await self.packs()
        return found
