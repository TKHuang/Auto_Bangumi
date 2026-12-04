"""What the U5a ledger-op tests share: a ``Tidier`` whose ``LedgerOps``
runs every decision as a checked entry, and later releases of the same rule
(the same group, so a ``v2`` is an upgrade)."""

from __future__ import annotations

from typing import Optional

from module.domain.ledger_states import MemberDisposition
from module.domain.models.episode_version import SlotMember
from module.domain.models.torrent import Torrent
from module.services.ledger_ops import LedgerOps
from tests.inbox_helpers import torrent_bytes
from tests.tidy_helpers import Tidier

MKV = "video/x-matroska"


class Owner(Tidier):
    @property
    def ledger_ops(self) -> LedgerOps:
        return self.tidy.ops

    async def op(self, method: str, *args, **kwargs):
        return await self.run(self.ledger_ops, method, *args, **kwargs)

    async def single(self, name: str = "[A] Show - 03 [1080p].mkv", size: int = 700, mime: str = MKV, *,
                     group: str = "A", salt: str = "", files: Optional[dict] = None) -> tuple[Torrent, int]:
        if files is None:
            torrent = await self.torrent(name, length=size, group=group, salt=salt)
            return torrent, await self.complete(torrent, {name: (size, mime)})
        torrent = await self.torrent(name, {path: size for path, (size, _) in files.items()}, group=group,
                                     salt=salt)
        return torrent, await self.complete(torrent, files, root_name=name)

    async def later(self, first: Torrent, name: str, size: int = 710, mime: str = MKV) -> tuple[Torrent, int]:
        """A later release of ``first``'s rule (same group)."""
        data, info_hash = torrent_bytes(name, length=size, salt=name)
        self.torrents[info_hash] = data
        row = Torrent(bangumi_id=first.bangumi_id, name=name, hash=info_hash,
                      url=f"https://mikan.invalid/Download/{info_hash}.torrent")
        self.session.add(row)
        await self.session.commit()
        return row, await self.complete(row, {name: (size, mime)})

    async def placed(self, name: str = "[A] Show - 03 [1080p].mkv", **kwargs) -> tuple[Torrent, int]:
        torrent, attempt_id = await self.single(name, **kwargs)
        await self.tidy_attempt(attempt_id)
        return torrent, attempt_id

    async def awaiting(self, slot_id: int) -> list[SlotMember]:
        return [m for m in await self.members(SlotMember.slot_id == slot_id)
                if m.disposition is MemberDisposition.AWAITING_OWNER]

    async def slot(self, key: str = "E03"):
        return (await self.slots())[key]
