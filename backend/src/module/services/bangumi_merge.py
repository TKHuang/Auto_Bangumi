"""Atomic merge transaction for two bangumi rows (spec §11.2).

Both `scripts/migrate_duplicates.py` and the future
`POST /api/v1/bangumi/merge` route (Plan 05) call this service. It is the
single chokepoint that:

  1. Verifies the (winner, loser) pair is not blacklisted (spec §11.4).
  2. Moves every torrent on `loser_id` to `winner_id`, dropping any that
     would violate the (hash, bangumi_id) UNIQUE on the winner side: the
     winner's own row takes over the owner's pick and, with qBittorrent, the
     download when the row that goes knows more of it: only that one was sent
     or is there, or it is the one the settle told where the torrent is
     (`TorrentRepository.take_over`). Of a
     release the owner left out of the winner, what is on its way is to be
     removed: no card has it any more.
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
from module.domain.models.torrent import RenameStatus, Torrent, TorrentState
from module.repositories.bangumi import BangumiRepository
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.merge_history import BangumiMergeHistoryRepository
from module.repositories.torrent import TorrentRepository
from module.services.download_removal import CardsHeld, decide_removal, refuse_held
from module.services.episode_slots import copy_gone_versions, move_releases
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
    """What an undo needs to make the row again, before anything of it is
    taken over."""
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
        "pikpak_cloud_path": t.pikpak_cloud_path,
        "moving_to": t.moving_to,
        "renamed_at": t.renamed_at,
        "renamed_file_count": t.renamed_file_count,
        "held": t.held,
    }


def _read_back(column: str, value):
    """A column of a torrent as the history (JSON) has it."""
    if column == "state":
        return TorrentState(value)
    if column == "rename_status":
        return RenameStatus(value)
    return datetime.fromisoformat(value) if column == "renamed_at" and value else value


_RESTORED = ("rss_id", "name", "url", "hash", "homepage", "downloaded", "held", "picked", "state",
             "pikpak_cloud_path", "moving_to", "renamed_at", "renamed_file_count")
"""What the entry of a dropped torrent gives its row back. The settle names its
files anew."""

_DOWNLOAD = ("state", "downloaded", "held", "pikpak_cloud_path", "moving_to", "renamed_at", "renamed_file_count")

_NAMING = ("renamed_at", "renamed_file_count", "rename_status", "rename_conflict_target", "rename_error")
"""What a row says of the names of its files."""

_KEPT = "kept"
"""In a dropped torrent's entry: the winner's row that stands for it, the
columns of that row the merge changed, each ``[before, after]``, and whether
it had no download before and has that one now (``moved``; an entry from
before that was done has none), with what it said of its download before
(``was``)."""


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


def _episodes_differ(one: Bangumi, other: Bangumi) -> bool:
    """The two cards are of other shows, or count the episodes another way."""
    return (one.series_id, one.offset or 0) != (other.series_id, other.offset or 0)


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
        if _episodes_differ(old, new):
            await move_releases(self.session, torrent_ids, old, new, settings.bangumi_manage.rename_method)
        elif old.save_path == new.save_path:
            return
        await self._torrent_repo.ask_to_settle([new.id], lost=False)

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
        doubles: dict[int, Torrent] = {}
        """By ID the loser's rows of torrents the winner has too, with its row."""

        # --- Execute: move or drop each loser torrent ---
        for t in loser_torrents:
            if t.hash is not None and (kept := winner_torrents.get(t.hash)) is not None:
                entry = _serialize_torrent(t)
                before, was = self._torrent_repo.progress(kept), _serialize_torrent(kept)
                if ledger_enabled(settings):
                    changed = self._torrent_repo.take_over(kept, t, download=False)
                else:
                    changed = self._torrent_repo.take_over(kept, t)
                    if kept.state is TorrentState.EXCLUDED:
                        await decide_removal(self.session, [t], [loser_id], files=False)
                dropped.append(entry | {_KEPT: {
                    "id": kept.id, "changed": changed, "moved": self._torrent_repo.progress(kept) > before,
                    "was": {column: was[column] for column in _DOWNLOAD}}})
                doubles[t.id] = kept
            else:
                t.bangumi_id = winner_id
                moved.append(t.id)

        await self.session.flush()
        if not ledger_enabled(settings):
            await copy_gone_versions(self.session, await self._without_versions(doubles), loser, winner,
                                     settings.bangumi_manage.rename_method)
            await self._slots.leave_slots(doubles)
        for t in loser_torrents:
            if t.id in doubles:
                await self.session.delete(t)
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
        for t_dict in json.loads(history.dropped_torrents or "[]"):
            await self._restore(t_dict, winner, loser)

        # Mark history row as undone.
        history.undone_at = datetime.now(timezone.utc)
        history.undone_by = undone_by

        await self.session.flush()
        return history

    async def _without_versions(self, doubles: dict[int, Torrent]) -> dict[int, int]:
        """The loser's rows of torrents the winner has too, with the winner's
        row, where that one is in no episode yet and the winner wants it."""
        return {i: kept.id for i, kept in doubles.items()
                if kept.state is not TorrentState.EXCLUDED and not await self._slots.members_of_torrent(kept.id)}

    async def _restore(self, entry: dict, winner: Bangumi, loser: Bangumi) -> None:
        """Make the loser's row of a dropped torrent again, and have the
        winner's give back what it took over. With qBittorrent the winner's
        row stood for the download of both since the merge: it says where that
        is now, and one that went meanwhile comes back for neither: the
        episodes of both say that it is gone, and the owner downloads it again
        for the show that has no other."""
        restored = Torrent(bangumi_id=loser.id, **{
            column: _read_back(column, entry[column])
            for column in _RESTORED if entry.get(column) is not None})
        if restored.was_put_away:
            restored.rename_status = RenameStatus.DONE
        self.session.add(restored)
        await self.session.flush()
        kept = entry.get(_KEPT)
        row = await self._torrent_repo.get_by_id(kept["id"], fresh=True) if kept else None
        left_out = row is None or row.state is TorrentState.EXCLUDED
        if not ledger_enabled(settings) and self._torrent_repo.progress(restored):
            if not left_out and "moved" in kept:
                self._torrent_repo.say_download_of(restored, row)
            elif not restored.downloaded:
                # What was on its way went with the winner's decision.
                await self._torrent_repo.queue_again([restored.id])
        if not left_out:
            if not ledger_enabled(settings) and (restored.downloaded or restored.state is TorrentState.DOWNLOADING):
                await copy_gone_versions(self.session, {row.id: restored.id}, winner, loser,
                                         settings.bangumi_manage.rename_method)
            await self._give_back(row, kept)

    async def _give_back(self, row: Torrent, kept: dict) -> None:
        """What the winner's row took over from the dropped one goes back: the
        download wherever it is now, anything else where it is still what the
        merge wrote. A release both cards had stays with both, where it is
        now; the one that named its files before the merge does so again."""
        moved = kept.get("moved", False) and not ledger_enabled(settings)
        if moved:
            await self._slots.leave_slots([row.id])
            await self._torrent_repo.queue_again([row.id])
            for column, value in kept["was"].items():
                setattr(row, column, _read_back(column, value))
            if row.was_put_away:
                row.rename_status = RenameStatus.DONE
        elif self._torrent_repo.progress(row):
            if any(column in kept["changed"] for column in _NAMING):
                await self._slots.leave_slots([row.id])
                await self._torrent_repo.settle_again([row.id])
                for column in _NAMING:
                    if column in kept["changed"]:
                        setattr(row, column, _read_back(column, kept["changed"][column][0]))
            return
        for column, (before, after) in kept["changed"].items():
            if (column in _RESTORED and not (moved and column in _DOWNLOAD)
                    and getattr(row, column) == _read_back(column, after)):
                setattr(row, column, _read_back(column, before))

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
