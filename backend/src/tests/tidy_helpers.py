"""What the tidy and executor tests share: the inbox helpers' database,
FakeDrive and torrents, plus a ``TidyService`` whose executor never sleeps
(it notes each delay) and whose every call runs as a checked entry, so
``AB_STRICT_MUTATIONS`` fails a write outside the queue or a drive change
outside the lane."""

from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import checked_entry
from module.domain.ledger_states import AttemptState
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import CloudFile, LedgerOp, LedgerStep, OfficialTarget
from module.domain.models.torrent import Torrent
from module.services.tidy import TidyService
from tests.fake_drive import Crash, FakeDrive
from tests.inbox_helpers import LIBRARY, Inbox

SEASON = f"{LIBRARY}/Show/Season 1"


class Tidier(Inbox):
    def __init__(self, session: AsyncSession, *, drive: Optional[FakeDrive] = None):
        super().__init__(session, drive=drive)
        self.sleeps: list[float] = []
        self.tidy = TidyService(session, self.drive, library_path=LIBRARY)
        self.executor = self.tidy.executor
        self.executor.sleep = self._sleep

    async def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    async def run(self, target, method: str, *args, **kwargs):
        with checked_entry(f"tidy-test:{method}"):
            return await getattr(target, method)(*args, **kwargs)

    async def tidy_attempt(self, attempt_id: int):
        return await self.run(self.tidy, "tidy", attempt_id)

    async def tidy_pass(self) -> None:
        """What the rename job does for PikPak once the inbox ran."""
        await self.run(self.executor, "recover_running_ops")
        await self.run(self.tidy, "run_once")

    async def settle(self, passes: int = 6) -> None:
        """Passes after crashes until nothing changes; a crash aborts its pass."""
        for _ in range(passes):
            try:
                await self.tidy_pass()
            except Crash:
                await self.session.rollback()

    async def complete(self, torrent: Torrent, files: dict, root_name: Optional[str] = None) -> int:
        attempt_id = await self.call("submit", torrent.id)
        attempt = await self.attempt(attempt_id)
        self.drive.finish_task(attempt.pikpak_task_id, files, root_name=root_name)
        assert await self.call("advance", attempt_id) is AttemptState.COMPLETE
        return attempt_id

    def folder(self, path: str) -> Optional[str]:
        node = ""
        for part in path.strip("/").split("/"):
            node = self.drive._child_named(node, part, folder=True)
            if node is None:
                return None
        return node

    def names(self, path: str) -> list[str]:
        folder = self.folder(path)
        return [] if folder is None else self.drive.names_in(folder)

    async def rows(self, model, *where, order=None) -> list:
        result = await self.session.execute(
            select(model).where(*where).order_by(order if order is not None else model.id)
            .execution_options(populate_existing=True)
        )
        rows = list(result.scalars())
        await self.session.commit()
        return rows

    async def slots(self) -> dict[str, EpisodeSlot]:
        return {s.episode_key: s for s in await self.rows(EpisodeSlot)}

    async def members(self, *where) -> list[SlotMember]:
        return await self.rows(SlotMember, *where)

    async def ops(self) -> list[LedgerOp]:
        return await self.rows(LedgerOp)

    async def steps(self, op_id: int) -> list[LedgerStep]:
        return await self.rows(LedgerStep, LedgerStep.op_id == op_id, order=LedgerStep.seq)

    async def ledger(self, attempt_id: int) -> list[CloudFile]:
        return await self.rows(CloudFile, CloudFile.attempt_id == attempt_id)

    async def targets(self) -> list[OfficialTarget]:
        result = await self.session.execute(select(OfficialTarget).execution_options(populate_existing=True))
        rows = list(result.scalars())
        await self.session.commit()
        return rows

    async def torrent_row(self, torrent_id: int) -> Torrent:
        row = await self.session.get(Torrent, torrent_id, populate_existing=True)
        await self.session.commit()
        return row
