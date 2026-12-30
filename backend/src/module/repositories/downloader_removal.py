"""What may still come to qBittorrent, what it has to delete, and the files
that stayed after it did (``services/download_removal.py``). Every method runs
inside the caller's queue turn; none commits.

**Adds** (``DownloaderAddRepository``). An add is written down before it is
asked for, and may bring its torrent for ``FETCH_GRACE`` from then on. It is
over before that only when it was the only one and its torrent was seen there,
or it was refused: that one of several adds arrived does not say that no other
is on its way, so those end by their time alone.

**Removals** (``DownloaderRemovalRepository``). A torrent decided to go may be
sent again while an earlier add can still bring it. Its row stays, and holds
nothing back while a torrent row of that hash is on its way (``_sent_again``):
the one that arrives is wanted then. It ends once the torrent is there for that
row (``wanted``), and is owed again by itself when the send was refused or never
arrived. A later removal of the torrent finds the adds that may still come where
they are, whatever stopped in between."""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import Select, and_, delete, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from module.domain.models.owed import DownloaderAdd, DownloaderRemoval
from module.domain.models.torrent import Torrent, TorrentState
from module.repositories.batching import in_chunks

FETCH_GRACE = timedelta(minutes=5)
"""How long after a torrent was sent qBittorrent may still be fetching its
URL: until then a torrent it does not hold may still come."""


def utc_now() -> datetime:
    """UTC, naive as SQLite gives it back."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class DownloaderAddRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def asked(self, hashes: Collection[str]) -> None:
        """One add of each of these torrents is about to be asked for."""
        now = utc_now()
        for chunk in in_chunks(hashes):
            row = sqlite_insert(DownloaderAdd).values(
                [{"info_hash": h, "may_arrive_until": now + FETCH_GRACE, "several": False} for h in chunk])
            await self.session.execute(row.on_conflict_do_update(
                index_elements=["info_hash"],
                set_={"may_arrive_until": row.excluded.may_arrive_until,
                      "several": DownloaderAdd.may_arrive_until > now}))

    async def over(self, hashes: Collection[str]) -> None:
        """The torrent of each was seen there, or its add was refused. The
        only add of a torrent brings nothing more; of several one still may."""
        for chunk in in_chunks(hashes):
            await self.session.execute(
                delete(DownloaderAdd).where(DownloaderAdd.info_hash.in_(chunk), DownloaderAdd.several.is_(False))
                .execution_options(synchronize_session=False))

    async def coming(self, hashes: Collection[str], at: datetime) -> set[str]:
        """Those an add may still bring after ``at``."""
        found: set[str] = set()
        for chunk in in_chunks(hashes):
            found.update(await self.session.scalars(select(DownloaderAdd.info_hash).where(
                DownloaderAdd.info_hash.in_(chunk), DownloaderAdd.may_arrive_until > at)))
        return found

    async def forget(self, at: datetime) -> None:
        """Drop those that bring nothing any more."""
        await self.session.execute(
            delete(DownloaderAdd).where(DownloaderAdd.may_arrive_until <= at)
            .execution_options(synchronize_session=False))


def _sent_again():
    """A row is on its way for the same torrent."""
    sent = aliased(Torrent)
    return select(sent.id).where(
        sent.hash == DownloaderRemoval.info_hash, sent.state == TorrentState.DOWNLOADING,
        sent.downloaded.is_(False)).exists()


def _is_owed():
    """qBittorrent has to delete it now: its files did not only stay on the
    disk, and no row sent it again."""
    return and_(DownloaderRemoval.left_at.is_(None), ~_sent_again())


def owed_hashes() -> Select[tuple[str]]:
    """The hashes qBittorrent still has to delete: nothing settles or sends
    them meanwhile."""
    return select(DownloaderRemoval.info_hash).where(_is_owed())


@dataclass(frozen=True)
class Removal:
    """One torrent to delete, as the turn that decided it wrote it down
    (``DownloaderRemoval`` says what each means)."""

    info_hash: str
    name: str
    folders: tuple[str, ...]
    files: Optional[tuple[str, ...]] = None
    left_at: Optional[datetime] = None

    @classmethod
    def of(cls, row: DownloaderRemoval) -> "Removal":
        return cls(row.info_hash, row.name, tuple(json.loads(row.folders)),
                   None if row.files is None else tuple(json.loads(row.files)), row.left_at)

    def and_before(self, known: Optional["Removal"]) -> "Removal":
        """This decision with what an earlier one of the same hash knows."""
        if known is None:
            return self
        return replace(self, folders=tuple(dict.fromkeys(known.folders + self.folders))).with_files(known.files)

    def with_files(self, files: Optional[Iterable[str]]) -> "Removal":
        """Files it was seen to have, beside those known before."""
        if files is None:
            return self
        return replace(self, files=tuple(dict.fromkeys((*(self.files or ()), *files))))


class DownloaderRemovalRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def _rows(self, *where) -> list[Removal]:
        """In the order of their hashes."""
        rows = await self.session.execute(
            select(DownloaderRemoval).where(*where).order_by(DownloaderRemoval.info_hash)
            .execution_options(populate_existing=True))
        return [Removal.of(row) for row in rows.scalars()]

    async def decide(self, removals: Collection[Removal]) -> None:
        """qBittorrent has to delete these. A hash that is owed already, or
        whose files stayed from an earlier delete, keeps what its row knows."""
        rows: dict[str, Removal] = {}
        for chunk in in_chunks(removal.info_hash for removal in removals):
            rows |= {row.info_hash: row for row in await self._rows(DownloaderRemoval.info_hash.in_(chunk))}
        for removal in removals:
            rows[removal.info_hash] = removal.and_before(rows.get(removal.info_hash))
        await self.save(rows.values())

    async def save(self, removals: Iterable[Removal]) -> None:
        """Write each row as it is given, new or known."""
        for chunk in in_chunks(removals):
            row = sqlite_insert(DownloaderRemoval).values([
                {"info_hash": r.info_hash, "name": r.name, "folders": json.dumps(r.folders, ensure_ascii=False),
                 "left_at": r.left_at,
                 "files": None if r.files is None else json.dumps(r.files, ensure_ascii=False)}
                for r in chunk])
            await self.session.execute(row.on_conflict_do_update(
                index_elements=["info_hash"],
                set_={column: row.excluded[column]
                      for column in ("name", "folders", "left_at", "files")}))

    async def of(self, hashes: Iterable[str]) -> list[Removal]:
        """What of these torrents is owed, and whose files stayed
        (``left_at``)."""
        found: list[Removal] = []
        for chunk in in_chunks(hashes):
            found += await self._rows(
                or_(DownloaderRemoval.left_at.is_not(None), ~_sent_again()),
                DownloaderRemoval.info_hash.in_(chunk))
        return found

    async def owed(self, hashes: Optional[Collection[str]] = None) -> list[Removal]:
        """What qBittorrent still has to delete (of ``hashes`` only, when given)."""
        if hashes is None:
            return await self._rows(_is_owed())
        return [row for row in await self.of(hashes) if row.left_at is None]

    async def wanted(self, torrent_ids: Collection[int]) -> None:
        """After those of these rows whose torrent qBittorrent has were
        written downloaded: they want it, so nothing of an earlier decision
        has to go any more. Files that stayed from before stay
        listed."""
        for chunk in in_chunks(torrent_ids):
            theirs = and_(
                DownloaderRemoval.left_at.is_(None),
                DownloaderRemoval.info_hash.in_(select(Torrent.hash).where(
                    Torrent.id.in_(chunk), Torrent.downloaded.is_(True), Torrent.state != TorrentState.EXCLUDED)))
            await self.session.execute(
                delete(DownloaderRemoval).where(theirs, or_(
                    DownloaderRemoval.files.is_(None), DownloaderRemoval.files == "[]"))
                .execution_options(synchronize_session=False))
            await self.session.execute(
                update(DownloaderRemoval).where(theirs)
                .values(left_at=utc_now())
                .execution_options(synchronize_session=False))

    async def left(self) -> list[Removal]:
        """The torrents that are gone and whose files stayed."""
        return await self._rows(DownloaderRemoval.left_at.is_not(None))

    async def close(self, hashes: Collection[str]) -> None:
        for chunk in in_chunks(hashes):
            await self.session.execute(
                delete(DownloaderRemoval).where(DownloaderRemoval.info_hash.in_(chunk))
                .execution_options(synchronize_session=False))

    async def dismiss(self, info_hash: str) -> bool:
        """The owner needs no more word of the files that stayed; False when
        no files of this torrent wait for them."""
        ended = await self.session.execute(
            delete(DownloaderRemoval)
            .where(DownloaderRemoval.info_hash == info_hash, DownloaderRemoval.left_at.is_not(None))
            .execution_options(synchronize_session=False))
        return bool(ended.rowcount)
