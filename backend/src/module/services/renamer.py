"""Renamer service for automatic file renaming and organization."""

from __future__ import annotations

import logging
import posixpath
import re
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized, yielding
from module.domain.episode_naming import (
    apply_offset,
    read_episode,
    rename_path,
    slot_key_of,
)
from module.domain.episode_versions import EpisodeKey, VersionPolicy
from module.domain.models.bangumi import Bangumi
from module.domain.models.torrent import RenameError, RenameStatus, Torrent
from module.domain.parser.title_parser import TitleParser
from module.domain.value_objects import (
    MEDIA_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    EpisodeFile,
    sanitize_path_component,
)
from module.repositories.bangumi import BangumiRepository
from module.repositories.torrent import TorrentRepository
from module.services.downloader.interface import (
    FileIdentity,
    RenameOutcome,
    TorrentInfo,
)
from module.services.episode_slots import (
    NAMING_METHODS,
    Candidate,
    PlanKind,
    PlanResult,
    SlotPlanner,
    VersionPlan,
    release_facts_of,
)

if TYPE_CHECKING:
    from module.services.downloader.interface import PathDownloaderProtocol

logger = logging.getLogger(__name__)


def _with_size(facts, size: int):
    return replace(facts, file_size=size)


class RenamerService:
    def __init__(
        self,
        session: AsyncSession,
        rename_method: str = "advance",
        policy: Optional[VersionPolicy] = None,
    ):
        self.session = session
        self.rename_method = rename_method
        self.parser = TitleParser()
        self.torrent_repo = TorrentRepository(session)
        self.bangumi_repo = BangumiRepository(session)
        if policy is None:
            from module.conf import settings
            from module.services.version_swap import version_policy

            policy = version_policy(settings.bangumi_manage)
        self.policy = policy

    generate_rename_path = staticmethod(rename_path)

    async def rename_all(
        self, downloader: PathDownloaderProtocol
    ) -> list[dict[str, Any]]:
        """Rename every unrenamed torrent, one bangumi at a time. The
        downloader's list of completed torrents is read once, outside the
        change queue; each bangumi's torrents are read again, renamed and
        recorded in one turn of the downloader lane, which hands the queue
        back while the downloader renames (``yielding``): a WebUI edit never
        waits for a rename, a delete or move waits for one bangumi's, and
        no rename touches rows deleted before it read them."""
        logger.debug("[Renamer] Start rename_all process.")

        unrenamed_torrents = await self.torrent_repo.get_unrenamed()
        if not unrenamed_torrents:
            logger.debug("[Renamer] No unrenamed torrents found.")
            return []

        all_torrent_info = await downloader.torrents_info(
            TorrentRepository.tracked(unrenamed_torrents), status_filter="completed"
        )
        owners = sorted({t.bangumi_id for t in unrenamed_torrents}, key=lambda i: (i is None, i or 0))

        renamed_results: list[dict[str, Any]] = []
        for owner in owners:
            async with downloader_lane(cards=[owner]), serialized(self.session):
                db_torrents = [
                    t for t in await self.torrent_repo.get_unrenamed() if t.bangumi_id == owner
                ]
                if not db_torrents:
                    continue
                bangumi_cache: dict[int, Bangumi] = {}
                if owner is not None:
                    bangumi = await self.bangumi_repo.get_by_id(owner)
                    if bangumi:
                        bangumi_cache[owner] = bangumi
                renamed_results += await self._rename(
                    yielding(downloader, self.session),
                    db_torrents,
                    all_torrent_info,
                    bangumi_cache,
                    retry_subtitles=False,
                )
        logger.debug(
            f"[Renamer] Rename_all process finished. Renamed {len(renamed_results)} torrents."
        )
        return renamed_results

    async def rename_bangumi(
        self,
        downloader: PathDownloaderProtocol,
        bangumi_id: int,
        retrigger: bool = False,
    ) -> list[dict[str, Any]]:
        """Rename one bangumi's torrents: READ them (``retrigger`` first
        clears their rename status), move them to the bangumi's current
        season folder and commit where they went, then ``_rename``. No
        write is pending while the downloader answers. In the downloader
        lane, handing the queue back for each downloader call."""
        async with downloader_lane(cards=[bangumi_id]), serialized(self.session):
            return await self._rename_bangumi(yielding(downloader, self.session), bangumi_id, retrigger)

    async def _rename_bangumi(
        self, downloader: PathDownloaderProtocol, bangumi_id: int, retrigger: bool
    ) -> list[dict[str, Any]]:
        logger.info(
            f"[Renamer] Start rename_bangumi for bangumi_id={bangumi_id}, retrigger={retrigger}"
        )

        # A caller may have saved this bangumi with a plain UPDATE in this
        # session (bangumi_rules.update_rule); read the stored row, not the
        # object the session loaded before the save.
        bangumi = await self.bangumi_repo.get_by_id(bangumi_id, fresh=True)
        if not bangumi:
            logger.warning(f"[Renamer] Bangumi {bangumi_id} not found")
            return []

        if retrigger:
            await self.torrent_repo.clear_rename_status(bangumi_id)
            await self.session.commit()
            logger.info(
                f"[Renamer] Cleared rename status for all torrents of bangumi {bangumi_id}"
            )

        bangumi_torrents = await self.torrent_repo.get_visible_by_bangumi(bangumi_id)
        if not bangumi_torrents:
            logger.warning(f"[Renamer] No torrents found for bangumi {bangumi_id}")
            return []

        target_hashes = {t.hash.lower() for t in bangumi_torrents if t.hash}
        # A hash another subscription downloaded keeps its save path on that
        # subscription's row, so read the row get_by_hash picks, not ours.
        all_torrent_info = await downloader.torrents_info(
            await self.torrent_repo.tracked_by_hashes(sorted(target_hashes)),
            status_filter="completed",
        )
        torrents_to_process = [
            t for t in all_torrent_info if t.hash.lower() in target_hashes
        ]

        logger.info(
            f"[Renamer] Found {len(torrents_to_process)} torrents for bangumi {bangumi_id}"
        )

        target_save_path = RenamerService.full_save_path(bangumi)
        hashes_to_move = []
        if target_save_path:
            for info in torrents_to_process:
                if info.save_path != target_save_path:
                    logger.info(
                        f"[Renamer] Season folder changed: '{info.save_path}' -> '{target_save_path}'"
                    )
                    hashes_to_move.append(info.hash)

        if hashes_to_move and target_save_path:
            logger.info(
                f"[Renamer] Moving {len(hashes_to_move)} torrents to '{target_save_path}'"
            )
            moved = await downloader.move_torrent(
                hashes_to_move,
                await self.torrent_repo.tracked_with_ownership(hashes_to_move),
                target_save_path,
            )
            if moved is None:
                logger.error(
                    f"[Renamer] Failed to move torrents to '{target_save_path}'"
                )
            else:
                await self.torrent_repo.record_moved(moved, target_save_path)
                await self.session.commit()
                logger.info(
                    f"[Renamer] Successfully moved {len(hashes_to_move)} torrents"
                )
                all_torrent_info = await downloader.torrents_info(
                    await self.torrent_repo.tracked_by_hashes(sorted(target_hashes)),
                    status_filter="completed",
                )

        renamed_results = await self._rename(
            downloader,
            bangumi_torrents,
            all_torrent_info,
            {bangumi.id: bangumi},
            retry_subtitles=retrigger,
        )
        logger.info(
            f"[Renamer] Rename_bangumi finished for bangumi {bangumi_id}. "
            f"Renamed {len(renamed_results)} torrents."
        )
        return renamed_results

    async def _rename(
        self,
        downloader: PathDownloaderProtocol,
        db_torrents: list[Torrent],
        all_torrent_info: list[TorrentInfo],
        bangumi_by_id: dict[int, Bangumi],
        *,
        retry_subtitles: bool,
    ) -> list[dict[str, Any]]:
        """Rename the completed torrents of ``db_torrents`` and record it.

        ``all_torrent_info`` is every completed torrent the downloader
        reported; the conflict check reads all of it. WRITE: the episode
        slot plan of each single-file torrent (``SlotPlanner``), committed.
        NETWORK, with no write pending: rename each torrent not yet renamed,
        or drive the version swap its plan started. WRITE: one short commit
        of the successes, conflicts and slots placed.
        """
        target_hashes = {t.hash.lower() for t in db_torrents if t.hash}
        torrents_to_rename = [
            t for t in all_torrent_info if t.hash.lower() in target_hashes
        ]
        logger.info(
            f"[Renamer] Processing {len(torrents_to_rename)} torrents "
            f"(filtered from {len(all_torrent_info)} total)"
        )

        db_by_hash: dict[str, Torrent] = {}
        for t in db_torrents:
            if t.hash:
                db_by_hash.setdefault(t.hash.lower(), t)

        work: list[tuple[TorrentInfo, Torrent, Bangumi, list[str], list[str]]] = []
        for torrent_info in torrents_to_rename:
            db_torrent = db_by_hash.get(torrent_info.hash.lower())
            if not db_torrent or db_torrent.renamed_at is not None:
                continue

            if not db_torrent.bangumi_id:
                logger.warning(
                    f"[Renamer] Torrent {db_torrent.id} has no bangumi_id"
                )
                continue

            bangumi = bangumi_by_id.get(db_torrent.bangumi_id)
            if not bangumi:
                logger.warning(
                    f"[Renamer] Bangumi {db_torrent.bangumi_id} not found for torrent {db_torrent.id}"
                )
                continue

            media_files, subtitle_files = self._classify_files(torrent_info.files)
            work.append((torrent_info, db_torrent, bangumi, media_files, subtitle_files))

        planned = await self._plan_versions(downloader, work)

        rename_successes: list[tuple[int, int]] = []
        rename_conflicts: list[tuple[int, str]] = []
        rename_errors: list[tuple[int, RenameError]] = []
        named: list[VersionPlan] = []
        unmanaged: list[tuple[VersionPlan, str]] = []
        planner = SlotPlanner(self.session, self.policy)

        for torrent_info, db_torrent, bangumi, media_files, subtitle_files in work:
            plan = planned.plans.get(db_torrent.id)
            if plan is not None:
                if plan.kind is PlanKind.HOLD:
                    rename_conflicts.append((db_torrent.id, plan.official_path))
                    continue
                if plan.kind in (PlanKind.STANDBY, PlanKind.DEFER, PlanKind.SWAP):
                    continue

            logger.info(
                f"[Renamer] Torrent: name='{torrent_info.name}', "
                f"hash={torrent_info.hash[:16] if torrent_info.hash else 'None'}..., "
                f"files={len(torrent_info.files)}, media={len(media_files)}"
            )

            outcome = await self._rename_torrent_files(
                torrent_info,
                db_torrent,
                bangumi,
                downloader,
                all_torrent_info,
                media_files,
                subtitle_files,
                retry_subtitles=retry_subtitles,
                holds_name=plan is not None and plan.kind is PlanKind.ACTIVE,
            )
            success, file_count, conflict_target, error = outcome
            if conflict_target is not None:
                rename_conflicts.append((db_torrent.id, conflict_target))
                if plan is not None and plan.kind is PlanKind.PLACE:
                    unmanaged.append((plan, conflict_target))
                continue

            if success:
                rename_successes.append((db_torrent.id, file_count))
                if plan is not None:
                    named.append(plan)
                logger.info(
                    f"[Renamer] Successfully renamed torrent {db_torrent.id} with {file_count} files"
                )
            else:
                error = error or RenameError.DOWNLOADER
                rename_errors.append((db_torrent.id, error))
                logger.warning(
                    f"[Renamer] Failed to rename torrent {db_torrent.id}: {error.value}"
                )

        for plan in named:
            await planner.record_named(plan)
        for plan, target in unmanaged:
            await planner.record_unmanaged(plan, target)

        renamed_results: list[dict[str, Any]] = []
        torrents_by_id = {t.id: t for t in db_torrents}
        for torrent_id, file_count in rename_successes:
            db_torrent = torrents_by_id.get(torrent_id)
            if db_torrent:
                db_torrent.downloaded = True
                db_torrent.renamed_at = datetime.now(timezone.utc)
                db_torrent.renamed_file_count = file_count
                db_torrent.rename_status = RenameStatus.DONE
                db_torrent.rename_conflict_target = None
                db_torrent.rename_error = None
            renamed_results.append(
                {"torrent_id": torrent_id, "file_count": file_count}
            )

        for torrent_id, target in rename_conflicts:
            db_torrent = torrents_by_id.get(torrent_id)
            if db_torrent:
                db_torrent.rename_status = RenameStatus.CONFLICT
                db_torrent.rename_conflict_target = target
                db_torrent.rename_error = None
            renamed_results.append(
                {"torrent_id": torrent_id, "file_count": 0, "conflict": target}
            )

        for torrent_id, error in rename_errors:
            db_torrent = torrents_by_id.get(torrent_id)
            if db_torrent:
                db_torrent.rename_status = RenameStatus.ERROR
                db_torrent.rename_error = error.value

        if rename_successes or rename_conflicts or rename_errors or named or unmanaged:
            await self.session.commit()

        await self._notify_holds(planned)
        return renamed_results

    async def _plan_versions(
        self,
        downloader: PathDownloaderProtocol,
        work: list[tuple[TorrentInfo, Torrent, Bangumi, list[str], list[str]]],
    ) -> PlanResult:
        """Plan the episode slot of every managed single-file torrent.

        Reads the sizes of the files involved first (the silent-repost rule
        compares them), then writes the plan and commits.
        """
        if self.rename_method not in NAMING_METHODS:
            return PlanResult()
        candidates: list[tuple[Candidate, str]] = []
        for torrent_info, db_torrent, bangumi, media_files, _ in work:
            if bangumi.path_override or len(media_files) != 1 or bangumi.series_id is None:
                continue
            media_path = media_files[0]
            if not isinstance(media_path, str) or not isinstance(torrent_info.save_path, str):
                continue
            ep = self._parse_episode(torrent_info, media_path, db_torrent.name, bangumi)
            if ep is None:
                continue
            facts = release_facts_of(
                db_torrent, bangumi, media_path, torrent_name=db_torrent.name or torrent_info.name
            )
            if facts is None:
                continue
            official_path = self.generate_rename_path(ep, bangumi.title, self.rename_method)
            key = EpisodeKey(
                bangumi.series_id,
                bangumi.season,
                slot_key_of(ep),
            )
            candidates.append((
                Candidate(db_torrent.id, key, official_path, facts, bangumi.title),
                torrent_info.save_path,
            ))
        if not candidates:
            return PlanResult()

        listings: dict[str, dict[str, FileIdentity]] = {}
        for folder in {folder for _, folder in candidates}:
            listings[folder] = await self._files_in(downloader, folder)
        await self.session.commit()
        active_sizes: dict[EpisodeKey, int] = {}
        sized: list[Candidate] = []
        for candidate, folder in candidates:
            files = listings.get(folder, {})
            media = next(m for t, d, _, m, _ in work if d.id == candidate.torrent_id)[0]
            own = files.get(media)
            if own is not None:
                candidate = replace(
                    candidate,
                    facts=_with_size(candidate.facts, own.size) if own.size else candidate.facts,
                    file_id=own.file_id,
                )
            for name, file in files.items():
                if (
                    file.size
                    and posixpath.splitext(name)[0] == candidate.official_stem
                    and self._is_media_file(name)
                ):
                    active_sizes[candidate.key] = file.size
            sized.append(candidate)
        can_switch = self.policy.retire_action in downloader.capabilities.retire_actions
        return await SlotPlanner(self.session, self.policy, can_switch).plan(sized, active_sizes)

    @staticmethod
    async def _files_in(downloader: PathDownloaderProtocol, folder: str) -> dict[str, FileIdentity]:
        """The files directly in ``folder`` by name: their sizes and ids."""
        try:
            return {f.name: f for f in await downloader.list_folder(folder)}
        except Exception as e:
            logger.debug("[Renamer] No file sizes for %s: %s", folder, e)
            return {}

    async def _notify_holds(self, planned: PlanResult) -> None:
        if not planned.holds:
            return
        from module.conf import settings
        from module.services.version_swap import notify_version_hold

        for title, detail in planned.holds:
            await notify_version_hold(settings, title, detail)

    async def _rename_torrent_files(
        self,
        torrent_info: TorrentInfo,
        db_torrent: Torrent,
        bangumi: Bangumi,
        downloader: PathDownloaderProtocol,
        all_torrent_info: list,
        media_files: list[str],
        subtitle_files: list[str],
        *,
        retry_subtitles: bool,
        holds_name: bool = False,
    ) -> tuple[bool, int, Optional[str], Optional[RenameError]]:
        """Rename one torrent's media files, then its subtitles.

        Returns ``(success, file_count, conflict_target, error)``; ``error``
        says why an unsuccessful rename failed. A subtitle that fails to
        rename makes it ``SUBTITLE`` even when the media renamed: the torrent
        is then renamed again on the next run.
        ``retry_subtitles`` renames subtitles even when the media rename failed.
        ``holds_name``: its episode slot made this release the one under the
        official name, so another torrent listing that name is the release it
        replaced, not a conflict.
        """
        success = False
        file_count = 0
        error: Optional[RenameError] = None
        if len(media_files) == 1:
            success, file_count, conflict_target, error = await self._rename_single_file(
                torrent_info,
                media_files[0],
                db_torrent.name,
                bangumi,
                downloader,
                [] if holds_name else all_torrent_info,
            )
        elif len(media_files) > 1:
            success, file_count, conflict_target, error = await self._rename_collection(
                torrent_info,
                media_files,
                bangumi,
                downloader,
            )
        else:
            logger.warning(
                f"[Renamer] Torrent {db_torrent.id} has no media files"
            )
            conflict_target = None
            error = RenameError.NO_MEDIA
        if conflict_target is not None:
            return success, file_count, conflict_target, None

        if subtitle_files and (success or retry_subtitles or not media_files):
            subtitle_outcome, subtitle_conflict = await self._rename_subtitles(
                torrent_info,
                subtitle_files,
                bangumi,
                downloader,
            )
            if subtitle_conflict is not None:
                return success, file_count, subtitle_conflict, None
            if subtitle_outcome == RenameOutcome.ERROR:
                return False, file_count, None, RenameError.SUBTITLE
        return success, file_count, None, error

    async def _rename_single_file(
        self,
        torrent_info: TorrentInfo,
        media_path: str,
        source_torrent_name: str,
        bangumi: Bangumi,
        downloader: PathDownloaderProtocol,
        all_torrent_info: list,
    ) -> tuple[bool, int, Optional[str], Optional[RenameError]]:
        """Returns (success, file_count, conflict_target, error).

        conflict_target is a non-None target path string when a rename was
        skipped due to a collision (spec §10.3); error says why a rename
        failed otherwise.
        """
        _season = bangumi.season
        _title = bangumi.title
        ep = self._parse_episode(torrent_info, media_path, source_torrent_name, bangumi)
        if ep is None:
            return False, 0, None, RenameError.UNPARSED

        new_path = self.generate_rename_path(
            ep, _title, self.rename_method
        )
        logger.info(
            f"[Renamer] Rename check: '{media_path}' -> '{new_path}' "
            f"(parsed season={ep.season}, target season={_season})"
        )

        if media_path == new_path:
            logger.debug("[Renamer] Skipped (same path): %s", media_path)
            return True, 1, None, None

        if self._target_exists_with_different_hash(
            all_torrent_info, torrent_info.hash, new_path,
        ):
            logger.warning(
                f"[Renamer] Conflict: '{new_path}' already exists for a "
                f"different torrent — skipping (spec §10.3)"
            )
            return False, 0, new_path, None

        outcome = await downloader.torrents_rename_file(
            torrent_info, media_path, new_path
        )
        if outcome == RenameOutcome.OK:
            return True, 1, None, None
        if outcome == RenameOutcome.CONFLICT:
            logger.warning(
                "[Renamer] Downloader-reported name conflict for '%s' -> '%s'",
                media_path,
                new_path,
            )
            return False, 0, new_path, None
        logger.warning(f"[Renamer] rename_torrent_file failed: {media_path}")
        return False, 0, None, RenameError.DOWNLOADER

    def _parse_episode(
        self,
        torrent_info: TorrentInfo,
        media_path: str,
        source_torrent_name: Optional[str],
        bangumi: Bangumi,
    ) -> Optional[EpisodeFile]:
        ep = read_episode(
            media_path,
            (torrent_info.name, source_torrent_name),
            bangumi.season,
            bangumi.offset or 0,
            parse=self.parser.torrent_parser,
        )
        if ep is None:
            logger.warning(
                f"[Renamer] Failed to parse: torrent_name={torrent_info.name}, "
                f"media_path={media_path}"
            )
        return ep

    @staticmethod
    def effective_root(bangumi: Bangumi) -> Optional[str]:
        """Return path_override when set, else the linked series root_path."""
        if bangumi.path_override:
            return bangumi.path_override
        if bangumi.series is not None:
            return bangumi.series.root_path
        return None

    @staticmethod
    def full_save_path(bangumi: Bangumi) -> Optional[str]:
        """Return the full per-season save path.

        Uses path_override directly when set; otherwise appends
        ``Season {season}`` to the series root_path.
        """
        return bangumi.save_path

    _apply_offset = staticmethod(apply_offset)

    @staticmethod
    def _target_exists_with_different_hash(
        all_torrent_info: list,
        torrent_hash: str,
        target_path: str,
    ) -> bool:
        """Check the cached torrents_info for a hash≠ entry that already
        owns target_path. The caller is responsible for passing the same
        list it used in Phase 1, so the probe doesn't hit the downloader
        again per file."""
        for info in all_torrent_info:
            if info.hash and info.hash.lower() == torrent_hash.lower():
                continue
            for f in getattr(info, "files", []) or []:
                if getattr(f, "name", None) == target_path:
                    return True
        return False

    async def _rename_collection(
        self,
        torrent_info: TorrentInfo,
        media_files: list[str],
        bangumi: Bangumi,
        downloader: PathDownloaderProtocol,
    ) -> tuple[bool, int, Optional[str], Optional[RenameError]]:
        """Returns ``(success, file_count, conflict_target, error)``.

        A file that already carries its official name counts as renamed, so
        a collection renamed again after a retrigger is done, not failed.

        For multi-file torrents we still report the *first* file that
        encounters a name conflict. Other files in the same torrent that
        happened to rename successfully before the conflict have already
        been renamed at the downloader — that's acceptable because every
        file inside one torrent is independently scrapable; the user will
        see both renamed entries and one stuck-on-conflict entry.
        """
        _season = bangumi.season
        _title = bangumi.title
        _offset = bangumi.offset or 0
        rename_plan: list[tuple[str, str]] = []
        already_named = 0
        unparsed = 0
        for media_path in media_files:
            if not self._is_media_file(media_path):
                continue

            ep = self.parser.torrent_parser(
                torrent_path=media_path,
                season=_season,
            )
            if not ep:
                logger.warning(f"[Renamer] Failed to parse: {media_path}")
                unparsed += 1
                continue

            ep = self._apply_offset(ep, _offset)
            if ep is None:
                continue

            new_path = self.generate_rename_path(ep, _title, self.rename_method)
            if media_path == new_path:
                already_named += 1
                continue

            rename_plan.append((media_path, new_path))

        targets: dict[str, list[int]] = {}
        for index, (_, target_path) in enumerate(rename_plan):
            targets.setdefault(target_path, []).append(index)

        for target_path, indexes in targets.items():
            if len(indexes) < 2:
                continue

            disambiguated: list[tuple[int, str]] = []
            for index in indexes:
                media_path, _ = rename_plan[index]
                edition_label = self._source_edition_label(media_path)
                if edition_label is None:
                    logger.warning(
                        "[Renamer] Collection target '%s' is ambiguous and '%s' "
                        "has no distinct source label",
                        target_path,
                        media_path,
                    )
                    return False, 0, target_path, None

                torrent_ep = self.parser.torrent_parser(
                    torrent_name=torrent_info.name,
                    torrent_path=media_path,
                    season=_season,
                )
                if not torrent_ep:
                    return False, 0, target_path, None
                torrent_ep = self._apply_offset(torrent_ep, _offset)
                if torrent_ep is None:
                    return False, 0, target_path, None
                episode_target = self.generate_rename_path(
                    torrent_ep, _title, self.rename_method
                )
                stem, suffix = posixpath.splitext(episode_target)
                disambiguated.append(
                    (index, f"{stem} - {edition_label}{suffix}")
                )

            distinct_targets = {target for _, target in disambiguated}
            if len(distinct_targets) != len(disambiguated):
                logger.warning(
                    "[Renamer] Collection target '%s' has duplicate source labels",
                    target_path,
                )
                return False, 0, target_path, None
            for index, disambiguated_target in disambiguated:
                media_path, _ = rename_plan[index]
                rename_plan[index] = (media_path, disambiguated_target)

        final_targets = [target for _, target in rename_plan]
        if len(set(final_targets)) != len(final_targets):
            conflict_target = next(
                target
                for target in final_targets
                if final_targets.count(target) > 1
            )
            return False, 0, conflict_target, None

        renamed_count = 0
        for media_path, new_path in rename_plan:
            outcome = await downloader.torrents_rename_file(
                torrent_info, media_path, new_path
            )
            if outcome == RenameOutcome.OK:
                renamed_count += 1
            elif outcome == RenameOutcome.CONFLICT:
                logger.warning(
                    "[Renamer] Collection rename conflict on '%s' (target '%s') — "
                    "marking torrent for user resolution",
                    media_path,
                    new_path,
                )
                return False, 0, new_path, None
            else:
                logger.warning(f"[Renamer] {media_path} rename failed")
                return False, 0, None, RenameError.DOWNLOADER

        named = renamed_count + already_named
        if named > 0:
            return True, named, None, None
        return False, 0, None, RenameError.UNPARSED if unparsed else RenameError.NO_MEDIA

    @staticmethod
    def _source_edition_label(media_path: str) -> str | None:
        """Return a source-provided terminal ``【edition】`` label.

        This is only consulted after normal collection naming has produced a
        collision, so ordinary torrents retain their existing filenames.
        """
        stem, _ = posixpath.splitext(posixpath.basename(media_path))
        match = re.search(r"【([^【】]+)】$", stem)
        if not match:
            return None
        label = sanitize_path_component(match.group(1))
        return None if label == "_" else label

    async def _rename_subtitles(
        self,
        torrent_info: TorrentInfo,
        subtitle_files: list[str],
        bangumi: Bangumi,
        downloader: PathDownloaderProtocol,
    ) -> tuple[RenameOutcome, Optional[str]]:
        _season = bangumi.season
        _title = bangumi.title
        _offset = bangumi.offset or 0
        subtitle_method = "subtitle_" + self.rename_method
        overall = RenameOutcome.OK
        for subtitle_path in subtitle_files:
            sub = self.parser.torrent_parser(
                torrent_path=subtitle_path,
                season=_season,
                file_type="subtitle",
            )
            if not sub:
                logger.warning(f"[Renamer] Failed to parse subtitle: {subtitle_path}")
                overall = RenameOutcome.ERROR
                continue

            sub = self._apply_offset(sub, _offset)
            if sub is None:
                overall = RenameOutcome.ERROR
                continue

            new_path = self.generate_rename_path(sub, _title, subtitle_method)
            if subtitle_path == new_path:
                continue

            outcome = await downloader.torrents_rename_file(
                torrent_info, subtitle_path, new_path
            )
            if outcome == RenameOutcome.CONFLICT:
                logger.warning(
                    "[Renamer] Subtitle rename conflict for %s -> %s",
                    subtitle_path,
                    new_path,
                )
                return RenameOutcome.CONFLICT, new_path
            if outcome != RenameOutcome.OK:
                logger.warning(
                    "[Renamer] Subtitle rename %s for %s",
                    outcome.value,
                    subtitle_path,
                )
                overall = RenameOutcome.ERROR
        return overall, None

    def _classify_files(
        self, files: list[Any]
    ) -> tuple[list[str], list[str]]:
        media_files = []
        subtitle_files = []
        for f in files:
            file_name = f.name
            if self._is_media_file(file_name):
                media_files.append(file_name)
            elif self._is_subtitle_file(file_name):
                subtitle_files.append(file_name)
        return media_files, subtitle_files

    @staticmethod
    def _is_media_file(path: str) -> bool:
        return path.lower().endswith(MEDIA_EXTENSIONS)

    @staticmethod
    def _is_subtitle_file(path: str) -> bool:
        return path.lower().endswith(SUBTITLE_EXTENSIONS)
