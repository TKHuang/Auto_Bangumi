from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import NamedTuple, Optional, Union

from sqlalchemy import and_, case, delete, distinct, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from module.domain.card_completion import KNOWN_LONG_AGO, EpisodeFacts, done_since
from module.domain.filters import excludes_by_filter
from module.domain.ledger_states import AttemptState, Placement, Seen
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import CloudFile, DownloadAttempt
from module.domain.models.torrent import (
    RenameStatus,
    Torrent,
    TorrentState,
    normalize_hash,
)
from module.domain.value_objects import OwnedTorrents, TrackedTorrent, folder_contains
from module.repositories.batching import in_chunks


class VisibleCounts(NamedTuple):
    """A bangumi's visible torrents and the episodes they make up."""

    torrents: int
    episodes: int


class CardEpisodes(NamedTuple):
    """A card's visible torrents and what the database says of each of its
    episodes."""

    torrents: int
    episodes: list[EpisodeFacts]


@dataclass(frozen=True)
class OfficialFile:
    """An episode whose active release no torrent brought: a file that held
    its official name, which the owner kept over a duplicate and the ledger
    took as the official video (``services/name_holder.py``). It stands for
    the episode while the ledger holds that file official and the cloud last
    showed it live."""

    slot_id: int


Episode = Union[Torrent, OfficialFile, None]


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
        holds under the same (hash, bangumi_id). SQLite spends an
        AUTOINCREMENT id on every INSERT it ignores, so the refresh that
        sees each known torrent again must not send one."""
        hashes = [value["hash"] for value in values if value["hash"] is not None]
        taken: set[tuple[str, Optional[int]]] = set()
        for chunk in in_chunks(hashes):
            rows = await self.session.execute(
                select(Torrent.hash, Torrent.bangumi_id).where(Torrent.hash.in_(chunk))
            )
            taken.update((row.hash, row.bangumi_id) for row in rows)

        new: list[dict] = []
        for value in values:
            if value["hash"] is not None:
                key = (value["hash"], value["bangumi_id"])
                if key in taken:
                    continue
                taken.add(key)
            new.append(value)
        return new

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

    async def tracked_with_ownership(self, hashes: list[str]) -> OwnedTorrents:
        """``tracked_by_hashes`` for a delete or move of exactly ``hashes``.

        A torrent owns its folder when it belongs to a bangumi and no torrent
        outside ``hashes`` can have files there. The second part is queried
        each time the downloader asks, so it sees rows committed meanwhile.
        """
        rows = (await self.get_by_hashes(hashes)).values()
        in_bangumi = {t.hash.lower() for t in rows if t.hash and t.bangumi_id is not None}
        return self._owned(self.tracked(rows), in_bangumi, hashes)

    def deleted_with_ownership(
        self, hashes: list[str], tracked: list[TrackedTorrent], series_id: int
    ) -> OwnedTorrents:
        """``tracked_with_ownership`` for rows of one bangumi already deleted.

        ``tracked`` and ``series_id`` were read before the delete. Each of
        ``hashes`` was that bangumi's, so its tracked torrents may own their
        folder; the folder check still queries each time the downloader asks.
        """
        mine = set(self._norm_list(hashes))
        torrents = [t for t in tracked if t.hash in mine]
        return self._owned(torrents, mine, hashes, series_ids=[series_id])

    def _owned(
        self,
        torrents: list[TrackedTorrent],
        in_bangumi: set[str],
        hashes: list[str],
        series_ids: Collection[int] = (),
    ) -> OwnedTorrents:

        async def owns_folder(torrent: TrackedTorrent) -> bool:
            return torrent.hash in in_bangumi and not await self.path_shared_with_others(
                torrent.save_path, hashes, series_ids
            )

        return OwnedTorrents(torrents=torrents, owns_folder=owns_folder)

    async def record_moved(self, hashes: list[str], save_path: str) -> None:
        """Point each hash's row at the folder its files were moved to."""
        for torrent_hash in hashes:
            torrent = await self.get_by_hash(torrent_hash)
            if torrent:
                torrent.pikpak_cloud_path = save_path
        await self.session.flush()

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
            .values(downloaded=True, state=TorrentState.EXCLUDED)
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

    async def get_visible_units_by_bangumi_ids(
        self, bangumi_ids: Collection[int]
    ) -> dict[int, list[Episode]]:
        """Each bangumi's episodes, one query per chunk of ids. An episode is
        given as the torrent whose download says it is there: the slot's
        active release (whichever bangumi it belongs to), or the torrent
        itself when it is in no slot; ``OfficialFile`` for a slot whose
        active member has no torrent and whose official video the ledger
        holds and last read live; None for a slot with no active release.

        Every id is a key, with an empty list when it has no visible torrent."""
        active_member = aliased(SlotMember)
        active_torrent = aliased(Torrent)
        active_file = aliased(CloudFile)
        grouped: dict[int, dict[tuple[bool, int], Episode]] = {
            bangumi_id: {} for bangumi_id in bangumi_ids
        }
        for chunk in in_chunks(grouped):
            stmt = (
                select(Torrent, SlotMember.slot_id, active_torrent, active_file.id)
                .select_from(Torrent)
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
                .outerjoin(
                    active_file,
                    and_(
                        active_member.torrent_id.is_(None),
                        active_file.id == active_member.file_ref,
                        active_file.slot_id == EpisodeSlot.id,
                        active_file.placement == Placement.OFFICIAL,
                        active_file.seen == Seen.LIVE,
                    ),
                )
                .where(
                    Torrent.bangumi_id.in_(chunk),
                    Torrent.state != TorrentState.EXCLUDED,
                )
                .order_by(Torrent.id, SlotMember.slot_id)
            )
            for torrent, slot_id, active, kept_file in (await self.session.execute(stmt)).all():
                episodes = grouped[torrent.bangumi_id]
                if slot_id is None:
                    episodes[(False, torrent.id)] = torrent
                elif kept_file is not None:
                    episodes[(True, slot_id)] = OfficialFile(slot_id)
                else:
                    episodes[(True, slot_id)] = active
        return {bangumi_id: list(episodes.values()) for bangumi_id, episodes in grouped.items()}

    async def card_episodes(self, bangumi_ids: Collection[int]) -> dict[int, CardEpisodes]:
        """Each card's visible torrents and episodes, one statement per
        ``IN_CHUNK`` ids. An episode is the torrent that stands for it: the
        slot's active release (whichever bangumi it belongs to), or the
        torrent itself when it is in no slot; it is done since it was renamed,
        else since its newest download attempt completed
        (``domain/card_completion.py``). A slot whose official video is a file
        the owner kept, held official and last read live, is done with no
        hash; a slot with no active release is not done.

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
        torrents: dict[int, set[int]] = {bangumi_id: set() for bangumi_id in bangumi_ids}
        grouped: dict[int, dict[tuple[bool, int], EpisodeFacts]] = {
            bangumi_id: {} for bangumi_id in bangumi_ids
        }
        for chunk in in_chunks(grouped):
            stmt = (
                select(
                    Torrent.id, Torrent.bangumi_id, Torrent.hash, Torrent.downloaded,
                    Torrent.renamed_at, own_attempt.state, own_attempt.finished_at,
                    SlotMember.slot_id, active_torrent.id, active_torrent.hash,
                    active_torrent.downloaded, active_torrent.renamed_at,
                    active_attempt.state, active_attempt.finished_at, active_file.id,
                )
                .select_from(Torrent)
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
                        active_member.torrent_id.is_(None),
                        active_file.id == active_member.file_ref,
                        active_file.slot_id == EpisodeSlot.id,
                        active_file.placement == Placement.OFFICIAL,
                        active_file.seen == Seen.LIVE,
                    ),
                )
                .where(
                    Torrent.bangumi_id.in_(chunk),
                    Torrent.state != TorrentState.EXCLUDED,
                )
                .order_by(Torrent.id, SlotMember.slot_id)
            )
            for (
                torrent_id, bangumi_id, torrent_hash, downloaded, renamed_at, state, finished_at,
                slot_id, active_id, active_hash, active_downloaded, active_renamed_at,
                active_state, active_finished_at, kept_file,
            ) in (await self.session.execute(stmt)).all():
                torrents[bangumi_id].add(torrent_id)
                episodes = grouped[bangumi_id]
                if slot_id is None:
                    episodes[(False, torrent_id)] = _facts(
                        torrent_hash, downloaded, renamed_at, state, finished_at
                    )
                elif kept_file is not None:
                    episodes[(True, slot_id)] = EpisodeFacts(None, KNOWN_LONG_AGO)
                elif active_id is None:
                    episodes[(True, slot_id)] = EpisodeFacts(None, None)
                else:
                    episodes[(True, slot_id)] = _facts(
                        active_hash, active_downloaded, active_renamed_at,
                        active_state, active_finished_at,
                    )
        return {
            bangumi_id: CardEpisodes(len(torrents[bangumi_id]), list(episodes.values()))
            for bangumi_id, episodes in grouped.items()
        }

    async def visible_counts_by_bangumi(self) -> dict[int, VisibleCounts]:
        """{bangumi_id: its visible torrents and episodes}, in one query. A
        bangumi with no visible torrent is absent."""
        episode = case(
            (SlotMember.slot_id.is_not(None), -SlotMember.slot_id), else_=Torrent.id
        )
        stmt = (
            select(
                Torrent.bangumi_id,
                func.count(distinct(Torrent.id)),
                func.count(distinct(episode)),
            )
            .select_from(Torrent)
            .outerjoin(SlotMember, SlotMember.torrent_id == Torrent.id)
            .where(
                Torrent.bangumi_id.is_not(None),
                Torrent.state != TorrentState.EXCLUDED,
            )
            .group_by(Torrent.bangumi_id)
        )
        return {
            bangumi_id: VisibleCounts(torrents, episodes)
            for bangumi_id, torrents, episodes in await self.session.execute(stmt)
        }

    async def visible_counts_of(self, bangumi_ids: Collection[int]) -> dict[int, int]:
        """{bangumi_id: its visible torrent rows} for these bangumi only, in
        one query per chunk. A bangumi with none is absent."""
        counts: dict[int, int] = {}
        for chunk in in_chunks(list(bangumi_ids)):
            result = await self.session.execute(
                select(Torrent.bangumi_id, func.count(Torrent.id))
                .where(
                    Torrent.bangumi_id.in_(chunk),
                    Torrent.state != TorrentState.EXCLUDED,
                )
                .group_by(Torrent.bangumi_id)
            )
            counts.update((bangumi_id, count) for bangumi_id, count in result.all())
        return counts

    async def get_hashes_owned_elsewhere(
        self, hashes: list[str], owner_ids: set[int]
    ) -> set[str]:
        """Hashes that a bangumi outside ``owner_ids`` also owns.

        One info-hash can have a row under two bangumi (unique key is
        (hash, bangumi_id)). They share one downloader task and its files.
        """
        normalized = self._norm_list(hashes)
        if not normalized:
            return set()
        stmt = select(Torrent.hash).where(
            Torrent.hash.in_(normalized),
            Torrent.bangumi_id.is_not(None),
            Torrent.bangumi_id.not_in(owner_ids),
            Torrent.state != TorrentState.EXCLUDED,
        )
        result = await self.session.execute(stmt)
        return set(result.scalars().all())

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

    async def path_shared_with_others(
        self, cloud_path: str, hashes: list[str], series_ids: Collection[int] = ()
    ) -> bool:
        """True if a torrent outside ``hashes`` can have files in ``cloud_path``.

        Subtitle groups of one series share one Season folder. Fail safe: a
        row in a subfolder counts, and so does a row of the same series with
        no cloud path or no hash (its files can be anywhere in the folder),
        or one with no cloud path whose bangumi's ``path_override`` is the
        folder or inside it, whatever its series.
        The series are those of the rows of ``hashes``, plus ``series_ids``
        for rows already deleted.
        Paths are compared by ``folder_key``, as PikPak resolves them, so
        ``/a/ B`` and ``/a/B/`` are one folder.
        """
        from module.domain.models.bangumi import Bangumi

        normalized = self._norm_list(hashes)
        own_series = (
            select(Bangumi.series_id)
            .join(Torrent, Torrent.bangumi_id == Bangumi.id)
            .where(Torrent.hash.in_(normalized))
        )
        others = (
            or_(
                Torrent.hash.is_(None),
                Torrent.hash == "",
                Torrent.hash.not_in(normalized),
            ),
            Torrent.state != TorrentState.EXCLUDED,
        )
        same_series = (
            select(Torrent.id)
            .outerjoin(Bangumi, Torrent.bangumi_id == Bangumi.id)
            .where(
                *others,
                Torrent.pikpak_cloud_path.is_(None),
                or_(
                    Bangumi.series_id.in_(own_series),
                    Bangumi.series_id.in_(list(series_ids)),
                ),
            )
            .limit(1)
        )
        if (await self.session.execute(same_series)).first() is not None:
            return True
        saved_paths = (
            select(func.coalesce(Torrent.pikpak_cloud_path, Bangumi.path_override))
            .outerjoin(Bangumi, Torrent.bangumi_id == Bangumi.id)
            .where(
                *others,
                or_(
                    Torrent.pikpak_cloud_path.is_not(None),
                    Bangumi.path_override.is_not(None),
                ),
            )
            .distinct()
        )
        result = await self.session.execute(saved_paths)
        return any(folder_contains(cloud_path, p) for p in result.scalars())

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

    def _unrenamed_base_stmt(self):
        # Conflicts are user-actionable (see RenameStatus.CONFLICT) — they MUST
        # NOT be retried automatically, otherwise the renamer keeps hammering
        # the downloader for a name collision the user hasn't resolved yet and
        # the conflict status flips back to "unrenamed" forever.
        from module.domain.models.bangumi import Bangumi
        return (
            select(Torrent)
            .join(Bangumi, Bangumi.id == Torrent.bangumi_id)
            .where(
                and_(
                    Torrent.renamed_at.is_(None),
                    Torrent.state != TorrentState.EXCLUDED,
                    Torrent.rename_status != RenameStatus.CONFLICT,
                    Bangumi.active,
                    ~Bangumi.deleted,
                )
            )
        )

    async def get_unrenamed(self) -> list[Torrent]:
        result = await self.session.execute(self._unrenamed_base_stmt())
        return list(result.scalars().all())

    async def get_downloadable(self) -> list[Torrent]:
        """Torrents to send to the downloader now.

        Not downloaded, not EXCLUDED, with a URL, and owned by an active,
        non-deleted, non-pending-review bangumi.
        """
        from module.domain.models.bangumi import Bangumi
        stmt = (
            select(Torrent)
            .join(Bangumi, Bangumi.id == Torrent.bangumi_id)
            .where(self._waits_for_downloader(), self._subscribable(Bangumi))
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def downloadable_with_owner(self, torrent_id: int):
        """``(torrent, bangumi)`` while ``get_downloadable`` still returns the
        torrent, else None.

        Reads both rows again, so a disable, re-download or move committed
        since ``get_downloadable`` is seen, and the bangumi's save path and
        filter are the current ones.
        """
        return await self._with_owner(torrent_id, self._waits_for_downloader())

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
        """``downloadable_with_owner`` while the bangumi's filter also lets
        the torrent through, else None: what the PikPak inbox dispatch sends,
        and what a re-download may queue and the Torrents list calls queued."""
        rows = await self.downloadable_with_owner(torrent_id)
        if rows is None or excludes_by_filter(rows[0].name, rows[1].filter):
            return None
        return rows

    async def wanted_with_owner(self, torrent_id: int):
        """``sendable_with_owner`` whether or not the row is marked
        downloaded: the owner still wants it sent (card enabled and not
        waiting for review, row not excluded, with a link, through the
        filter). A dispatch that saw another one's attempt live may already
        have marked the row downloaded for that attempt."""
        rows = await self._with_owner(torrent_id, self._has_owner_and_link())
        if rows is None or excludes_by_filter(rows[0].name, rows[1].filter):
            return None
        return rows

    async def requeue_unsent(self, torrent_id: int) -> None:
        """The row waits for the downloader again: the attempt it was marked
        downloaded for ended before any task (refused or withdrawn)."""
        await self.session.execute(
            update(Torrent).where(Torrent.id == torrent_id, Torrent.downloaded == True)  # noqa: E712
            .values(downloaded=False).execution_options(synchronize_session="fetch")
        )

    async def get_sendable(self) -> list[Torrent]:
        """``get_downloadable`` less the torrents their bangumi's filter
        excludes: every row ``sendable_with_owner`` takes."""
        from module.domain.models.bangumi import Bangumi
        stmt = (
            select(Torrent, Bangumi.filter)
            .join(Bangumi, Bangumi.id == Torrent.bangumi_id)
            .where(self._waits_for_downloader(), self._subscribable(Bangumi))
        )
        rows = (await self.session.execute(stmt)).all()
        return [torrent for torrent, filter_ in rows if not excludes_by_filter(torrent.name, filter_)]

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
            .values(downloaded=True, pikpak_cloud_path=save_path)
            .execution_options(synchronize_session="fetch")
        )
        result = await self.session.execute(stmt)
        return result.rowcount == 1

    async def mark_downloaded_by_attempt(self, torrent_id: int) -> bool:
        """An inbox attempt of the torrent finished downloading: the row is
        downloaded, so a refresh never sends it again, also when a crash
        lost the refresh's own record of the submit. Only a row still
        waiting for the downloader is written; a re-download the owner asks
        for later starts a new attempt. Returns whether the row was
        written."""
        stmt = (
            update(Torrent)
            .where(Torrent.id == torrent_id, self._waits_for_downloader())
            .values(downloaded=True)
            .execution_options(synchronize_session="fetch")
        )
        result = await self.session.execute(stmt)
        return result.rowcount == 1

    async def clear_location_if_downloadable(
        self, torrent_id: int, torrent_hash: str | None, bangumi_id: int
    ) -> bool:
        """Forget the folder a row still waiting for the downloader names.
        Returns whether the row was written (same row, still waiting)."""
        stmt = (
            update(Torrent)
            .where(
                self._is_row(torrent_id, torrent_hash, bangumi_id),
                self._waits_for_downloader(),
            )
            .values(pikpak_cloud_path=None)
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

    async def mark_renamed(
        self, id: int, file_count: int, cloud_path: Optional[str] = None
    ) -> Torrent:
        torrent = await self.session.get(Torrent, id)
        if not torrent:
            raise ValueError(f"Torrent with id {id} not found")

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

    async def mark_rename_conflict(
        self, id: int, conflict_target: str
    ) -> None:
        """Record that the rename hit a name collision against ``conflict_target``.

        Leaves ``renamed_at`` NULL on purpose so the row doesn't pretend the
        physical file is named correctly. Sets ``rename_status=CONFLICT`` so
        ``_unrenamed_base_stmt`` skips it on the next cron tick — manual
        intervention is required (delete one of the duplicates, change the
        offset/title, then call ``clear_rename_conflict``).
        """
        torrent = await self.session.get(Torrent, id)
        if not torrent:
            raise ValueError(f"Torrent with id {id} not found")
        torrent.rename_status = RenameStatus.CONFLICT
        torrent.rename_conflict_target = conflict_target
        torrent.rename_error = None
        await self.session.flush()

    async def clear_rename_conflict(self, id: int) -> None:
        """Move a CONFLICT or ERROR row back to PENDING so the next rename
        tick retries it."""
        torrent = await self.session.get(Torrent, id)
        if not torrent:
            raise ValueError(f"Torrent with id {id} not found")
        torrent.rename_status = RenameStatus.PENDING
        torrent.rename_conflict_target = None
        torrent.rename_error = None
        await self.session.flush()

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

    async def clear_rename_status(self, bangumi_id: int) -> None:
        # Resetting rename_status back to PENDING here is important: if a row
        # was stuck on CONFLICT because the user had two torrents producing
        # the same SxxExx, and the user then changed title/season/offset,
        # the new target paths probably don't collide anymore — let the
        # renamer retry instead of leaving the row in CONFLICT forever.
        values: dict = {
            "renamed_at": None,
            "renamed_file_count": None,
            "rename_status": RenameStatus.PENDING,
            "rename_conflict_target": None,
            "rename_error": None,
        }
        stmt = (
            update(Torrent)
            .where(
                Torrent.bangumi_id == bangumi_id,
                Torrent.state != TorrentState.EXCLUDED,
            )
            .values(**values)
        )
        await self.session.execute(stmt)
        await self.session.flush()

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

    async def get_unrenamed_hashes(self) -> set[str]:
        result = await self.session.execute(self._unrenamed_base_stmt())
        torrents = result.scalars().all()
        return {t.hash.lower() for t in torrents if t.hash}

    async def mark_downloaded_by_hash(self, hash: str, bangumi_id: int, save_path: Optional[str] = None) -> int:
        normalized = self._norm(hash)
        values: dict = {"downloaded": True}
        if save_path is not None:
            values["pikpak_cloud_path"] = save_path
        stmt = (
            update(Torrent)
            .where(Torrent.hash == normalized, Torrent.bangumi_id == bangumi_id)
            .values(**values)
        )
        result = await self.session.execute(stmt)
        await self.session.flush()
        return result.rowcount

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


def _facts(
    torrent_hash: Optional[str],
    downloaded: Optional[bool],
    renamed_at: Optional[datetime],
    newest_state: Optional[str],
    newest_finished_at: Optional[datetime],
) -> EpisodeFacts:
    return EpisodeFacts(
        torrent_hash.lower() if torrent_hash else None,
        done_since(
            downloaded=bool(downloaded),
            renamed_at=renamed_at,
            newest_state=AttemptState(newest_state) if newest_state is not None else None,
            newest_finished_at=newest_finished_at,
        ),
    )
