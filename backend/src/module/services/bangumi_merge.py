"""Atomic merge transaction for two bangumi rows (spec §11.2).

Both `scripts/migrate_duplicates.py` and the future
`POST /api/v1/bangumi/merge` route (Plan 05) call this service. It is the
single chokepoint that:

  1. Verifies the (winner, loser) pair is not blacklisted (spec §11.4).
  2. Moves every torrent on `loser_id` to `winner_id`, dropping any that
     would violate the (hash, bangumi_id) UNIQUE on the winner side: the
     winner's own row takes over the owner's pick
     (`TorrentRepository.take_over`).
  3. With qBittorrent, has the settle put the files of the moved torrents
     where the winner wants them (``_rehouse``); refused while a version
     swap of either show already changed files.
  4. Unions the loser's observed_groups into the winner's.
  5. Soft-deletes the loser (deleted=True, active=False).
  6. Writes a bangumi_merge_history row capturing full snapshots.

All work happens in the calling AsyncSession's existing transaction; the
caller decides when to commit.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
from module.conf import settings
from module.domain.models.bangumi import Bangumi
from module.domain.models.merge_history import BangumiMergeHistory
from module.domain.models.torrent import Torrent, TorrentState
from module.repositories.bangumi import BangumiRepository
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.merge_history import BangumiMergeHistoryRepository
from module.repositories.torrent import TorrentRepository
from module.services.download_removal import CardsHeld, refuse_held
from module.services.ledger_runtime import ledger_enabled


def _serialize_bangumi(b: Bangumi) -> dict:
    _title = b.title
    _season = b.season
    _save_path = b.save_path
    return {
        "id": b.id,
        "rss_id": b.rss_id,
        "official_title": _title,
        "season": _season,
        "group_name": b.group_name,
        "rss_link": b.rss_link,
        "save_path": _save_path,
        "series_id": b.series_id,
        "mikan_subgroup_id": b.mikan_subgroup_id,
        "active": b.active,
        "observed_groups": b.observed_groups,
        "deleted": b.deleted,
    }


def _serialize_torrent(t: Torrent) -> dict:
    return {
        "id": t.id,
        "bangumi_id": t.bangumi_id,
        "rss_id": t.rss_id,
        "name": t.name,
        "url": t.url,
        "hash": t.hash,
        "homepage": t.homepage,
        "downloaded": t.downloaded,
        "state": t.state.value if t.state is not None else None,
        "picked": t.picked,
    }


_KEPT = "kept"
"""In a dropped torrent's entry: the winner's row that stands for it, and the
columns of that row the merge changed, each ``[before, after]``."""


def _union_groups(winner_json: Optional[str], loser_json: Optional[str]) -> str:
    """Merge two JSON-encoded group lists into a sorted union.

    Handles None, empty string, and malformed JSON gracefully — any
    undecodable input is treated as an empty list rather than crashing.
    """
    def _decode(raw: Optional[str]) -> list[str]:
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return []
        return [g for g in data if isinstance(g, str)]

    union = sorted(set(_decode(winner_json)) | set(_decode(loser_json)))
    return json.dumps(union, ensure_ascii=False)


class MergeBusy(ValueError):
    """An unfinished operation or version swap still changes files of one of
    the two cards."""


async def merge_and_commit(
    session: AsyncSession,
    *,
    winner_id: int,
    loser_id: int,
    merge_reason: str,
    merged_by: str,
) -> BangumiMergeHistory:
    """``BangumiMergeService.merge`` and its commit, in one ``mutation()``
    block: no refresh submit, enable or undo lands between the merge's
    reads and its commit. In the downloader lane: it moves torrent rows,
    which stand for downloader tasks, so a delete in flight (which read the
    hashes it owns) finishes before rows move under it. Raises ValueError
    like ``merge``."""
    async with downloader_lane(), serialized(session):
        history = await BangumiMergeService(session).merge(
            winner_id=winner_id,
            loser_id=loser_id,
            merge_reason=merge_reason,
            merged_by=merged_by,
        )
        await session.commit()
        return history


async def undo_and_commit(
    session: AsyncSession, *, history_id: int, undone_by: str
) -> BangumiMergeHistory:
    """``BangumiMergeService.undo`` and its commit, in one ``mutation()``
    block: the check that no other card the WebUI lists holds the loser's
    show and the restore see the same rows, so an enable, a subscribe or a
    refresh never brings a second card of the show back in between. Raises
    ValueError like ``undo`` (and rolls back). In the downloader lane, like
    ``merge_and_commit``."""
    async with downloader_lane(), serialized(session):
        try:
            history = await BangumiMergeService(session).undo(
                history_id=history_id, undone_by=undone_by
            )
        except ValueError:
            await session.rollback()
            raise
        await session.commit()
        return history


class BangumiMergeService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self._bangumi_repo = BangumiRepository(session)
        self._torrent_repo = TorrentRepository(session)
        self._history_repo = BangumiMergeHistoryRepository(session)
        self._slots = EpisodeVersionRepository(session)

    async def _refuse_busy(self, *cards: int) -> None:
        """An op or a swap that runs changes files by the cards, names and
        keys its episode had (``refuse_held``)."""
        try:
            await refuse_held(self.session, list(cards))
        except CardsHeld as held:
            raise MergeBusy(str(held)) from None

    async def _rehouse(self, torrent_ids: list[int], old: Bangumi, new: Bangumi) -> None:
        """These torrents went from card ``old`` to ``new``: their episodes
        are those of its show, counted its way, and the settle moves and
        names their files. PikPak files stay where the ledger has them."""
        if ledger_enabled(settings) or not torrent_ids:
            return
        if (old.series_id, old.offset or 0) != (new.series_id, new.offset or 0):
            await self._slots.leave_slots(torrent_ids)
        elif old.save_path == new.save_path:
            return
        await self._torrent_repo.ask_to_settle([new.id])

    async def merge(
        self,
        *,
        winner_id: int,
        loser_id: int,
        merge_reason: str,
        merged_by: str,
    ) -> BangumiMergeHistory:
        """Atomically merge `loser_id` into `winner_id`.

        Returns the newly created BangumiMergeHistory row.
        Raises ValueError for any precondition violation.
        """
        # --- Prepare: validate preconditions ---
        if winner_id == loser_id:
            raise ValueError("winner_id and loser_id must differ")
        await self._refuse_busy(winner_id, loser_id)

        if await self._history_repo.is_pair_blacklisted(winner_id, loser_id):
            raise ValueError(
                f"pair ({winner_id}, {loser_id}) is blacklisted (spec §11.4)"
            )

        winner = await self._bangumi_repo.get_by_id(winner_id)
        if winner is None:
            raise ValueError(f"winner bangumi id={winner_id} not found")

        loser = await self._bangumi_repo.get_by_id(loser_id)
        if loser is None:
            raise ValueError(f"loser bangumi id={loser_id} not found")

        # --- Compute: snapshot + classify torrents ---
        loser_snapshot = _serialize_bangumi(loser)

        winner_torrents = {t.hash: t for t in await self._torrent_repo.get_by_bangumi(winner_id) if t.hash is not None}

        loser_torrents = await self._torrent_repo.get_by_bangumi(loser_id)

        moved: list[int] = []
        dropped: list[dict] = []

        # --- Execute: move or drop each loser torrent ---
        for t in loser_torrents:
            if t.hash is not None and (kept := winner_torrents.get(t.hash)) is not None:
                changed = self._torrent_repo.take_over(kept, t)
                dropped.append(_serialize_torrent(t) | {_KEPT: {"id": kept.id, "changed": changed}})
                if not ledger_enabled(settings):
                    await self._slots.leave_slots([t.id])
                await self.session.delete(t)
            else:
                t.bangumi_id = winner_id
                moved.append(t.id)

        await self.session.flush()
        await self._rehouse(moved, loser, winner)

        # Union observed_groups then soft-delete the loser.
        winner.observed_groups = _union_groups(
            winner.observed_groups, loser.observed_groups
        )
        loser.deleted = True
        loser.active = False

        await self.session.flush()

        # Write the audit row; caller commits.
        history = await self._history_repo.create(
            winner_id=winner_id,
            loser_id=loser_id,
            loser_snapshot=loser_snapshot,
            moved_torrent_ids=moved,
            dropped_torrents=dropped,
            merge_reason=merge_reason,
            merged_by=merged_by,
        )
        return history

    async def undo(
        self,
        *,
        history_id: int,
        undone_by: str,
    ) -> BangumiMergeHistory:
        """Reverse a previous merge by restoring the loser bangumi.

        Raises ValueError if the history row is missing or already undone.
        The caller is responsible for committing the session.
        """
        # --- Prepare: load and validate ---
        history = await self._history_repo.get_by_id(history_id, fresh=True)
        if history is None:
            raise ValueError(f"merge history id={history_id} not found")
        if history.undone_at is not None:
            raise ValueError("merge already undone")
        if history.winner_bangumi_id is None or history.loser_bangumi_id is None:
            raise ValueError("merge participant was deleted; undo unavailable")
        await self._refuse_busy(history.winner_bangumi_id, history.loser_bangumi_id)

        # Cascade guard (spec §11.5): refuse if a newer un-undone merge
        # references either participant — the user must undo the newer
        # merge first or the identity invariant breaks.
        blockers = await self._history_repo.find_cascade_blockers(
            history_id=history.id,
            winner_id=history.winner_bangumi_id,
            loser_id=history.loser_bangumi_id,
        )
        if blockers:
            raise ValueError(
                "cascade: newer un-undone merge(s) reference this pair "
                f"(ids={blockers}); undo the newer merge first"
            )

        loser = await self._bangumi_repo.get_by_id(history.loser_bangumi_id, fresh=True)
        if loser is None:
            raise ValueError(f"loser bangumi id={history.loser_bangumi_id} missing")
        winner = await self._bangumi_repo.get_by_id(history.winner_bangumi_id, fresh=True)
        if winner is None:
            raise ValueError(f"winner bangumi id={history.winner_bangumi_id} missing")

        # One card per show: a card added for the loser's show after the
        # merge (enabled or disabled, not buried or merged away) would stand
        # beside the loser in the WebUI. The user deletes or merges it first.
        await self._refuse_taken_show(loser)

        # --- Execute: restore the loser's flags as they were before the merge ---
        snapshot = json.loads(history.loser_snapshot or "{}")
        loser.deleted = bool(snapshot.get("deleted", False))
        loser.active = bool(snapshot.get("active", True))

        # Move back torrents we had transferred to the winner. A row sent for
        # the winner names the winner's folder since before the send.
        moved_ids: list[int] = json.loads(history.moved_torrent_ids or "[]")
        back: list[int] = []
        for tid in moved_ids:
            t = await self._torrent_repo.get_by_id(tid, fresh=True)
            if t is not None and t.bangumi_id == history.winner_bangumi_id:
                t.bangumi_id = history.loser_bangumi_id
                back.append(t.id)
        await self.session.flush()
        await self._rehouse(back, winner, loser)

        # Recreate torrents that were dropped (hash-conflict duplicates).
        dropped: list[dict] = json.loads(history.dropped_torrents or "[]")
        for t_dict in dropped:
            new_t = Torrent(
                bangumi_id=history.loser_bangumi_id,
                rss_id=t_dict.get("rss_id"),
                name=t_dict["name"],
                url=t_dict["url"],
                hash=t_dict["hash"],
                homepage=t_dict.get("homepage"),
                downloaded=t_dict.get("downloaded", False),
                picked=t_dict.get("picked", False),
            )
            state_str = t_dict.get("state")
            if state_str is not None:
                try:
                    new_t.state = TorrentState(state_str)
                except ValueError:
                    pass  # unknown state — keep default
            self.session.add(new_t)
            await self._give_back(t_dict.get(_KEPT))

        # Mark history row as undone.
        history.undone_at = datetime.now(timezone.utc)
        history.undone_by = undone_by

        await self.session.flush()
        return history

    async def _give_back(self, kept: Optional[dict]) -> None:
        """What the winner's row took over from the dropped one goes back,
        column by column where it is still what the merge wrote. A release
        sent or downloaded since then stays with the winner as it is."""
        row = await self._torrent_repo.get_by_id(kept["id"], fresh=True) if kept else None
        if row is None or row.downloaded or row.state is TorrentState.DOWNLOADING:
            return
        for column, (before, after) in kept["changed"].items():
            if getattr(row, column) == after:
                setattr(row, column, TorrentState(before) if column == "state" else before)

    async def _refuse_taken_show(self, loser: Bangumi) -> None:
        holders = await self._bangumi_repo.cards_of_identity(
            loser.series_id, loser.mikan_subgroup_id, loser.rss_id, exclude=loser.id
        )
        if holders:
            raise ValueError(
                "bangumi id(s) "
                + ", ".join(str(i) for i in holders)
                + " now hold this show; delete or merge them first (undo unavailable)"
            )
