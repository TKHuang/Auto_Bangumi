"""The subscribes and unsubscribes the owner asked for on Mikan that are not
finished here yet (``services/subscription.py``). Every method runs inside
the caller's queue turn; none commits."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.models.owed import MikanCommand, MikanWanted


@dataclass(frozen=True)
class OpenCommand:
    id: int
    login_id: str = field(repr=False)
    mikan_bangumi_id: int
    mikan_subgroup_id: Optional[int]
    wanted: MikanWanted
    local: dict[str, Any]
    sent_at: Optional[datetime]
    """When it, or an older one it replaced, was last about to be sent. None:
    Mikan was never asked."""

    @classmethod
    def of(cls, row: MikanCommand) -> "OpenCommand":
        return cls(
            row.id, row.login_id, row.mikan_bangumi_id, row.mikan_subgroup_id, MikanWanted(row.wanted),
            json.loads(row.local), row.sent_at,
        )


class MikanCommandRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def open(
        self, *, login_id: str, mikan_bangumi_id: int, mikan_subgroup_id: Optional[int],
        wanted: MikanWanted, local: dict[str, Any],
    ) -> OpenCommand:
        """Write a new command in place of the older ones it overlaps: those
        of the same subgroup, and any when either is for the whole show. What
        Mikan did with one of those is as unknown as before, so the new one
        keeps their ``sent_at``."""
        overlapped = [MikanCommand.mikan_bangumi_id == mikan_bangumi_id]
        if mikan_subgroup_id is not None:
            overlapped.append(or_(
                MikanCommand.mikan_subgroup_id == mikan_subgroup_id, MikanCommand.mikan_subgroup_id.is_(None)))
        sent_at = await self.session.scalar(select(func.max(MikanCommand.sent_at)).where(*overlapped))
        await self.session.execute(delete(MikanCommand).where(*overlapped))
        row = MikanCommand(
            login_id=login_id, mikan_bangumi_id=mikan_bangumi_id, mikan_subgroup_id=mikan_subgroup_id,
            wanted=wanted, local=json.dumps(local), sent_at=sent_at,
        )
        self.session.add(row)
        await self.session.flush()
        return OpenCommand.of(row)

    async def is_open(self, command_id: int) -> bool:
        return await self.session.scalar(select(MikanCommand.id).where(MikanCommand.id == command_id)) is not None

    async def list(self) -> list[OpenCommand]:
        """Every open command, oldest first."""
        rows = await self.session.execute(
            select(MikanCommand).order_by(MikanCommand.id).execution_options(populate_existing=True))
        return [OpenCommand.of(row) for row in rows.scalars()]

    async def mark_sent(self, command_id: int, at: datetime) -> bool:
        """It is about to be sent; False when a newer one took its place."""
        marked = await self.session.execute(
            update(MikanCommand).where(MikanCommand.id == command_id).values(sent_at=at)
            .execution_options(synchronize_session=False))
        return bool(marked.rowcount)

    async def close(self, command_id: int) -> None:
        await self.session.execute(
            delete(MikanCommand).where(MikanCommand.id == command_id).execution_options(synchronize_session=False))
