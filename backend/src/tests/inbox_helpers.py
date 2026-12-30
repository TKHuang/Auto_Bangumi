"""What the inbox tests share: a ledger database with foreign keys on, a
torrent row with real ``.torrent`` bytes, a clock, a ``FakeDrive`` and an
``InboxService`` whose every call runs as a checked entry, so the mutation
guard (``AB_STRICT_MUTATIONS``) fails a write outside the queue or a drive
change outside the lane."""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from module.concurrency.mutation import checked_entry
from module.domain.ledger_states import AttemptState
from module.domain.models.bangumi import Bangumi
from module.domain.models.base import Base
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.repositories.ledger import LedgerRepository
from module.services.attempt_note import InventoryNote
from module.services.inbox import InboxService
from tests.fake_drive import FakeDrive

LIBRARY = "/Bangumi-dev"
INBOX = "/Bangumi-dev-inbox"
START = datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc)


def bencode(value) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, list):
        return b"l" + b"".join(bencode(v) for v in value) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(value[k]) for k in sorted(value)) + b"e"


def torrent_bytes(name: str, files: Optional[dict[str, int]] = None, *, length: Optional[int] = None,
                  salt: str = "") -> tuple[bytes, str]:
    """A ``.torrent`` and its info-hash: one file ``name`` of ``length``, or
    the folder ``name`` holding ``files`` (paths below it)."""
    info: dict = {b"name": name.encode(), b"piece length": 16384, b"pieces": b"x" * 20}
    if salt:
        info[b"source"] = salt.encode()
    if files is None:
        info[b"length"] = length or 1000
    else:
        info[b"files"] = [{b"length": size, b"path": [p.encode() for p in path.split("/")]}
                          for path, size in files.items()]
    return bencode({b"announce": b"http://tracker.invalid/a", b"info": info}), hashlib.sha1(bencode(info)).hexdigest()


class Clock:
    def __init__(self, at: datetime = START):
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def tick(self, **delta) -> datetime:
        self.at += timedelta(**delta)
        return self.at


@asynccontextmanager
async def ledger_session(path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


class Inbox:
    """One FakeDrive, one InboxService and the torrents a test adds."""

    def __init__(self, session: AsyncSession, *, drive: Optional[FakeDrive] = None):
        self.session = session
        self.drive = drive or FakeDrive()
        self.clock = Clock()
        self.torrents: dict[str, bytes] = {}
        self.fetches: list[str] = []
        self.fail_fetch = False
        self.service = InboxService(session, self.drive, library_path=LIBRARY, fetcher=self.fetch,
                                    now_fn=self.clock)
        self.repo = LedgerRepository(session)
        self._series: Optional[int] = None

    async def fetch(self, url: str, info_hash: str) -> bytes:
        self.fetches.append(url)
        if self.fail_fetch:
            raise OSError("network down")
        return self.torrents[info_hash]

    async def torrent(self, name: str, files: Optional[dict[str, int]] = None, *, length: Optional[int] = None,
                      magnet: bool = False, salt: str = "", group: str = "A") -> Torrent:
        data, info_hash = torrent_bytes(name, files, length=length, salt=salt)
        self.torrents[info_hash] = data
        if self._series is None:
            series = Series(canonical_title="Show", normalized_title="show", season=1, root_path="Bangumi-dev/Show")
            self.session.add(series)
            await self.session.flush()
            self._series = series.id
        rule = Bangumi(series_id=self._series, group_name=group + salt + name[:8])
        self.session.add(rule)
        await self.session.flush()
        url = f"magnet:?xt=urn:btih:{info_hash}" if magnet else f"https://mikan.invalid/Download/{info_hash}.torrent"
        row = Torrent(bangumi_id=rule.id, name=name, hash=info_hash, url=url)
        self.session.add(row)
        await self.session.commit()
        return row

    async def call(self, method: str, *args, **kwargs):
        with checked_entry(f"inbox-test:{method}"):
            return await getattr(self.service, method)(*args, **kwargs)

    async def confirm(self, attempt_id: int) -> bool:
        """The owner's confirm of the files the page offered: the note's
        fingerprint as the attempt holds it now."""
        note = InventoryNote.read((await self.attempt(attempt_id)).problem_detail)
        return await self.call("confirm_seen_files", attempt_id, note.fingerprint or "")

    async def attempt(self, attempt_id: int) -> DownloadAttempt:
        row = await self.session.get(DownloadAttempt, attempt_id, populate_existing=True)
        await self.session.commit()
        return row

    async def files(self, attempt_id: int) -> list[CloudFile]:
        result = await self.session.execute(
            select(CloudFile).where(CloudFile.attempt_id == attempt_id).order_by(CloudFile.id)
            .execution_options(populate_existing=True)
        )
        rows = list(result.scalars())
        await self.session.commit()
        return rows

    async def attempts(self) -> list[DownloadAttempt]:
        rows = await self.repo.attempts_in(list(AttemptState))
        await self.session.commit()
        return rows

    def folder_of(self, attempt: DownloadAttempt) -> str:
        return attempt.inbox_folder_id

    def a_folder(self) -> Optional[str]:
        inbox = self.drive._child_named("", INBOX.strip("/"), folder=True)
        return None if inbox is None else self.drive._child_named(inbox, "a", folder=True)
