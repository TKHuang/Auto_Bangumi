"""The subscribes and unsubscribes the owner asked for on Mikan that are not
finished here yet, and those whose request may still arrive at Mikan
(``services/subscription.py``). Every method runs inside the caller's queue
turn; none commits."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import ColumnElement, delete, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.models.owed import MikanCommand, MikanCommandState, MikanWanted

_OVER = MikanCommand.state == MikanCommandState.OVER
_OPEN = MikanCommand.state != MikanCommandState.OVER


@dataclass(frozen=True)
class OpenCommand:
    id: int
    login_id: str = field(repr=False)
    mikan_bangumi_id: int
    mikan_subgroup_id: Optional[int]
    wanted: MikanWanted
    state: MikanCommandState
    local: dict[str, Any]
    sent_at: Optional[datetime]
    created_at: datetime
    first: bool = False
    """It took the place of no older choice that Mikan did or may have done.
    Only the turn that opens it can tell."""

    @property
    def owes_local_half(self) -> bool:
        return self.state in (MikanCommandState.ASKED, MikanCommandState.ON_MIKAN)

    @classmethod
    def of(cls, row: MikanCommand, *, first: bool = False) -> "OpenCommand":
        return cls(
            row.id, row.login_id, row.mikan_bangumi_id, row.mikan_subgroup_id, MikanWanted(row.wanted),
            MikanCommandState(row.state), json.loads(row.local), row.sent_at, row.created_at, first,
        )


@dataclass(frozen=True)
class OlderRequest:
    """A request of an older command: Mikan did it (``sent_at`` is None), or
    never answered it."""

    wanted: MikanWanted
    sent_at: Optional[datetime]


def _overlapping(mikan_bangumi_id: int, mikan_subgroup_id: Optional[int]) -> list[ColumnElement[bool]]:
    """The commands of the same subgroup, and any of the show when either is
    for the whole show."""
    found = [MikanCommand.mikan_bangumi_id == mikan_bangumi_id]
    if mikan_subgroup_id is not None:
        found.append(or_(
            MikanCommand.mikan_subgroup_id == mikan_subgroup_id, MikanCommand.mikan_subgroup_id.is_(None)))
    return found


class MikanCommandRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def open(
        self, *, login_id: str, mikan_bangumi_id: int, mikan_subgroup_id: Optional[int],
        wanted: MikanWanted, local: dict[str, Any],
    ) -> OpenCommand:
        """Write a new command in place of the open ones it overlaps."""
        overlapping = _overlapping(mikan_bangumi_id, mikan_subgroup_id)
        replaced = await self._set(
            MikanCommand.state == MikanCommandState.ON_MIKAN, *overlapping, state=MikanCommandState.OVER)
        replaced += await self._end(*overlapping)
        older = await self.session.scalar(select(exists().where(_OVER, *overlapping)))
        row = MikanCommand(
            login_id=login_id, mikan_bangumi_id=mikan_bangumi_id, mikan_subgroup_id=mikan_subgroup_id,
            wanted=wanted, local=json.dumps(local),
        )
        self.session.add(row)
        await self.session.flush()
        return OpenCommand.of(row, first=not (replaced and older))

    async def is_open(self, command_id: int) -> bool:
        return bool(await self.session.scalar(select(exists().where(MikanCommand.id == command_id, _OPEN))))

    async def list(self) -> list[OpenCommand]:
        """Every open command, oldest first."""
        rows = await self.session.execute(
            select(MikanCommand).where(_OPEN).order_by(MikanCommand.id).execution_options(populate_existing=True))
        return [OpenCommand.of(row) for row in rows.scalars()]

    async def older_requests(self, command: OpenCommand) -> list[OlderRequest]:
        """What an open command has to reckon with: the requests of the older
        ones it overlaps, also those that can no longer arrive."""
        rows = await self.session.execute(
            select(MikanCommand.wanted, MikanCommand.sent_at)
            .where(_OVER, *_overlapping(command.mikan_bangumi_id, command.mikan_subgroup_id)))
        return [OlderRequest(MikanWanted(wanted), sent_at) for wanted, sent_at in rows]

    async def mark_sent(self, command_id: int, at: datetime) -> bool:
        """It is about to be sent; False when a newer one took its place."""
        return bool(await self._set(MikanCommand.id == command_id, _OPEN, sent_at=at))

    async def answered(self, command_id: int, *, done: bool) -> bool:
        """Its request is no longer under way: Mikan did it, or surely never
        got it. False when a newer one took its place."""
        this = MikanCommand.id == command_id
        if done:
            await self._set(this, MikanCommand.state == MikanCommandState.ASKED, state=MikanCommandState.ON_MIKAN)
        else:
            await self._delete(this, _OVER)
        await self._set(this, sent_at=None)
        return await self.is_open(command_id)

    async def in_force(self, command_id: int) -> None:
        await self._set(MikanCommand.id == command_id, _OPEN, state=MikanCommandState.IN_FORCE)

    async def end(self, command_id: int) -> None:
        await self._end(MikanCommand.id == command_id)

    async def forget_requests(self, sent_before: datetime) -> None:
        """Drop the requests that can no longer arrive, but for those of a
        show with an open command, which goes by them (``older_requests``)."""
        open_shows = select(MikanCommand.mikan_bangumi_id).where(_OPEN)
        await self._delete(
            _OVER, or_(MikanCommand.sent_at.is_(None), MikanCommand.sent_at <= sent_before),
            MikanCommand.mikan_bangumi_id.not_in(open_shows))

    async def _end(self, *which: ColumnElement[bool]) -> int:
        """End these open commands. One whose request is still under way
        stays as a row that is ``OVER``."""
        gone = await self._delete(_OPEN, MikanCommand.sent_at.is_(None), *which)
        return gone + await self._set(_OPEN, *which, state=MikanCommandState.OVER)

    async def _set(self, *which: ColumnElement[bool], **values: Any) -> int:
        done = await self.session.execute(
            update(MikanCommand).where(*which).values(**values).execution_options(synchronize_session=False))
        return done.rowcount

    async def _delete(self, *which: ColumnElement[bool]) -> int:
        done = await self.session.execute(
            delete(MikanCommand).where(*which).execution_options(synchronize_session=False))
        return done.rowcount
