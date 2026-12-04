"""What the legacy-binding tests share: episodes from before the file ledger
(an official version with no ledger file, or with one migration 0020 carried
over), the files their Season folders hold, and the owner's audit and
confirm as checked entries."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from module.domain.ledger_states import CloudOrigin, FileKind, MemberBinding, Placement
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.ledger import CloudFile, LegacyBindCandidate
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.services import ledger_center
from tests.inbox_helpers import LIBRARY
from tests.ledger_ops_helpers import MKV, Owner
from tests.tidy_helpers import SEASON

READS = {"find_folder", "children", "stat", "walk", "is_under"}


class Old:
    """One episode from before the ledger."""

    def __init__(self, torrent, slot_id: int, member_id: int, file_id: Optional[str]):
        self.torrent = torrent
        self.slot_id = slot_id
        self.member_id = member_id
        self.file_id = file_id


class Librarian(Owner):
    def make(self, path: str) -> str:
        node = ""
        for part in path.strip("/").split("/"):
            node = self.drive._child_named(node, part, folder=True) or self.drive.put_folder(node, part)
        return node

    async def old_episode(self, number: int = 3, *, size: int = 700, file: bool = True,
                          name: Optional[str] = None, recorded: Optional[str] = None) -> Old:
        """Episode ``number`` whose official version recorded no ledger file;
        ``file``: its video sits in the Season folder under ``name``."""
        torrent = await self.torrent(f"[A] Show - {number:02d} [1080p].mkv", length=size, salt=f"old{number}")
        series_id = self._series
        slot = EpisodeSlot(series_id=series_id, season=1, episode_key=f"E{number:02d}",
                           official_name=f"Show S01E{number:02d}")
        self.session.add(slot)
        await self.session.flush()
        member = SlotMember(slot_id=slot.id, torrent_id=torrent.id, file_path="", title_key="show",
                            group_key="a", shape="single", file_size=size, file_state=MemberFileState.READY,
                            cloud_file_id=recorded, first_seen_at=datetime(2026, 1, 1))
        self.session.add(member)
        await self.session.flush()
        slot.active_member_id = member.id
        await self.session.commit()
        file_id = None
        if file:
            file_id = self.drive.put_file(self.make(SEASON), name or f"Show S01E{number:02d}.mkv", size=size,
                                          mime_type=MKV)
        return Old(torrent, slot.id, member.id, file_id)

    async def same_folder_twin(self, old: Old) -> Old:
        """A second series whose rule saves into the same Season folder and
        names the same episode the same way."""
        series = Series(canonical_title="Show again", normalized_title="showagain", season=1,
                        root_path="Bangumi-dev/Show")
        self.session.add(series)
        await self.session.flush()
        rule = Bangumi(series_id=series.id, group_name="twin")
        self.session.add(rule)
        await self.session.flush()
        torrent = Torrent(bangumi_id=rule.id, name="[Twin] Show - 03 [1080p].mkv", hash="f" * 40, url="magnet:?x")
        slot = EpisodeSlot(series_id=series.id, season=1, episode_key="E03", official_name="Show S01E03")
        self.session.add_all([torrent, slot])
        await self.session.flush()
        member = SlotMember(slot_id=slot.id, torrent_id=torrent.id, file_path="", title_key="show",
                            group_key="twin", shape="single", file_size=700, first_seen_at=datetime(2026, 1, 1))
        self.session.add(member)
        await self.session.flush()
        slot.active_member_id = member.id
        await self.session.commit()
        return Old(torrent, slot.id, member.id, old.file_id)

    async def carried_over(self, old: Old, file_id: str) -> int:
        """As migration 0020 left a member that alone had its cloud file id."""
        row = CloudFile(account_key="legacy", file_id=file_id, origin=CloudOrigin.LEGACY_KNOWN,
                        kind=FileKind.VIDEO, slot_id=old.slot_id, placement=Placement.OFFICIAL,
                        seen="not_visible", size=700)
        self.session.add(row)
        await self.session.flush()
        member = await self.session.get(SlotMember, old.member_id)
        member.file_ref, member.binding, member.cloud_file_id = row.id, MemberBinding.VERIFIED, file_id
        await self.session.commit()
        return row.id

    async def arrive(self, old: Old, number: int = 3, version: int = 2, size: int = 710) -> int:
        """A new release of the old episode downloads and is tidied."""
        _, attempt_id = await self.later(old.torrent, f"[A] Show - {number:02d}v{version} [1080p].mkv", size)
        await self.tidy_attempt(attempt_id)
        return attempt_id

    async def audit(self, slot_id: int):
        return await self.run(self.tidy.legacy, "audit", slot_id)

    async def view(self, slot_id: int) -> dict:
        found = await self.run(ledger_center, "episode", self.session, slot_id)
        await self.session.commit()
        return found

    async def bind(self, slot_id: int, file_id: str, *, shown: Optional[dict] = None):
        """The owner confirms ``file_id`` on the page ``shown`` (now, if not given)."""
        shown = shown or await self.view(slot_id)
        binding = shown["legacy_binding"]
        return await self.run(self.tidy.legacy, "confirm", slot_id, binding["member_id"], file_id,
                              binding["audit"]["fingerprint"], shown["slot_version"])

    async def attention(self) -> dict:
        found = await self.run(ledger_center, "attention", self.session)
        await self.session.commit()
        return found

    async def candidates(self) -> list[LegacyBindCandidate]:
        return await self.rows(LegacyBindCandidate)

    async def bound(self) -> list[CloudFile]:
        return await self.rows(CloudFile, CloudFile.origin == CloudOrigin.OWNER_CONFIRMED)

    def listed(self) -> list[str]:
        """The folders listed since the drive was made."""
        return [args[0] for name, args in self.drive.calls if name == "children"]

    def season_id(self, path: str = SEASON) -> str:
        return self.folder(path)


LIBRARY_SEASON_2 = f"{LIBRARY}/Show/Season 2"
