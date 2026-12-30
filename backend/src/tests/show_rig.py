"""A show with qBittorrent, end to end: the real adapter on ``FakeClient``, the
real rename job and the real card edit, on a test database.

``disk()`` is what is on the disk by path, with the release each file is of, so
a test sees a lost, overwritten or misplaced file at once.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import joinedload

from module.concurrency import rename_lock as rename_lock_module
from module.conf import settings
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot, SlotMember, VersionSwap
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.models.bangumi import BangumiRead, BangumiUpdate
from module.repositories.episode_version import EpisodeVersionRepository
from module.scheduler.jobs import rename as rename_module
from module.services import bangumi_rules, renamer
from module.services import downloader as downloader_package
from module.services.bangumi_rules import update_rule
from module.services.downloader.qbittorrent import QBittorrentDownloader
from tests.fake_qbittorrent import FakeClient

LIBRARY = "/downloads/Bangumi"
FOREIGN = "the owner's own file"
T0 = datetime(2026, 11, 9, 2, 23)
NAME = "[Group] Show - {ep:02d} [1080P]"


class Died(BaseException):
    """The process was killed: nothing in the app catches it."""


class Unsteady:
    """The adapter, whose ``nth`` call from now on is done and then raises
    ``error`` instead of answering (``lost``: raises without doing it).
    ``meanwhile`` runs once after the next call of a name, ``after`` after a
    call of that number (and before a due error)."""

    def __init__(self, inner: QBittorrentDownloader):
        self.inner = inner
        self.calls: list[str] = []
        self.nth: int | None = None
        self.error: BaseException = TimeoutError()
        self.lost = False
        self.meanwhile: dict[str, Callable[[], Awaitable[None]]] = {}
        self.after: dict[int, Callable[[], Awaitable[None]]] = {}

    def fail_at(self, nth: int | None, error: BaseException = TimeoutError(), *, lost: bool = False) -> None:
        self.calls, self.nth, self.error, self.lost = [], nth, error, lost

    def __getattr__(self, name: str):
        attr = getattr(self.inner, name)
        if not callable(attr):
            return attr

        async def call(*args, **kwargs):
            self.calls.append(name)
            number = len(self.calls)
            due = self.nth == number
            answer = None if due and self.lost else await attr(*args, **kwargs)
            if name in self.meanwhile:
                await self.meanwhile.pop(name)()
            if number in self.after:
                await self.after.pop(number)()
            if due:
                raise self.error
            return answer

        return call


class ShowRig:
    def __init__(self, maker, client: FakeClient, downloader: Unsteady):
        self.maker = maker
        self.client = client
        self.downloader = downloader
        self.names: dict[str, str] = {}

    async def show(self, title="Show", season=1, *groups, **series) -> list[int]:
        """The cards of a new show, one per subtitle group."""
        async with self.maker() as s:
            row = Series(**{"canonical_title": title, "normalized_title": title.lower(), "season": season,
                            "root_path": f"{LIBRARY}/{title}"} | series)
            s.add(row)
            await s.flush()
            cards = []
            for subgroup, group in enumerate(groups or ("Group",), 1):
                card = Bangumi(series_id=row.id, group_name=group, mikan_subgroup_id=subgroup, filter="")
                s.add(card)
                await s.flush()
                cards.append(card.id)
            await s.commit()
            return cards

    async def release(self, card: int, name: str, files=None, *, root=None, folder=None, progress=1.0,
                      minutes=0, held=True, subgroup=1, label=None, **columns) -> int:
        """A torrent of ``card``, held by qBittorrent in the card's folder."""
        files = [(f, os.urandom(1000)) for f in files or [f"{name}.mkv"]]
        url = f"https://example.test/{os.urandom(8).hex()}.torrent"
        info_hash = self.client.serve(url, files, root)
        self.names[info_hash] = label or name
        async with self.maker() as s:
            row = await s.get(Bangumi, card, options=[joinedload(Bangumi.series, innerjoin=True)])
            folder = folder or row.save_path
            torrent = Torrent(**{"bangumi_id": card, "name": name, "hash": info_hash, "url": url,
                                 "downloaded": True, "created_at": T0 + timedelta(minutes=minutes),
                                 "pikpak_cloud_path": folder, "mikan_subgroup_id": subgroup} | columns)
            s.add(torrent)
            await s.commit()
            torrent_id = torrent.id
        if held:
            self.client.hold(url, folder, progress=progress)
        return torrent_id

    async def episodes(self, card: int, *numbers: int, subtitles=False) -> dict[int, int]:
        """One release per episode; the torrent ids by number."""
        found = {}
        for ep in numbers:
            name = NAME.format(ep=ep)
            files = [f"{name}.mkv", f"{name}.sc.ass"] if subtitles else [f"{name}.mkv"]
            found[ep] = await self.release(card, name, files, root=name if subtitles else None,
                                           minutes=ep * 10080, label=f"ep{ep}")
        return found

    async def tick(self) -> None:
        await rename_module.rename_job()

    async def seen(self, card: int, **changes) -> BangumiUpdate:
        """The edit form of ``card`` as its page shows it now, with ``changes``."""
        row = BangumiRead.from_row(await self.card(card)).model_dump(mode="json")
        fields = {k: v for k, v in row.items() if k in BangumiUpdate.model_fields}
        return BangumiUpdate(**fields | changes)

    async def edit(self, card: int, **changes):
        return await self.send(card, await self.seen(card, **changes))

    async def send(self, card: int, form: BangumiUpdate):
        async with self.maker() as s:
            return await update_rule(s, card, form)

    async def card(self, card: int) -> Bangumi:
        async with self.maker() as s:
            return (await s.execute(select(Bangumi).options(joinedload(Bangumi.series, innerjoin=True))
                                    .where(Bangumi.id == card))).scalar_one()

    async def torrent(self, torrent_id: int) -> Torrent:
        async with self.maker() as s:
            return await s.get(Torrent, torrent_id)

    async def torrents(self) -> list[Torrent]:
        async with self.maker() as s:
            return list((await s.execute(select(Torrent).order_by(Torrent.id))).scalars())

    async def status(self, torrent_id: int) -> tuple[str, str | None, str | None]:
        row = await self.torrent(torrent_id)
        return row.rename_status.value, row.rename_conflict_target, row.rename_error

    async def slot(self, torrent_id: int) -> EpisodeSlot:
        async with self.maker() as s:
            [member] = await EpisodeVersionRepository(s).members_of_torrent(torrent_id)
            return await s.get(EpisodeSlot, member.slot_id)

    async def slots(self) -> list[tuple[int, int, str, str]]:
        async with self.maker() as s:
            rows = (await s.execute(select(EpisodeSlot).order_by(EpisodeSlot.id))).scalars()
            return [(r.series_id, r.season, r.episode_key, r.official_name) for r in rows]

    async def member(self, torrent_id: int) -> SlotMember:
        async with self.maker() as s:
            [member] = await EpisodeVersionRepository(s).members_of_torrent(torrent_id)
            return member

    async def swaps(self) -> list[VersionSwap]:
        async with self.maker() as s:
            return list((await s.execute(select(VersionSwap).order_by(VersionSwap.id))).scalars())

    def put(self, folder: str, name: str) -> None:
        self.client.disk[f"{folder}/{name}"] = FOREIGN

    async def lose(self, torrent_id: int, end: str = "") -> None:
        """The files of a release (those that end in ``end``) are deleted on
        the disk; qBittorrent goes on listing them as whole."""
        info_hash = (await self.torrent(torrent_id)).hash
        self.client.settle()
        paths = [path for path, owner in self.client.disk.items() if owner == info_hash and path.endswith(end)]
        assert paths, "it has no such file on the disk"
        for path in paths:
            self.client.lose(path)

    def disk(self) -> dict[str, str]:
        self.client.settle()
        return {path.removeprefix(f"{LIBRARY}/"): self.names.get(owner, owner)
                for path, owner in sorted(self.client.disk.items())}

    def in_folder(self, folder: str) -> dict[str, str]:
        return {p.removeprefix(f"{folder}/"): owner for p, owner in self.disk().items() if p.startswith(f"{folder}/")}


def adapter(client: FakeClient) -> QBittorrentDownloader:
    with patch("module.services.downloader.qbittorrent.Client", return_value=client):
        return QBittorrentDownloader("http://qb", "u", "p", False)


def installed(stack: ExitStack, maker, downloader) -> None:
    """The rename job runs on ``maker``'s database and ``downloader``."""
    stack.enter_context(patch.object(rename_module, "AsyncSessionLocal", maker))
    stack.enter_context(patch.object(rename_module, "create_downloader", lambda _settings: downloader))


@asynccontextmanager
async def rig_on(engine: AsyncEngine, client: FakeClient, monkeypatch) -> AsyncGenerator[ShowRig]:
    """The app on the database of ``engine`` and the qBittorrent ``client``,
    which deletes a file it replaces."""
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    downloader = Unsteady(adapter(client))
    monkeypatch.setattr(settings.downloader, "path", LIBRARY)
    monkeypatch.setattr(settings.bangumi_manage, "rename_method", "advance")
    monkeypatch.setattr(settings.bangumi_manage, "replaced_file_action", "delete")
    monkeypatch.setattr(rename_lock_module, "_rename_lock", asyncio.Lock())
    monkeypatch.setattr(rename_module, "_legacy_names_converged", True)
    monkeypatch.setattr(bangumi_rules, "create_downloader", lambda _settings: downloader)
    monkeypatch.setattr(downloader_package, "create_downloader", lambda _settings: downloader)
    monkeypatch.setattr(renamer, "MOVE_WAIT", 0.0)
    with ExitStack() as stack:
        installed(stack, maker, downloader)
        yield ShowRig(maker, client, downloader)
    await engine.dispose()
