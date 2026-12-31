from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime, timezone
from types import MappingProxyType
from typing import NamedTuple, Optional

from sqlalchemy import and_, case, delete, func, or_, select, true, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, joinedload

from module.domain.card_completion import KNOWN_LONG_AGO, EpisodeFacts, done_since
from module.domain.filters import excludes_by_filter
from module.domain.ledger_states import (
    AttemptState,
    FileKind,
    Placement,
    Seen,
    speaks_for_row,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    GONE_FILE_STATES,
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.models.series import Series
from module.domain.models.torrent import (
    RenameError,
    RenameStatus,
    Torrent,
    TorrentState,
    normalize_hash,
)
from module.domain.value_objects import TrackedTorrent
from module.repositories.batching import in_chunks
from module.repositories.downloader_removal import (
    DownloaderAddRepository,
    DownloaderRemovalRepository,
    owed_hashes,
)
from module.repositories.ledger import LedgerRepository

_GONE = (Seen.TRASHED, Seen.CONFIRMED_GONE)
"""What a read of a file showed when it is not there; one that could not tell
(``not_visible``) says nothing."""


def _held_official(file):
    """The official file is one the ledger holds: the cloud showed it once.
    One no read ever showed was only noted when the ledger began."""
    return and_(file.placement == Placement.OFFICIAL, or_(file.seen != Seen.NOT_VISIBLE, file.seen_at.is_not(None)))


class CardEpisodes(NamedTuple):
    """A card's visible torrents and what the database says of each of its
    episodes."""

    torrents: int
    episodes: list[EpisodeFacts]
    videos: Mapping[str, TrackedTorrent] = MappingProxyType({})
    """What to ask the downloader for each episode's ``key`` that is a task
    or a file; any other ``key`` is a torrent's hash."""


class _Row(NamedTuple):
    """A torrent and its newest attempt, as ``card_episodes`` reads them."""

    id: Optional[int]
    hash: Optional[str]
    downloaded: Optional[bool]
    renamed_at: Optional[datetime]
    attempt_id: Optional[int]
    state: Optional[str]
    finished_at: Optional[datetime]
    task_id: Optional[str]

    @property
    def before_the_ledger(self) -> bool:
        return self.state is None or AttemptState(self.state) is AttemptState.LEGACY


class _Official(NamedTuple):
    """A slot's official video and the attempt that brought it, as
    ``card_episodes`` reads them."""

    id: Optional[int]
    file_id: Optional[str]
    folder_id: Optional[str]
    seen: Optional[str]
    seen_at: Optional[datetime]
    attempt_id: Optional[int]
    task_id: Optional[str]
    root_file_id: Optional[str]


class ShowTorrent(NamedTuple):
    """A torrent row with the show its card is of."""

    torrent: Torrent
    series_id: int


def folders_named(torrent: Torrent, card: Optional[Bangumi]) -> tuple[str, ...]:
    """The folders AutoBangumi named for this torrent: where it was sent or
    last seen, where the settle was to have it moved, and where the files of
    its card go. In one of them the torrent is AutoBangumi's; one that is not
    in its category either is the owner's own (``HeldTorrent.ours``)."""
    folders = (torrent.pikpak_cloud_path, torrent.moving_to, card.save_path if card is not None else None)
    return tuple(dict.fromkeys(filter(None, folders)))


class TorrentRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _norm(value: Optional[str]) -> Optional[str]:
        return normalize_hash(value)

    @staticmethod
    def _norm_list(values: list[Optional[str]]) -> list[str]:
        out: list[str] = []
        for v in values:
            n = normalize_hash(v)
            if n:
                out.append(n)
        return out

    def _preferred_hash_ordering(self):
        return (
            Torrent.pikpak_cloud_path.is_not(None).desc(),
            (Torrent.state != TorrentState.EXCLUDED).desc(),
            Torrent.downloaded.desc(),
            Torrent.updated_at.desc(),
            Torrent.id.desc(),
        )

    @staticmethod
    def _uses_unbound_hash_index(value: dict) -> bool:
        return value.get("bangumi_id") is None and value.get("hash") is not None

    @staticmethod
    def _with_ignore_conflict_target(stmt, *, unbound_hash: bool):
        if unbound_hash:
            return stmt.on_conflict_do_nothing(
                index_elements=["hash"],
                index_where=and_(
                    Torrent.hash.is_not(None),
                    Torrent.bangumi_id.is_(None),
                ),
            )
        return stmt.on_conflict_do_nothing(
            index_elements=["hash", "bangumi_id"]
        )

    async def _execute_insert_ignore(
        self, values: list[dict], *, unbound_hash: bool
    ) -> int:
        if not values:
            return 0
        stmt = sqlite_insert(Torrent).values(values)
        stmt = self._with_ignore_conflict_target(
            stmt, unbound_hash=unbound_hash
        )
        result = await self.session.execute(stmt)
        return result.rowcount if result.rowcount is not None else 0

    async def _execute_insert_ignore_batches(self, values: list[dict]) -> int:
        inserted = 0
        batch: list[dict] = []
        batch_unbound_hash: Optional[bool] = None

        await self._fill_picked(values)
        for value in await self._only_new(values):
            unbound_hash = self._uses_unbound_hash_index(value)
            if batch and unbound_hash != batch_unbound_hash:
                inserted += await self._execute_insert_ignore(
                    batch,
                    unbound_hash=bool(batch_unbound_hash),
                )
                batch = []
            batch.append(value)
            batch_unbound_hash = unbound_hash

        if batch:
            inserted += await self._execute_insert_ignore(
                batch,
                unbound_hash=bool(batch_unbound_hash),
            )
        return inserted

    async def _only_new(self, values: list[dict]) -> list[dict]:
        """``values`` without the rows the table or an earlier value already
        holds under the same (hash, bangumi_id), or under the same link for
        one with no hash. SQLite spends an AUTOINCREMENT id on every INSERT it
        ignores, so the refresh that sees each known torrent again must not
        send one."""
        taken: set[tuple[str, str, Optional[int]]] = set()
        for column, known in ((Torrent.hash, [v["hash"] for v in values if v["hash"] is not None]),
                              (Torrent.url, [v["url"] for v in values if v["hash"] is None])):
            for chunk in in_chunks(known):
                rows = await self.session.execute(select(column, Torrent.bangumi_id).where(column.in_(chunk)))
                taken.update((column.key, said, bangumi_id) for said, bangumi_id in rows)

        new: list[dict] = []
        for value in values:
            by = "url" if value["hash"] is None else "hash"
            key = (by, value[by], value["bangumi_id"])
            if key in taken:
                continue
            taken.add(key)
            new.append(value)
        return new

    @staticmethod
    def _picked_placeholder():
        """The hidden row of a release the owner picked before any feed
        brought it (``pick``)."""
        return and_(Torrent.state == TorrentState.EXCLUDED, Torrent.picked.is_(True), Torrent.url == "")

    async def _fill_picked(self, values: list[dict]) -> None:
        """A release the owner picked before any feed brought it gets what
        the feed says of it, and waits like any other."""
        hashes = [value["hash"] for value in values if value["hash"] is not None and value["url"]]
        placeholders: set[tuple[str, Optional[int]]] = set()
        for chunk in in_chunks(hashes):
            rows = await self.session.execute(
                select(Torrent.hash, Torrent.bangumi_id).where(Torrent.hash.in_(chunk), self._picked_placeholder()))
            placeholders.update((row.hash, row.bangumi_id) for row in rows)
        for value in values:
            key = (value["hash"], value["bangumi_id"])
            if not value["url"] or key not in placeholders:
                continue
            said = ("name", "url", "homepage", "rss_id", "mikan_bangumi_id", "mikan_subgroup_id")
            await self.session.execute(
                update(Torrent).where(Torrent.hash == key[0], Torrent.bangumi_id == key[1])
                .values(state=TorrentState.PENDING, **{column: value[column] for column in said if column in value})
                .execution_options(synchronize_session="fetch")
            )

    async def pick(self, hashes: Collection[str], bangumi_id: int, rss_id: Optional[int] = None) -> None:
        """Inside a turn: the owner chose these releases of the card by hand,
        so its filter drops none of them. A release the card has no row of
        yet is a hidden placeholder until a feed brings it."""
        picked = list(dict.fromkeys(self._norm_list(list(hashes))))
        if not picked:
            return
        rows = (Torrent.bangumi_id == bangumi_id, Torrent.hash.in_(picked))
        # Deselected before and chosen now: it waits for its feed again.
        for url, values in ((Torrent.url != "", {"state": TorrentState.PENDING, **self._NO_FILE}),
                            (Torrent.url == "", {"downloaded": False})):
            await self.session.execute(
                update(Torrent).where(*rows, Torrent.state == TorrentState.EXCLUDED, url).values(**values)
                .execution_options(synchronize_session="fetch"))
        await self.session.execute(
            update(Torrent).where(*rows).values(picked=True).execution_options(synchronize_session="fetch"))
        await self.add_all_or_ignore([
            Torrent(name="", url="", hash=info_hash, bangumi_id=bangumi_id, rss_id=rss_id,
                    state=TorrentState.EXCLUDED, picked=True)
            for info_hash in picked
        ])

    @staticmethod
    def progress(torrent: Torrent) -> int:
        """How far the download of a row is: it waits (0), it is on its way
        (1), the downloader has it (2). There is none of one the owner left
        out, of one that was put away, nor of one whose link never told its
        torrent."""
        if (torrent.state is TorrentState.EXCLUDED or torrent.was_put_away
                or not torrent.hash):
            return 0
        return 2 if torrent.downloaded else int(torrent.state is TorrentState.DOWNLOADING)

    @classmethod
    def _knows(cls, torrent: Torrent) -> tuple[int, bool, bool]:
        """How much a row says of its download, to compare rows of the same
        torrent: how far it is, then whether it is the row the settle goes by
        (``settlers``), which alone is told where the torrent is by now."""
        return (cls.progress(torrent), torrent.rename_error != RenameError.SHARED.value,
                torrent.was_named)

    @classmethod
    def take_over(cls, kept: Torrent, gone: Torrent, *, download: bool = True) -> dict[str, tuple]:
        """Inside a turn: a torrent has two rows and ``gone`` goes. ``kept``
        takes over what it does not know itself: the owner's pick; what the
        feed said of it when it is the hidden row of a pick (``pick``); and the
        download when ``gone`` knows more of it (``_knows``): that it was sent
        or is there, in which folder and since when, for the settle to look at
        again. Of two on their way either may bring it, so ``kept`` names the
        folders of both. One the owner left out of the card stays out.
        ``download``: False with PikPak, whose downloads are attempts of
        ``gone``. What changed, column: (before, after)."""
        unfilled = kept.state is TorrentState.EXCLUDED and kept.picked and not kept.url
        if kept.state is TorrentState.EXCLUDED and not unfilled:
            return {}
        new: dict = {"picked": True} if gone.picked else {}
        if unfilled and gone.url:
            new |= {"state": TorrentState.PENDING, "name": gone.name, "url": gone.url, "homepage": gone.homepage}
        if kept.bangumi_id is None and kept.pikpak_cloud_path is None and gone.pikpak_cloud_path is not None:
            new["pikpak_cloud_path"] = gone.pikpak_cloud_path
        if download and cls.progress(gone) and cls._knows(gone) > cls._knows(kept):
            new |= cls._download_of(gone)
        elif (download and cls.progress(gone) == cls.progress(kept) == 1
              and gone.pikpak_cloud_path not in (None, kept.pikpak_cloud_path)):
            new |= {"pikpak_cloud_path": gone.pikpak_cloud_path, "moving_to": kept.pikpak_cloud_path}
        changed = {c: (getattr(kept, c), value) for c, value in new.items() if getattr(kept, c) != value}
        for column, (_, value) in changed.items():
            setattr(kept, column, value)
        return changed

    @classmethod
    def _download_of(cls, torrent: Torrent) -> dict:
        """What another row of the same torrent says of the download when it
        is that of ``torrent``. The settle looks at the files again, unless
        it was put away: then neither has it."""
        if torrent.was_put_away:
            return {"state": TorrentState.PENDING, **cls._NO_FILE, "downloaded": True, "held": False,
                    "rename_status": RenameStatus.DONE}
        if not cls.progress(torrent):
            return {"state": TorrentState.PENDING, **cls._NO_FILE}
        return {
            "state": TorrentState.PENDING if torrent.downloaded else TorrentState.DOWNLOADING,
            "downloaded": torrent.downloaded, "held": torrent.held,
            "pikpak_cloud_path": torrent.pikpak_cloud_path, "moving_to": torrent.moving_to,
            "renamed_at": torrent.renamed_at, "renamed_file_count": torrent.renamed_file_count, **cls._TO_SETTLE}

    @classmethod
    def say_download_of(cls, row: Torrent, other: Torrent) -> None:
        """Inside a turn: the download of ``row`` is where ``other``, a row of
        the same torrent, says it is now, or gone when that one waits."""
        for column, value in cls._download_of(other).items():
            setattr(row, column, value)

    async def hand_over(self, torrents: Collection[Torrent], owner_ids: set[int]) -> None:
        """Inside a turn in the downloader lane: the cards ``owner_ids`` give
        up these downloads, which stay for the cards
        ``get_hashes_owned_elsewhere`` tells of. Each of those has the torrent
        from now on, where it is or on its way as the row that knows most
        says, also one that only waited to send it. A release that was put
        away is no download to give. What a row that gives it up said of its
        file is over."""
        owners = await self._owners_elsewhere([t.hash for t in torrents], owner_ids)
        for torrent in torrents:
            for owner in owners if not torrent.was_put_away else ():
                if owner.hash == torrent.hash and self._knows(torrent) > self._knows(owner):
                    self.say_download_of(owner, torrent)
        await self.session.flush()
        await self._update([t.id for t in torrents], renamed_at=None, renamed_file_count=None)

    async def leave_to_the_owner(self, torrents: Collection[Torrent], card_ids: Collection[int]) -> None:
        """Inside a turn: the cards ``card_ids`` let go of these downloads and
        leave them where they are. The row of another card that is off and
        only lists one says from now on that it is not its own (``held``), or
        that card would take it along when it is deleted with its files. A
        card that is on takes the torrent over by itself (the settle), one
        that is turned on later too (``on_again``)."""
        off = select(Bangumi.id).where(or_(~Bangumi.active, Bangumi.deleted), Bangumi.id.not_in(card_ids))
        for chunk in in_chunks([t.hash for t in torrents if t.hash]):
            await self.session.execute(
                update(Torrent)
                .where(Torrent.hash.in_(chunk), Torrent.bangumi_id.in_(off), Torrent.downloaded.is_(False),
                       Torrent.state.not_in([TorrentState.DOWNLOADING, TorrentState.EXCLUDED]))
                .values(held=False).execution_options(synchronize_session="fetch"))

    async def on_again(self) -> None:
        """Rows that ``leave_to_the_owner`` wrote and whose card is on by now:
        it takes up what is there as any card that is on does."""
        on = select(Bangumi.id).where(Bangumi.active, ~Bangumi.deleted)
        await self.session.execute(
            update(Torrent)
            .where(Torrent.held.is_(False), Torrent.downloaded.is_(False), Torrent.bangumi_id.in_(on))
            .values(held=None).execution_options(synchronize_session=False))

    async def deleted_before(self, torrent_ids: Collection[int]) -> set[int]:
        """Of these rows those of which nobody looked whether their torrent is
        there, and whose files a program from before ``Torrent.held`` deleted.
        It wrote that on their versions, and left it there when it downloaded
        the torrent again, so only a look tells which of them are gone."""
        versions = select(SlotMember.id).where(SlotMember.torrent_id == Torrent.id)
        found: set[int] = set()
        for chunk in in_chunks(torrent_ids):
            found.update(await self.session.scalars(select(Torrent.id).where(
                Torrent.id.in_(chunk), Torrent.held.is_(None), Torrent.downloaded.is_(True), versions.exists(),
                ~versions.where(SlotMember.file_state != MemberFileState.TRASHED).exists())))
        return found

    async def _rows_of_cards(self, torrent_ids: Collection[int]) -> dict[int, int]:
        """The downloader holds the torrents of these rows. By each of them
        that a collect of a show not saved (no bangumi) made, the row of a
        card that has the torrent, or waits for it to come."""
        found: dict[int, int] = {}
        for row in await self.shown_among(torrent_ids):
            if row.bangumi_id is None and row.hash:
                cards = [t for t in await self._owners_elsewhere([row.hash], set()) if self.progress(t)]
                if cards:
                    found[row.id] = max(cards, key=self._knows).id
        return found

    async def take_collected(self, torrent_ids: Collection[int]) -> set[int]:
        """Inside a turn in the downloader lane: the cards of these rows have
        their torrents. The row a collect of a show not saved (no bangumi)
        left of one of them goes, and the card's row takes over what it knows:
        with one row per torrent, none calls a file downloaded that a removal
        of the card took. The IDs of the rows that went."""
        gone: set[int] = set()
        collected = aliased(Torrent)
        for chunk in in_chunks(torrent_ids):
            pairs = (await self.session.execute(
                select(Torrent, collected)
                .join(collected, and_(collected.hash == Torrent.hash, collected.bangumi_id.is_(None)))
                .where(Torrent.id.in_(chunk), Torrent.bangumi_id.is_not(None), Torrent.state != TorrentState.EXCLUDED)
                .order_by(Torrent.id).execution_options(populate_existing=True))).all()
            for kept, row in pairs:
                self.take_over(kept, row)
                if row.id not in gone:
                    gone.add(row.id)
                    await self.session.delete(row)
        if gone:
            await self.session.flush()
        return gone

    async def get_hashes_collected(self, hashes: Collection[str], but: Collection[int]) -> set[str]:
        """Of these hashes those a collect of a show not saved downloads or
        has: a row of no bangumi, not one of ``but``."""
        rows = await self.session.execute(
            select(Torrent.id, Torrent.hash).where(
                Torrent.hash.in_(self._norm_list(list(hashes))), Torrent.bangumi_id.is_(None),
                or_(Torrent.downloaded.is_(True), Torrent.state == TorrentState.DOWNLOADING)))
        return {row.hash for row in rows if row.id not in but}

    async def name(self, torrent_id: int, info_hash: str) -> Optional[int]:
        """Inside a turn: the link of this row gives the torrent
        ``info_hash``. The ID of its card's row of that torrent from now on:
        this one, or the one the card has already (``take_over``); None when
        the row is gone."""
        row = await self.get_by_id(torrent_id, fresh=True)
        if row is None or row.hash:
            return None if row is None else row.id
        known = (await self.session.execute(
            select(Torrent).where(Torrent.hash == self._norm(info_hash), Torrent.bangumi_id == row.bangumi_id)
            .execution_options(populate_existing=True))).scalar_one_or_none()
        if known is None:
            row.hash = info_hash
        else:
            self.take_over(known, row)
            await self.session.delete(row)
        await self.session.flush()
        return row.id if known is None else known.id

    async def unpick(self, torrent_ids: Collection[int]) -> None:
        """The owner no longer picks these releases: their files go."""
        for chunk in in_chunks(torrent_ids):
            await self.session.execute(
                update(Torrent).where(Torrent.id.in_(chunk), Torrent.picked.is_(True)).values(picked=False)
                .execution_options(synchronize_session="fetch"))

    async def get_by_hash(self, hash: str) -> Optional[Torrent]:
        normalized = self._norm(hash)
        if not normalized:
            return None
        stmt = (
            select(Torrent)
            .where(Torrent.hash == normalized)
            .order_by(*self._preferred_hash_ordering())
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def get_by_hashes(self, hashes: list[str]) -> dict[str, Torrent]:
        normalized = self._norm_list(hashes)
        if not normalized:
            return {}
        stmt = (
            select(Torrent)
            .where(Torrent.hash.in_(normalized))
            .order_by(Torrent.hash, *self._preferred_hash_ordering())
        )
        result = await self.session.execute(stmt)
        torrents_by_hash: dict[str, Torrent] = {}
        for torrent in result.scalars().all():
            if torrent.hash and torrent.hash not in torrents_by_hash:
                torrents_by_hash[torrent.hash] = torrent
        return torrents_by_hash

    @staticmethod
    def tracked(torrents: Iterable[Torrent]) -> list[TrackedTorrent]:
        """The rows that have a save path, as the downloader takes them."""
        return [
            TrackedTorrent(hash=t.hash.lower(), save_path=t.pikpak_cloud_path)
            for t in torrents
            if t.hash and t.pikpak_cloud_path
        ]

    async def tracked_by_hashes(self, hashes: list[str]) -> list[TrackedTorrent]:
        """Like ``tracked``, reading the row ``get_by_hash`` picks per hash."""
        return self.tracked((await self.get_by_hashes(hashes)).values())

    async def _held_tasks(self, hashes: Collection[str]) -> dict[str, frozenset[str]]:
        """The tasks download attempts of each hash hold: they speak for
        their attempts only."""
        held: dict[str, set[str]] = defaultdict(set)
        for chunk in in_chunks(hashes):
            rows = await self.session.execute(
                select(DownloadAttempt.info_hash, DownloadAttempt.pikpak_task_id).where(
                    DownloadAttempt.info_hash.in_(chunk), DownloadAttempt.pikpak_task_id.is_not(None))
            )
            for info_hash, task_id in rows:
                held[info_hash].add(task_id)
        return {info_hash: frozenset(tasks) for info_hash, tasks in held.items()}

    async def matched_by_hash(self, hashes: Collection[str]) -> dict[str, TrackedTorrent]:
        """What to ask the downloader for each of ``hashes``, the ones no
        download attempt speaks for, in the folder of the row ``get_by_hash``
        picks ("" when it names none)."""
        rows = await self.get_by_hashes(list(hashes))
        held = await self._held_tasks(hashes)
        return {h: TrackedTorrent(h, (rows[h].pikpak_cloud_path if h in rows else None) or "",
                                  held_tasks=held.get(h, frozenset())) for h in hashes}

    async def tracked_downloads(
        self, torrents: Iterable[Torrent], newest: Mapping[int, DownloadAttempt]
    ) -> dict[int, TrackedTorrent]:
        """With PikPak, by torrent ID, the one download that speaks for each
        torrent: the task of its newest attempt (``newest``), or for a torrent
        from before the ledger the tasks of its hash. A torrent whose newest
        attempt has no task, or is over and the torrent queued again since,
        has none."""
        found: dict[int, TrackedTorrent] = {}
        old: list[Torrent] = []
        for t in torrents:
            attempt = newest.get(t.id)
            if attempt is None or AttemptState(attempt.state) is AttemptState.LEGACY:
                old.append(t)
            elif attempt.pikpak_task_id and speaks_for_row(
                    AttemptState(attempt.state), newest=True, downloaded=t.downloaded):
                found[t.id] = TrackedTorrent(attempt.info_hash, t.pikpak_cloud_path or "",
                                             task_id=attempt.pikpak_task_id)
        held = await self._held_tasks({t.hash for t in old if t.hash})
        return found | {t.id: TrackedTorrent(t.hash, t.pikpak_cloud_path or "",
                                             held_tasks=held.get(t.hash, frozenset())) for t in old if t.hash}

    async def row_of_attempt(self, attempt_id: int) -> Optional[Torrent]:
        """Inside a queue turn: the torrent whose ``downloaded``,
        ``renamed_at`` or rename status what happens to the attempt may still
        write (``speaks_for_row``), read again; None when it has no torrent
        any more, or the torrent was queued again or sent again since. A
        writer that ends the attempt asks before it ends it."""
        attempt = (await self.session.execute(
            select(DownloadAttempt.torrent_id, DownloadAttempt.state).where(DownloadAttempt.id == attempt_id)
        )).one_or_none()
        if attempt is None or attempt.torrent_id is None:
            return None
        torrent = await self.session.get(Torrent, attempt.torrent_id, populate_existing=True)
        if torrent is None:
            return None
        newest = await self.session.scalar(
            select(func.max(DownloadAttempt.id)).where(DownloadAttempt.torrent_id == torrent.id))
        speaks = speaks_for_row(AttemptState(attempt.state), newest=newest == attempt_id,
                                downloaded=torrent.downloaded)
        return torrent if speaks else None

    async def official_sources(self, torrent_ids: Collection[int]) -> dict[int, set[Optional[int]]]:
        """By torrent, the attempts that brought the official videos the
        library has of it (None: from before the ledger). A torrent with none
        is absent."""
        found: dict[int, set[Optional[int]]] = defaultdict(set)
        for chunk in in_chunks(torrent_ids):
            rows = await self.session.execute(
                select(SlotMember.torrent_id, CloudFile.attempt_id)
                .join(CloudFile, CloudFile.id == SlotMember.file_ref).where(
                    SlotMember.torrent_id.in_(chunk), CloudFile.kind == FileKind.VIDEO,
                    _held_official(CloudFile), CloudFile.seen.not_in(_GONE))
            )
            for torrent_id, attempt_id in rows:
                found[torrent_id].add(attempt_id)
        return dict(found)

    async def single_file_attempts(self, attempt_ids: Collection[int]) -> set[int]:
        """Of these attempts, the ones whose task's root is the downloaded
        file itself, not a folder that is emptied and trashed once its files
        are in the library."""
        found: set[int] = set()
        for chunk in in_chunks(attempt_ids):
            found.update(await self.session.scalars(
                select(DownloadAttempt.id).join(CloudFile, and_(
                    CloudFile.attempt_id == DownloadAttempt.id,
                    CloudFile.file_id == DownloadAttempt.root_file_id)).where(DownloadAttempt.id.in_(chunk))
            ))
        return found

    async def create(self, data: dict) -> Torrent:
        torrent = Torrent(**data)
        self.session.add(torrent)
        await self.session.flush()
        await self.session.refresh(torrent)
        return torrent

    async def create_or_ignore(self, data: dict) -> bool:
        values = {
            "bangumi_id": data["bangumi_id"],
            "rss_id": data["rss_id"],
            "name": data.get("name") or "",
            "url": data.get("url") or "",
            "homepage": data.get("homepage"),
            "hash": self._norm(data.get("hash")),
            "state": data.get("state", TorrentState.PENDING.value),
            "downloaded": data.get("downloaded", False),
            "renamed_at": data.get("renamed_at"),
            "renamed_file_count": data.get("renamed_file_count"),
            "pikpak_cloud_path": data.get("pikpak_cloud_path"),
            "pikpak_task_id": data.get("pikpak_task_id"),
            "mikan_bangumi_id": data.get("mikan_bangumi_id"),
            "mikan_subgroup_id": data.get("mikan_subgroup_id"),
        }
        return await self._execute_insert_ignore_batches([values]) > 0

    async def add_all_or_ignore(self, torrents: list[Torrent]) -> int:
        if not torrents:
            return 0
        
        values = []
        for t in torrents:
            downloaded = getattr(t, "downloaded", None)
            state = getattr(t, "state", None)
            val = {
                "bangumi_id": t.bangumi_id,
                "rss_id": t.rss_id,
                "name": t.name or "",
                "url": t.url or "",
                "homepage": getattr(t, "homepage", None),
                "downloaded": downloaded if downloaded is not None else False,
                "hash": self._norm(t.hash),
                "pikpak_cloud_path": getattr(t, "pikpak_cloud_path", None),
                "state": state.value if isinstance(state, TorrentState) else TorrentState.PENDING.value,
                "picked": bool(getattr(t, "picked", None)),
            }
            values.append(val)

        return await self._execute_insert_ignore_batches(values)

    async def exclude_hashes(
        self, hashes: list[str], bangumi_id: int, rss_id: Optional[int] = None
    ) -> int:
        excluded_hashes = list(dict.fromkeys(self._norm_list(hashes)))
        if not excluded_hashes:
            return 0

        update_stmt = (
            update(Torrent)
            .where(
                Torrent.bangumi_id == bangumi_id,
                Torrent.hash.in_(excluded_hashes),
            )
            .values(downloaded=True, state=TorrentState.EXCLUDED, picked=False)
        )
        update_result = await self.session.execute(update_stmt)

        existing_stmt = select(Torrent.hash).where(
            Torrent.bangumi_id == bangumi_id,
            Torrent.hash.in_(excluded_hashes),
        )
        existing_result = await self.session.execute(existing_stmt)
        existing_hashes = set(existing_result.scalars().all())

        missing_torrents = [
            Torrent(
                name="",
                url="",
                hash=hash_value,
                bangumi_id=bangumi_id,
                rss_id=rss_id,
                downloaded=True,
                state=TorrentState.EXCLUDED,
            )
            for hash_value in excluded_hashes
            if hash_value not in existing_hashes
        ]
        inserted_count = await self.add_all_or_ignore(missing_torrents)
        await self.session.flush()
        return update_result.rowcount + inserted_count

    async def get_by_bangumi(self, bangumi_id: int, fresh: bool = False) -> list[Torrent]:
        """Every row of the bangumi, the EXCLUDED sentinels a deselect saves
        included. For torrents the user sees, use ``get_visible_by_bangumi``."""
        stmt = (
            select(Torrent)
            .where(Torrent.bangumi_id == bangumi_id)
            .execution_options(populate_existing=fresh)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def row_in_bangumi(self, hash: str, bangumi_id: int):
        """``(state, picked, url)`` of the bangumi's own row of this torrent,
        EXCLUDED ones included; None when it has none."""
        stmt = select(Torrent.state, Torrent.picked, Torrent.url).where(
            Torrent.hash == self._norm(hash), Torrent.bangumi_id == bangumi_id
        )
        return (await self.session.execute(stmt)).one_or_none()

    async def ids_of(self, bangumi_id: Optional[int], torrents: Iterable[Torrent]) -> list[int]:
        """The bangumi's rows of these releases that are not downloaded, by
        hash, or by link for a release without one."""
        wanted = list(torrents)
        hashes = self._norm_list([t.hash for t in wanted])
        links = [t.url for t in wanted if not t.hash]
        rows = await self.session.execute(
            select(Torrent.id).where(
                Torrent.bangumi_id == bangumi_id,
                Torrent.downloaded == False,  # noqa: E712
                Torrent.state != TorrentState.EXCLUDED,
                or_(Torrent.hash.in_(hashes), Torrent.url.in_(links)),
            ).order_by(Torrent.id))
        return list(rows.scalars())

    async def has_rows_of(self, bangumi_id: int) -> bool:
        stmt = select(Torrent.id).where(Torrent.bangumi_id == bangumi_id).limit(1)
        return (await self.session.execute(stmt)).first() is not None

    async def get_visible_by_bangumi(self, bangumi_id: int) -> list[Torrent]:
        stmt = select(Torrent).where(
            and_(
                Torrent.bangumi_id == bangumi_id,
                Torrent.state != TorrentState.EXCLUDED,
            )
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    # An episode of a bangumi is a slot one of its visible torrents has a file
    # in, however many releases share it. A visible torrent with no file in a
    # slot (not renamed yet, a batch, a rule with path_override) is an episode
    # of its own. A slot whose active member has no torrent (a kept file) is
    # still an episode of the bangumi only through its own visible torrents.

    async def card_episodes(self, bangumi_ids: Collection[int]) -> dict[int, CardEpisodes]:
        """Each card's visible torrents and episodes, one statement per
        ``IN_CHUNK`` ids. An episode whose slot's active release has a file in
        the library the ledger holds is done while that file is there
        (``_official_facts``), whatever a later download of it does. Any
        other episode is the torrent that stands for it: the slot's active
        release (whichever bangumi it belongs to), or the torrent itself when
        it is in no slot; it is done since it was renamed, else since its
        newest download attempt completed (``domain/card_completion.py``). A
        slot with no active release is not done. A collection in no slot
        (downloading, stopped short, not tidied yet) is no episode of its
        own: its episodes count by their slots once it has them. Neither is
        a release that was put away: a merge took it out of its slot.

        Every id is a key, with no torrents and no episodes when it has no
        visible torrent."""
        active_member = aliased(SlotMember)
        active_torrent = aliased(Torrent)
        active_file = aliased(CloudFile)
        newest = (
            select(DownloadAttempt.torrent_id, func.max(DownloadAttempt.id).label("id"))
            .where(DownloadAttempt.torrent_id.is_not(None))
            .group_by(DownloadAttempt.torrent_id)
            .cte("newest_attempt")
        )
        own_newest, active_newest = aliased(newest), aliased(newest)
        own_attempt, active_attempt = aliased(DownloadAttempt), aliased(DownloadAttempt)
        source = aliased(DownloadAttempt)
        videos: dict[int, dict[str, TrackedTorrent]] = {bangumi_id: {} for bangumi_id in bangumi_ids}
        torrents: dict[int, set[int]] = {bangumi_id: set() for bangumi_id in bangumi_ids}
        grouped: dict[int, dict[tuple[bool, int], EpisodeFacts]] = {
            bangumi_id: {} for bangumi_id in bangumi_ids
        }
        # Rows in no slot that have a download, as ``pack_torrents`` reads them.
        unslotted: dict[int, tuple[str, str, int]] = {}
        owners: dict[int, int] = {}
        for chunk in in_chunks(grouped):
            stmt = (
                select(
                    Torrent.bangumi_id, SlotMember.slot_id, active_member.torrent_id, own_attempt.info_hash,
                    Torrent.name, Series.season, self._was_put_away(Torrent),
                    *_row_columns(Torrent, own_attempt), *_row_columns(active_torrent, active_attempt),
                    active_file.id, active_file.file_id, active_file.seen_parent_id, active_file.seen,
                    active_file.seen_at, source.id, source.pikpak_task_id, source.root_file_id,
                )
                .select_from(Torrent)
                .outerjoin(Bangumi, Bangumi.id == Torrent.bangumi_id)
                .outerjoin(Series, Series.id == Bangumi.series_id)
                .outerjoin(own_newest, own_newest.c.torrent_id == Torrent.id)
                .outerjoin(own_attempt, own_attempt.id == own_newest.c.id)
                .outerjoin(SlotMember, SlotMember.torrent_id == Torrent.id)
                .outerjoin(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id)
                .outerjoin(active_member, active_member.id == EpisodeSlot.active_member_id)
                .outerjoin(
                    active_torrent,
                    and_(
                        active_torrent.id == active_member.torrent_id,
                        active_torrent.state != TorrentState.EXCLUDED,
                    ),
                )
                .outerjoin(active_newest, active_newest.c.torrent_id == active_torrent.id)
                .outerjoin(active_attempt, active_attempt.id == active_newest.c.id)
                .outerjoin(
                    active_file,
                    and_(
                        active_file.id == active_member.file_ref,
                        active_file.slot_id == EpisodeSlot.id,
                        _held_official(active_file),
                    ),
                )
                .outerjoin(source, source.id == active_file.attempt_id)
                .where(
                    Torrent.bangumi_id.in_(chunk),
                    Torrent.state != TorrentState.EXCLUDED,
                )
                .order_by(Torrent.id, SlotMember.slot_id)
            )
            for bangumi_id, slot_id, holder_id, info_hash, name, season, put_away, *rest in (
                    await self.session.execute(stmt)).all():
                n = len(_Row._fields)
                own, active, official = _Row(*rest[:n]), _Row(*rest[n:2 * n]), _Official(*rest[2 * n:])
                torrents[bangumi_id].add(own.id)
                episodes, asked = grouped[bangumi_id], videos[bangumi_id]
                if slot_id is None and put_away:
                    continue
                if slot_id is None:
                    episodes[(False, own.id)] = _facts(own, asked)
                    if info_hash:
                        unslotted[own.id] = (info_hash, name, 1 if season is None else season)
                        owners[own.id] = bangumi_id
                elif official.id is not None:
                    episodes[(True, slot_id)] = _official_facts(official, holder_id is None, active, asked)
                elif active.id is None:
                    episodes[(True, slot_id)] = EpisodeFacts(None, None)
                else:
                    episodes[(True, slot_id)] = _facts(active, asked)
        for torrent_id in await LedgerRepository(self.session).pack_torrents(unslotted):
            grouped[owners[torrent_id]].pop((False, torrent_id), None)
        return {
            bangumi_id: CardEpisodes(len(torrents[bangumi_id]), list(episodes.values()), videos[bangumi_id])
            for bangumi_id, episodes in grouped.items()
        }

    async def get_hashes_owned_elsewhere(
        self, hashes: list[str], owner_ids: set[int]
    ) -> set[str]:
        """Of these hashes those a bangumi outside ``owner_ids`` has too: it
        downloaded or sent the torrent, or the next send takes it for that
        one. One whose filter rejects it, or that is off or waits for review,
        only lists it, and one that put it away has it no more: kept for that
        one, the torrent would be nobody's.
        A removal that keeps it says so on the rows (``hand_over``).

        One info-hash can have a row under two bangumi (unique key is
        (hash, bangumi_id)). They share one downloader task and its files.
        """
        return {torrent.hash for torrent in await self._owners_elsewhere(hashes, owner_ids)}

    async def _owners_elsewhere(self, hashes: Collection[str], owner_ids: set[int]) -> list[Torrent]:
        """The rows ``get_hashes_owned_elsewhere`` goes by."""
        has = or_(Torrent.state == TorrentState.DOWNLOADING,
                  and_(Torrent.downloaded.is_(True), Torrent.held.is_not(False)))
        found: list[Torrent] = []
        for chunk in in_chunks(self._norm_list(list(hashes))):
            rows = await self.session.execute(
                select(Torrent, Bangumi.filter, has.label("has"))
                .outerjoin(Bangumi, Bangumi.id == Torrent.bangumi_id)
                .where(
                    Torrent.hash.in_(chunk),
                    Torrent.bangumi_id.is_not(None),
                    Torrent.bangumi_id.not_in(owner_ids),
                    Torrent.state != TorrentState.EXCLUDED,
                    or_(has, and_(self._waits_to_be_sent(), self._subscribable(Bangumi))),
                ).order_by(Torrent.id).execution_options(populate_existing=True))
            found += [torrent for torrent, filter_, has_it in rows
                      if has_it or torrent.picked or not excludes_by_filter(torrent.name, filter_)]
        return found

    async def get_hashes_downloaded_by(
        self, hashes: list[str], owner_ids: set[int]
    ) -> set[str]:
        """Hashes that a bangumi in ``owner_ids`` already sent to the downloader."""
        normalized = self._norm_list(hashes)
        if not normalized or not owner_ids:
            return set()
        stmt = select(Torrent.hash).where(
            Torrent.hash.in_(normalized),
            Torrent.bangumi_id.in_(owner_ids),
            Torrent.downloaded.is_(True),
            Torrent.state != TorrentState.EXCLUDED,
        )
        result = await self.session.execute(stmt)
        return set(result.scalars().all())

    async def get_by_rss(self, rss_id: int) -> list[Torrent]:
        """Every row of the feed, the EXCLUDED sentinels a deselect saves
        included. For torrents the user sees, use ``get_visible_by_rss``."""
        stmt = select(Torrent).where(Torrent.rss_id == rss_id)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_visible_by_rss(self, rss_id: int) -> list[Torrent]:
        stmt = select(Torrent).where(
            and_(
                Torrent.rss_id == rss_id,
                Torrent.state != TorrentState.EXCLUDED,
            )
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    def _was_put_away(torrent):
        """``Torrent.was_put_away`` in a query, never NULL."""
        return and_(torrent.downloaded.is_(True), torrent.held.is_(False))

    @staticmethod
    def _followed(torrent, bangumi):
        """The rows whose files the settle keeps in their show's folder under
        their names: those of an enabled card, and those named before
        (``Torrent.was_named``: the episodes of a disabled card are still
        there to watch, or may be put back). Never a torrent that is to be
        deleted."""
        return and_(
            torrent.hash.is_not(None),
            torrent.state != TorrentState.EXCLUDED,
            or_(and_(bangumi.active, ~bangumi.deleted),
                torrent.renamed_at.is_not(None), torrent.renamed_file_count.is_not(None)),
            torrent.hash.not_in(owed_hashes()),
        )

    async def _of_shows(self, *conditions) -> list[ShowTorrent]:
        """The rows the settle acts on: never one that was put away."""
        result = await self.session.execute(
            select(Torrent, Bangumi.series_id)
            .join(Bangumi, Bangumi.id == Torrent.bangumi_id)
            .where(self._followed(Torrent, Bangumi), ~self._was_put_away(Torrent), *conditions)
            .order_by(Torrent.id)
        )
        return [ShowTorrent(torrent, series_id) for torrent, series_id in result.all()]

    async def to_settle(self, series_id: Optional[int] = None) -> list[ShowTorrent]:
        """What the settle still has to move or name, told by
        ``rename_status``: a ``conflict`` waits for the owner, and a release
        that stands by waits until its episode has no file in use."""
        due = or_(
            Torrent.rename_status.in_([RenameStatus.PENDING, RenameStatus.ERROR]),
            and_(Torrent.rename_status == RenameStatus.STANDBY, ~self._stands_by()),
        )
        return await self._of_shows(due, *([] if series_id is None else [Bangumi.series_id == series_id]))

    @staticmethod
    def _stands_by():
        """The torrent's episode has a release in use, or is pinned to
        another one; or the torrent has no file to put there."""
        return (
            select(SlotMember.id).join(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id)
            .where(SlotMember.torrent_id == Torrent.id,
                   or_(EpisodeSlot.active_member_id.is_not(None),
                       and_(EpisodeSlot.pinned_member_id.is_not(None), EpisodeSlot.pinned_member_id != SlotMember.id),
                       SlotMember.file_state.in_(GONE_FILE_STATES)))
            .exists()
        )

    async def blocked_on_a_name(self, series_id: int) -> list[Torrent]:
        """The show's rows that wait for the owner to clear a name."""
        return [row.torrent for row in await self._of_shows(
            Bangumi.series_id == series_id, Torrent.rename_status == RenameStatus.CONFLICT,
            Torrent.rename_conflict_target.is_not(None))]

    async def settlers(self, hashes: Collection[str]) -> dict[str, ShowTorrent]:
        """The one row that settles each torrent, of all the cards that have
        it: the one that named it before, else the one it was sent for, else
        the first. One whose file an older program deleted comes after those,
        and a row told ``shared`` never takes it back by itself."""
        rows = [row for chunk in in_chunks(hashes) for row in await self._of_shows(Torrent.hash.in_(chunk))]
        deleted = await self.deleted_before([row.torrent.id for row in rows])

        def rank(row: ShowTorrent) -> tuple:
            t = row.torrent
            return (t.rename_error == RenameError.SHARED.value, t.id in deleted, not t.was_named, not t.downloaded, t.id)

        found: dict[str, ShowTorrent] = {}
        for row in sorted(rows, key=rank):
            found.setdefault(row.torrent.hash, row)
        return found

    async def put_in(self, series_id: int) -> dict[str, set[str]]:
        """By info-hash, the ``folders_named`` for each torrent of the show,
        by every card that has it."""
        own = select(Torrent.hash).join(Bangumi, Bangumi.id == Torrent.bangumi_id).where(
            Bangumi.series_id == series_id, Torrent.hash.is_not(None))
        rows = await self.session.execute(
            select(Torrent, Bangumi).join(Bangumi, Bangumi.id == Torrent.bangumi_id)
            .options(joinedload(Bangumi.series, innerjoin=True))
            .where(Torrent.hash.in_(own), Torrent.state != TorrentState.EXCLUDED))
        named: dict[str, set[str]] = defaultdict(set)
        for torrent, card in rows:
            named[torrent.hash].update(folders_named(torrent, card))
        return dict(named)

    async def moves_to(self, torrent_id: int, there: Optional[str], to: str) -> None:
        """Before the downloader is asked to move this one from ``there`` to
        ``to``: both are written, so the torrent is in a folder its row names
        whatever becomes of the answer and whoever edits the card next."""
        await self._update([torrent_id], pikpak_cloud_path=there, moving_to=to)

    async def name_folders(self) -> int:
        """Downloads of older programs whose row names no folder are in the
        one of their card, which moved them on each edit: written down, so the
        next edit or merge does not lose it. How many there were."""
        rows = (await self.session.execute(
            select(Torrent.id, Bangumi).join(Bangumi, Bangumi.id == Torrent.bangumi_id)
            .options(joinedload(Bangumi.series, innerjoin=True))
            .where(Torrent.downloaded.is_(True), Torrent.pikpak_cloud_path.is_(None),
                   Torrent.state != TorrentState.EXCLUDED))).all()
        by_folder: dict[str, list[int]] = defaultdict(list)
        for torrent_id, card in rows:
            by_folder[card.save_path].append(torrent_id)
        for folder, torrent_ids in by_folder.items():
            await self._update(torrent_ids, pikpak_cloud_path=folder)
        return len(rows)

    async def release_shared(self) -> None:
        """Rows told ``shared`` whose torrent no other card settles any more
        are to settle again."""
        other, card = aliased(Torrent), aliased(Bangumi)
        settled_elsewhere = (
            select(other.id).join(card, card.id == other.bangumi_id)
            .where(other.hash == Torrent.hash, other.id != Torrent.id, self._followed(other, card),
                   ~self._was_put_away(other),
                   or_(other.rename_error.is_(None), other.rename_error != RenameError.SHARED.value))
            .exists()
        )
        await self.session.execute(
            update(Torrent)
            .where(Torrent.rename_status == RenameStatus.CONFLICT,
                   Torrent.rename_error == RenameError.SHARED.value, ~settled_elsewhere)
            .values(**self._TO_SETTLE)
            .execution_options(synchronize_session=False)
        )

    _TO_SETTLE = {
        "rename_status": RenameStatus.PENDING, "rename_conflict_target": None, "rename_error": None,
    }
    _NO_FILE = {"downloaded": False, "held": None, "renamed_at": None, "renamed_file_count": None, **_TO_SETTLE}
    """What a row says that has no file: all that speaks of one, so none of it
    outlives the file."""
    NOT_THERE = {"renamed_at": None, "renamed_file_count": 0}
    """What a row says of a download that was there (``Torrent.was_named``)
    and that nobody finds any more."""

    async def settle_again(self, torrent_ids: Collection[int]) -> None:
        """What these downloads were in the way of, or waited behind, is
        gone: the settle looks at them again."""
        await self._update(torrent_ids, Torrent.downloaded.is_(True), Torrent.state != TorrentState.EXCLUDED,
                           Torrent.held.is_not(False), **self._TO_SETTLE)

    async def ask_to_settle(self, bangumi_ids: Collection[int], *, lost: bool = True) -> int:
        """The files of these cards are to be put in place and named by the
        rule as it is now. ``renamed_at`` stays: a file named before is there
        to watch all along. One whose file was not found is looked for again,
        unless another release has its episode by now, or not at all without
        ``lost``; one whose file was deleted has none. Returns how many
        downloads the settle has to look at."""
        replaced = select(SlotMember.torrent_id).join(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id).where(
            SlotMember.torrent_id.is_not(None),
            or_(SlotMember.file_state == MemberFileState.TRASHED,
                and_(SlotMember.file_state == MemberFileState.MISSING,
                     EpisodeSlot.active_member_id.is_not(None) if lost else true())))
        for chunk in in_chunks(bangumi_ids):
            await self.session.execute(
                update(Torrent)
                .where(Torrent.bangumi_id.in_(chunk), Torrent.state != TorrentState.EXCLUDED,
                       ~self._was_put_away(Torrent), Torrent.id.not_in(replaced))
                .values(**self._TO_SETTLE)
                .execution_options(synchronize_session=False)
            )
        due = 0
        for chunk in in_chunks(bangumi_ids):
            due += len(await self._of_shows(
                Torrent.bangumi_id.in_(chunk), Torrent.rename_status == RenameStatus.PENDING,
                Torrent.downloaded.is_(True)))
        return due

    async def record_settled(self, row_id: int, bangumi_id: int, torrent_hash: str, **values) -> bool:
        """Write what the settle read back, while the row is still the one it
        settled and still waits for it."""
        result = await self.session.execute(
            update(Torrent)
            .where(self._is_row(row_id, torrent_hash, bangumi_id),
                   Torrent.rename_status.in_([RenameStatus.PENDING, RenameStatus.ERROR, RenameStatus.STANDBY]))
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        written = result.rowcount == 1
        if written and values.get("downloaded"):
            # Named before its send was confirmed: it is no longer on the way.
            if await self._update([row_id], Torrent.state == TorrentState.DOWNLOADING, state=TorrentState.PENDING):
                await self._arrived([row_id])
        return written

    async def lost(self, torrent_id: int, error: RenameError) -> None:
        """Inside the turn that takes this release out of its episode: its
        file was looked for and is gone. Every row of its show that has it in
        place tells the owner so and counts nothing to watch any more."""
        named, card = aliased(Torrent), aliased(Bangumi)
        show = select(card.series_id).join(named, named.bangumi_id == card.id).where(named.id == torrent_id)
        rows = await self.session.scalars(
            select(Torrent.id).join(Bangumi, Bangumi.id == Torrent.bangumi_id).where(
                Torrent.hash == select(named.hash).where(named.id == torrent_id).scalar_subquery(),
                Bangumi.series_id == show.scalar_subquery(), Torrent.state != TorrentState.EXCLUDED,
                or_(Torrent.rename_error.is_(None), Torrent.rename_error != RenameError.SHARED.value)))
        lost = rows.all()
        await self._update(lost, rename_status=RenameStatus.CONFLICT, rename_conflict_target=None,
                           rename_error=error.value)
        await self.nothing_there(lost)

    async def nothing_there(self, torrent_ids: Collection[int]) -> None:
        """Of these downloads those that were there are not any more
        (``NOT_THERE``). One that never was says nothing of it."""
        await self._update(torrent_ids, Torrent.renamed_at.is_not(None), **self.NOT_THERE)

    async def get_downloadable(self) -> list[Torrent]:
        """Torrents to send to the downloader now.

        Not downloaded, not sent and still on the way, not EXCLUDED, with a
        URL, and owned by an active, non-deleted, non-pending-review bangumi.
        """
        from module.domain.models.bangumi import Bangumi
        stmt = (
            select(Torrent)
            .join(Bangumi, Bangumi.id == Torrent.bangumi_id)
            .where(self._waits_to_be_sent(), self._subscribable(Bangumi))
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def sent(self, torrent_ids: Optional[Collection[int]] = None) -> list[Torrent]:
        """The rows sent to the downloader that it was not yet seen to hold
        (of ``torrent_ids`` only, when given)."""
        stmt = select(Torrent).where(
            Torrent.state == TorrentState.DOWNLOADING,
            Torrent.downloaded == False,  # noqa: E712
        )
        if torrent_ids is not None:
            stmt = stmt.where(Torrent.id.in_(list(torrent_ids)))
        return list((await self.session.execute(stmt.order_by(Torrent.id))).scalars())

    async def shown_among(self, torrent_ids: Collection[int]) -> list[Torrent]:
        """These rows as they are now, less those the owner left out."""
        return list((await self.session.execute(
            select(Torrent).where(Torrent.id.in_(list(torrent_ids)), Torrent.state != TorrentState.EXCLUDED)
            .execution_options(populate_existing=True))).scalars())

    async def _begin(self, torrent_ids: Collection[int], **values) -> None:
        """A new download of these rows begins, as ``values`` say: whatever a
        row said of a file was of an older one. Every row the downloader is
        sent, or is found to hold, goes through here. One left out or
        downloaded is never written."""
        await self._update(torrent_ids, Torrent.state != TorrentState.EXCLUDED,
                           Torrent.downloaded == False, **(self._NO_FILE | values))  # noqa: E712

    async def mark_sending(self, torrent_ids: Collection[int], save_path: str) -> None:
        """Before a send: these rows, wanted in this very turn
        (``to_send``), are on their way to ``save_path``, and an add of each
        may bring it from now on, beside what earlier ones still may
        (``DownloaderAddRepository``)."""
        await self._begin(torrent_ids, state=TorrentState.DOWNLOADING, pikpak_cloud_path=save_path,
                          moving_to=None)
        await DownloaderAddRepository(self.session).asked(await self._hashes_of(torrent_ids))

    async def mark_held(self, torrent_ids: Collection[int], save_path: Optional[str] = None) -> dict[int, int]:
        """Inside a turn in the downloader lane: the downloader holds these
        torrents, so they are downloaded and nothing of them is owed or
        collected without their card any more: a torrent that is there has no
        row without a card once one has it or waits for it to come. By each
        row that went for that, the card's. Until it is there each keeps its
        own, for the link of either may be the one that works. A row that
        names no folder yet names the one the torrent is in, as a row that has
        it already says, else ``save_path``."""
        a_cards = await self._rows_of_cards(torrent_ids)
        own = [i for i in torrent_ids if i not in a_cards]
        torrent_ids = [*own, *a_cards.values()]
        await self.take_collected(torrent_ids)
        await self._begin(torrent_ids, downloaded=True, held=True, state=TorrentState.PENDING)
        for row in await self.shown_among(own) if save_path is not None else ():
            if row.pikpak_cloud_path is None:
                known = await self._told_where(row)
                row.pikpak_cloud_path, row.moving_to = known or (save_path, None)
        await self.session.flush()
        await self._arrived(torrent_ids)
        return a_cards

    async def _told_where(self, torrent: Torrent) -> Optional[tuple[str, Optional[str]]]:
        """The folder another row of this torrent that has it names, and the
        one it is to be moved to."""
        rows = (await self.session.execute(select(Torrent).where(
            Torrent.hash == torrent.hash, Torrent.id != torrent.id, Torrent.downloaded.is_(True),
            Torrent.pikpak_cloud_path.is_not(None), Torrent.held.is_not(False),
        ).order_by(Torrent.id))).scalars().all()
        best = max(rows, key=self._knows, default=None)
        return None if best is None else (best.pikpak_cloud_path, best.moving_to)

    async def _arrived(self, torrent_ids: Collection[int]) -> None:
        """The torrents of these rows are there, and wanted."""
        await DownloaderRemovalRepository(self.session).wanted(torrent_ids)
        await DownloaderAddRepository(self.session).over(await self._hashes_of(torrent_ids))

    async def _hashes_of(self, torrent_ids: Collection[int]) -> list[str]:
        found: list[str] = []
        for chunk in in_chunks(torrent_ids):
            found += await self.session.scalars(
                select(Torrent.hash).where(Torrent.id.in_(chunk), Torrent.hash.is_not(None)))
        return found

    async def mark_unsent(self, torrent_ids: Collection[int]) -> None:
        """A send these rows were on the way of did not arrive: they wait to
        be sent again. One no bangumi owns keeps the folder it goes to."""
        await self._update(torrent_ids, Torrent.state == TorrentState.DOWNLOADING,
                           Torrent.downloaded == False,  # noqa: E712
                           state=TorrentState.PENDING, moving_to=None,
                           pikpak_cloud_path=case((Torrent.bangumi_id.is_(None), Torrent.pikpak_cloud_path)))

    async def set_folder(self, torrent_ids: Collection[int], save_path: str) -> None:
        """Where these rows no bangumi owns go, unless they are on their way
        already."""
        await self._update(torrent_ids, Torrent.bangumi_id.is_(None), Torrent.state != TorrentState.DOWNLOADING,
                           Torrent.downloaded == False, pikpak_cloud_path=save_path)  # noqa: E712

    async def _update(self, torrent_ids: Collection[int], *conditions, **values) -> int:
        """How many rows were written."""
        written = 0
        for chunk in in_chunks(torrent_ids):
            written += (await self.session.execute(
                update(Torrent).where(Torrent.id.in_(chunk), *conditions).values(**values)
                .execution_options(synchronize_session="fetch"))).rowcount
        return written

    async def _with_owner(self, torrent_id: int, waits):
        from sqlalchemy.orm import joinedload

        from module.domain.models.bangumi import Bangumi
        stmt = (
            select(Torrent, Bangumi)
            .join(Bangumi, Bangumi.id == Torrent.bangumi_id)
            .options(joinedload(Bangumi.series, innerjoin=True))
            .where(
                Torrent.id == torrent_id,
                waits,
                self._subscribable(Bangumi),
            )
            .execution_options(populate_existing=True)
        )
        row = (await self.session.execute(stmt)).first()
        return None if row is None else (row[0], row[1])

    async def sendable_with_owner(self, torrent_id: int):
        """``(torrent, bangumi)`` while ``get_downloadable`` still returns the
        torrent and the bangumi's filter lets it through (or the owner picked
        it), else None: what a send takes, what a re-download may queue and
        what the Torrents list calls queued.

        Reads both rows again, so a disable, re-download or move committed
        since ``get_downloadable`` is seen, and the bangumi's save path and
        filter are the current ones.
        """
        return self._let_through(await self._with_owner(torrent_id, self._waits_to_be_sent()))

    async def to_send(self, torrent_id: int) -> Optional[tuple[Torrent, str]]:
        """The row and the folder it goes to while a send to qBittorrent takes
        it, read again: one ``sendable_with_owner`` returns, or one no bangumi
        owns (a collect of a show not saved) that names its folder. None for
        one with no hash: nothing could tell whether it arrived."""
        if found := await self.sendable_with_owner(torrent_id):
            row, folder = found[0], found[1].save_path
        else:
            row = (await self.session.execute(
                select(Torrent).where(Torrent.id == torrent_id, self._waits_ownerless())
                .execution_options(populate_existing=True))).scalar_one_or_none()
            folder = "" if row is None else row.pikpak_cloud_path or ""
        return (row, folder) if row is not None and row.hash else None

    async def waiting_rows(self) -> list[Torrent]:
        """Every row ``to_send`` takes, and those that would be taken had they
        a hash."""
        ownerless = await self.session.execute(select(Torrent).where(self._waits_ownerless()))
        return [*await self.get_sendable(), *ownerless.scalars()]

    @staticmethod
    def _waits_ownerless():
        return and_(
            Torrent.bangumi_id.is_(None), Torrent.pikpak_cloud_path.is_not(None), Torrent.url != "",
            Torrent.downloaded == False,  # noqa: E712
            Torrent.state.not_in([TorrentState.EXCLUDED, TorrentState.DOWNLOADING]),
        )

    async def wanted_with_owner(self, torrent_id: int):
        """``sendable_with_owner`` whether or not the row is marked
        downloaded: the owner still wants it sent (card enabled and not
        waiting for review, row not excluded, with a link, through the
        filter or picked). A dispatch that saw another one's attempt live may
        already have marked the row downloaded for that attempt."""
        return self._let_through(await self._with_owner(torrent_id, self._has_owner_and_link()))

    @staticmethod
    def _let_through(rows):
        if rows is None or not (rows[0].picked or not excludes_by_filter(rows[0].name, rows[1].filter)):
            return None
        return rows

    async def requeue_unsent(self, torrent_id: int) -> None:
        """The row waits for the downloader again: the attempt it was marked
        downloaded for ended before any task (refused or withdrawn)."""
        await self.session.execute(
            update(Torrent).where(Torrent.id == torrent_id, Torrent.downloaded == True)  # noqa: E712
            .values(downloaded=False).execution_options(synchronize_session="fetch")
        )

    async def queue_again(self, torrent_ids: Collection[int]) -> None:
        """These rows wait for the downloader as if never sent: their files
        went, or were never kept."""
        await self._update(torrent_ids, **self._NO_FILE)
        await self._update(torrent_ids, Torrent.state == TorrentState.DOWNLOADING, state=TorrentState.PENDING)

    async def get_sendable(self) -> list[Torrent]:
        """``get_downloadable`` less the torrents their bangumi's filter
        excludes and the owner did not pick: every row ``sendable_with_owner``
        takes."""
        from module.domain.models.bangumi import Bangumi
        stmt = (
            select(Torrent, Bangumi.filter)
            .join(Bangumi, Bangumi.id == Torrent.bangumi_id)
            .where(self._waits_to_be_sent(), self._subscribable(Bangumi))
        )
        rows = (await self.session.execute(stmt)).all()
        return [torrent for torrent, filter_ in rows
                if torrent.picked or not excludes_by_filter(torrent.name, filter_)]

    async def mark_downloaded_if_downloadable(
        self,
        torrent_id: int,
        torrent_hash: str | None,
        bangumi_id: int,
        save_path: str,
    ) -> bool:
        """Record one accepted submit on the row still waiting for it.

        A row the user re-downloaded or moved since is left as it is, and so
        is a new row that reuses the id of a deleted one. A bangumi disabled
        meanwhile while keeping its files still gets the row recorded: the
        downloader holds the task. Returns whether the row was written.
        """
        stmt = (
            update(Torrent)
            .where(
                self._is_row(torrent_id, torrent_hash, bangumi_id),
                self._waits_for_downloader(),
            )
            .values(**self._NO_FILE | {"downloaded": True, "pikpak_cloud_path": save_path})
            .execution_options(synchronize_session="fetch")
        )
        result = await self.session.execute(stmt)
        return result.rowcount == 1

    async def mark_downloaded_by_attempt(self, torrent_id: int) -> bool:
        """An inbox attempt that spoke for the torrent (``row_of_attempt``)
        finished downloading: the row is downloaded, so a refresh never sends
        it again, also when a crash lost the refresh's own record of the
        submit. Only a row still waiting for the downloader is written.
        Returns whether the row was written."""
        stmt = (
            update(Torrent)
            .where(Torrent.id == torrent_id, self._waits_for_downloader())
            .values(**self._NO_FILE | {"downloaded": True})
            .execution_options(synchronize_session="fetch")
        )
        result = await self.session.execute(stmt)
        return result.rowcount == 1

    @staticmethod
    def _is_row(torrent_id: int, torrent_hash: str | None, bangumi_id: int):
        return and_(
            Torrent.id == torrent_id,
            Torrent.hash == torrent_hash,
            Torrent.bangumi_id == bangumi_id,
        )

    @staticmethod
    def _waits_for_downloader():
        return and_(
            Torrent.downloaded == False,  # noqa: E712
            TorrentRepository._has_owner_and_link(),
        )

    @staticmethod
    def _waits_to_be_sent():
        """``_waits_for_downloader`` and not on its way already."""
        return and_(
            TorrentRepository._waits_for_downloader(),
            Torrent.state != TorrentState.DOWNLOADING,
        )

    @staticmethod
    def _has_owner_and_link():
        return and_(
            Torrent.state != TorrentState.EXCLUDED,
            Torrent.bangumi_id.is_not(None),
            Torrent.url.is_not(None),
            Torrent.url != "",
        )

    @staticmethod
    def _subscribable(bangumi):
        return and_(
            bangumi.active == True,  # noqa: E712
            bangumi.deleted == False,  # noqa: E712
            bangumi.pending_review == False,  # noqa: E712
        )

    @staticmethod
    def is_excluded(torrent: Torrent) -> bool:
        return torrent.state == TorrentState.EXCLUDED

    async def lift_exclusion(self, torrent_id: int) -> None:
        """The owner takes a video of a release they had excluded (a pack
        they did not want), so it is theirs again and the episode it plays
        counts on its card. It stays ``downloaded``: nothing fetches it
        again."""
        await self.session.execute(
            update(Torrent).where(Torrent.id == torrent_id, Torrent.state == TorrentState.EXCLUDED)
            .values(state=TorrentState.PENDING).execution_options(synchronize_session="fetch")
        )

    async def mark_renamed(
        self, id: int, file_count: int, cloud_path: Optional[str] = None, *, keep_time: bool = False
    ) -> Torrent:
        """``keep_time``: a file named before was there to watch since then."""
        torrent = await self.session.get(Torrent, id)
        if not torrent:
            raise ValueError(f"Torrent with id {id} not found")

        if torrent.renamed_at is None or not keep_time:
            torrent.renamed_at = datetime.now(timezone.utc)
        torrent.renamed_file_count = file_count
        torrent.rename_status = RenameStatus.DONE
        torrent.rename_conflict_target = None
        torrent.rename_error = None
        if cloud_path:
            torrent.pikpak_cloud_path = cloud_path

        await self.session.flush()
        await self.session.refresh(torrent)
        return torrent

    async def clear_rename_conflict(self, id: int) -> None:
        """Move a CONFLICT or ERROR row back to PENDING so the next rename
        tick retries it. One that was put away was there once, and is looked
        for again."""
        torrent = await self.session.get(Torrent, id)
        if not torrent:
            raise ValueError(f"Torrent with id {id} not found")
        torrent.rename_status = RenameStatus.PENDING
        torrent.rename_conflict_target = None
        torrent.rename_error = None
        if torrent.held is False:
            torrent.held = True
        await self.session.flush()

    async def nothing_to_settle(self, torrent_ids: Collection[int]) -> None:
        """These torrents have no file for their episodes any more: replaced,
        lost, let go of or put away. Whether they were ever named stays as it
        is (``was_named``)."""
        await self._update(torrent_ids, rename_status=RenameStatus.DONE, rename_conflict_target=None,
                           rename_error=None)

    async def put_away(self, torrent_ids: Collection[int]) -> None:
        """These torrents go, with what is on its way of them: nothing is left
        to name and no refresh sends them again, unless ``queue_again``
        follows."""
        await self.nothing_to_settle(torrent_ids)
        await self._update(torrent_ids, held=False)
        await self._update(torrent_ids, Torrent.downloaded == False,  # noqa: E712
                           downloaded=True, state=TorrentState.PENDING)

    async def stand_by(self, torrent_ids: Collection[int]) -> None:
        """Another release has the episode and no question about these is
        open: no name is in their way any more, and their files stay as they
        are until a switch takes one up."""
        await self._update(torrent_ids, Torrent.rename_status == RenameStatus.CONFLICT,
                           Torrent.rename_error.is_(None), rename_status=RenameStatus.STANDBY,
                           rename_conflict_target=None)

    async def get_rename_conflicts(
        self, bangumi_id: Optional[int] = None
    ) -> list[Torrent]:
        """Return all torrents whose rename stopped on a name conflict or
        failed (``ERROR``, retried every tick): the ones the user should see.

        Optionally narrow to a single bangumi.
        """
        stmt = select(Torrent).where(
            Torrent.rename_status.in_([RenameStatus.CONFLICT, RenameStatus.ERROR]),
            Torrent.state != TorrentState.EXCLUDED,
        )
        if bangumi_id is not None:
            stmt = stmt.where(Torrent.bangumi_id == bangumi_id)
        stmt = stmt.order_by(Torrent.bangumi_id, Torrent.id)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def check_new_by_hash(
        self, hashes: list[Optional[str]], bangumi_id: int
    ) -> list[Optional[str]]:
        normalized = [normalize_hash(h) for h in hashes]
        existing_stmt = select(Torrent.hash).where(
            and_(
                Torrent.hash.in_([h for h in normalized if h is not None]),
                Torrent.bangumi_id == bangumi_id,
            )
        )
        result = await self.session.execute(existing_stmt)
        existing_hashes = set(result.scalars().all())

        new_hashes: list[Optional[str]] = []
        for h in normalized:
            if h is None:
                new_hashes.append(h)
            elif h not in existing_hashes:
                new_hashes.append(h)
        
        return new_hashes

    async def mark_downloaded(self, id: int) -> None:
        torrent = await self.session.get(Torrent, id)
        if not torrent:
            raise ValueError(f"Torrent with id {id} not found")
        
        torrent.downloaded = True
        await self.session.flush()

    async def get_by_id(self, id: int, fresh: bool = False) -> Optional[Torrent]:
        return await self.session.get(Torrent, id, populate_existing=fresh)

    async def get_all(self) -> list[Torrent]:
        stmt = select(Torrent)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_by_bangumi_with_homepage(self, bangumi_id: int) -> Optional[Torrent]:
        stmt = (
            select(Torrent)
            .where(
                and_(
                    Torrent.bangumi_id == bangumi_id,
                    Torrent.homepage.is_not(None),
                    Torrent.homepage != "",
                )
            )
            .order_by(Torrent.id)
        )
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def delete_by_bangumi(self, bangumi_id: int) -> None:
        stmt = delete(Torrent).where(Torrent.bangumi_id == bangumi_id)
        await self.session.execute(stmt)
        await self.session.flush()

    async def delete_by_rss(self, rss_id: int) -> None:
        stmt = delete(Torrent).where(Torrent.rss_id == rss_id)
        await self.session.execute(stmt)
        await self.session.flush()

    async def delete_all(self) -> None:
        stmt = delete(Torrent)
        await self.session.execute(stmt)
        await self.session.flush()

    async def backfill_mikan_ids(
        self,
        torrent_id: int,
        mikan_bangumi_id: Optional[int],
        mikan_subgroup_id: Optional[int],
    ) -> None:
        """One-shot setter used by scripts/backfill_series.py. Idempotent —
        overwrites whatever is currently stored."""
        stmt = (
            update(Torrent)
            .where(Torrent.id == torrent_id)
            .values(
                mikan_bangumi_id=mikan_bangumi_id,
                mikan_subgroup_id=mikan_subgroup_id,
            )
        )
        await self.session.execute(stmt)
        await self.session.flush()


def _row_columns(torrent, attempt) -> tuple:
    """The columns of a ``_Row``."""
    return (torrent.id, torrent.hash, torrent.downloaded, torrent.renamed_at,
            attempt.id, attempt.state, attempt.finished_at, attempt.pikpak_task_id)


def _facts(row: _Row, asked: dict[str, TrackedTorrent]) -> EpisodeFacts:
    """An episode the ledger holds no official video of: what its torrent
    and its newest attempt say. ``asked`` takes the attempt's task."""
    key = row.hash.lower() if row.hash else None
    if not row.before_the_ledger:
        key = row.task_id
        if key is not None:
            asked[key] = TrackedTorrent(row.hash or "", "", task_id=key)
    return EpisodeFacts(key, done_since(
        downloaded=bool(row.downloaded),
        renamed_at=row.renamed_at,
        newest_state=AttemptState(row.state) if row.state is not None else None,
        newest_finished_at=row.finished_at,
    ))


def _official_facts(
    video: _Official, kept: bool, row: _Row, asked: dict[str, TrackedTorrent]
) -> EpisodeFacts:
    """An episode whose official video the ledger holds: done since the
    cloud last showed it, until a read shows it trashed or gone. ``row`` is
    the torrent it came from. A scan sees it as the task whose root file it
    is, else as the file itself in its Season folder; one from before the
    ledger whose torrent was never sent again as the torrent's hash; a file
    the owner ``kept`` (of no torrent) not at all. A later download of the
    torrent that completed counts beside it (``newer``)."""
    there = Seen(video.seen) not in _GONE
    if kept:
        return EpisodeFacts(None, KNOWN_LONG_AGO if there else None)
    newer = None
    if row.id is not None and row.downloaded and row.attempt_id != video.attempt_id and (
            row.state is not None and AttemptState(row.state) is AttemptState.COMPLETE):
        newer = _facts(row, asked)
    if video.attempt_id is None and row.before_the_ledger:
        key = row.hash.lower() if row.hash else None
    else:
        if video.task_id is not None and video.root_file_id == video.file_id:
            tracked = TrackedTorrent(row.hash or "", "", task_id=video.task_id)
        else:
            tracked = TrackedTorrent(row.hash or "", "", file_id=video.file_id, folder_id=video.folder_id)
        key = tracked.key
        asked[key] = tracked
    read_live = Seen(video.seen) is Seen.LIVE and video.seen_at is not None
    return EpisodeFacts(key, (video.seen_at if read_live else KNOWN_LONG_AGO) if there else None, newer)
