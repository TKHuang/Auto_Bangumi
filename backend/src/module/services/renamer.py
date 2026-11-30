"""Renamer service for automatic file renaming and organization."""

from __future__ import annotations

import logging
import posixpath
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.episode_versions import EpisodeKey, VersionPolicy, episode_slot_key
from module.domain.models.bangumi import Bangumi
from module.domain.models.torrent import RenameStatus, Torrent
from module.domain.parser.title_parser import TitleParser
from module.domain.value_objects import (
    MEDIA_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    EpisodeFile,
    SubtitleFile,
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
    from module.services.downloader.interface import DownloaderProtocol

logger = logging.getLogger(__name__)


def _with_size(facts, size: int):
    from dataclasses import replace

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

    @staticmethod
    def generate_rename_path(
        file_info: EpisodeFile | SubtitleFile,
        bangumi_name: str,
        method: str,
    ) -> str:
        is_subtitle = isinstance(file_info, SubtitleFile)
        bangumi_name = bangumi_name.strip()
        parsed_title = (file_info.title or "").strip()

        def safe_name(name: str) -> str:
            return sanitize_path_component(name)

        if file_info.is_movie or file_info.episode is None:
            if method == "none" or method == "subtitle_none":
                return file_info.media_path
            elif method == "pn" or method == "subtitle_pn":
                base_name = safe_name(parsed_title)
                if is_subtitle:
                    return f"{base_name}.{file_info.language}{file_info.suffix}"
                return f"{base_name}{file_info.suffix}"
            elif method == "advance" or method == "subtitle_advance":
                base_name = safe_name(bangumi_name)
                if is_subtitle:
                    return f"{base_name}.{file_info.language}{file_info.suffix}"
                return f"{base_name}{file_info.suffix}"
            elif method == "normal" or method == "subtitle_normal":
                logger.warning("[Renamer] Normal rename method is deprecated.")
                return file_info.media_path
            else:
                logger.error(f"[Renamer] Unknown rename method: {method}")
                return file_info.media_path

        season = f"0{file_info.season}" if file_info.season < 10 else file_info.season
        ep_value = file_info.episode
        if ep_value == int(ep_value):
            ep_value = int(ep_value)
        episode = f"0{ep_value}" if ep_value < 10 else ep_value

        if file_info.episode_type is not None:
            ep_type = file_info.episode_type.value
            if method == "none" or method == "subtitle_none":
                return file_info.media_path
            elif method == "pn" or method == "subtitle_pn":
                base_name = safe_name(f"{parsed_title} {ep_type} {episode}")
                if is_subtitle:
                    return f"{base_name}.{file_info.language}{file_info.suffix}"
                return f"{base_name}{file_info.suffix}"
            elif method == "advance" or method == "subtitle_advance":
                base_name = safe_name(f"{bangumi_name} {ep_type} {episode}")
                if is_subtitle:
                    return f"{base_name}.{file_info.language}{file_info.suffix}"
                return f"{base_name}{file_info.suffix}"
            elif method == "normal" or method == "subtitle_normal":
                logger.warning("[Renamer] Normal rename method is deprecated.")
                return file_info.media_path
            else:
                logger.error(f"[Renamer] Unknown rename method: {method}")
                return file_info.media_path

        if method == "none" or method == "subtitle_none":
            return file_info.media_path
        elif method == "pn" or method == "subtitle_pn":
            base_name = safe_name(f"{parsed_title} S{season}E{episode}")
            if is_subtitle:
                return f"{base_name}.{file_info.language}{file_info.suffix}"
            return f"{base_name}{file_info.suffix}"
        elif method == "advance" or method == "subtitle_advance":
            base_name = safe_name(f"{bangumi_name} S{season}E{episode}")
            if is_subtitle:
                return f"{base_name}.{file_info.language}{file_info.suffix}"
            return f"{base_name}{file_info.suffix}"
        elif method == "normal" or method == "subtitle_normal":
            logger.warning("[Renamer] Normal rename method is deprecated.")
            return file_info.media_path
        else:
            logger.error(f"[Renamer] Unknown rename method: {method}")
            return file_info.media_path

    async def rename_all(
        self, downloader: DownloaderProtocol
    ) -> list[dict[str, Any]]:
        """Rename every unrenamed torrent: READ them and their bangumi, then
        ``_rename``."""
        logger.debug("[Renamer] Start rename_all process.")

        unrenamed_torrents = await self.torrent_repo.get_unrenamed()
        if not unrenamed_torrents:
            logger.debug("[Renamer] No unrenamed torrents found.")
            return []

        all_torrent_info = await downloader.torrents_info(
            TorrentRepository.tracked(unrenamed_torrents), status_filter="completed"
        )

        bangumi_cache: dict[int, Bangumi] = {}
        for db_torrent in unrenamed_torrents:
            if db_torrent.bangumi_id and db_torrent.bangumi_id not in bangumi_cache:
                bangumi = await self.bangumi_repo.get_by_id(db_torrent.bangumi_id)
                if bangumi:
                    bangumi_cache[db_torrent.bangumi_id] = bangumi

        renamed_results = await self._rename(
            downloader,
            unrenamed_torrents,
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
        downloader: DownloaderProtocol,
        bangumi_id: int,
        retrigger: bool = False,
    ) -> list[dict[str, Any]]:
        """Rename one bangumi's torrents: READ them (``retrigger`` first
        clears their rename status), move them to the bangumi's current
        season folder and commit where they went, then ``_rename``. No
        write is pending while the downloader answers."""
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
        downloader: DownloaderProtocol,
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

        work: list[tuple[TorrentInfo, Torrent, Bangumi, list[str], list[str]]] = []
        for torrent_info in torrents_to_rename:
            db_torrent = next(
                (t for t in db_torrents if t.hash and t.hash.lower() == torrent_info.hash.lower()),
                None,
            )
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
        named: list[VersionPlan] = []
        unmanaged: list[tuple[VersionPlan, str]] = []
        planner = SlotPlanner(self.session, self.policy)

        for torrent_info, db_torrent, bangumi, media_files, subtitle_files in work:
            plan = planned.plans.get(db_torrent.id)
            if plan is not None:
                if plan.kind is PlanKind.HOLD:
                    rename_conflicts.append((db_torrent.id, plan.official_path))
                    continue
                if plan.kind is PlanKind.STANDBY:
                    continue
                if plan.kind is PlanKind.SWAP:
                    if not await self._drive_swap(downloader, plan, planner):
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
                holds_name=plan is not None and plan.kind in (PlanKind.ACTIVE, PlanKind.SWAP),
            )
            if outcome is None:
                continue
            success, file_count, conflict_target = outcome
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
                logger.warning(
                    f"[Renamer] Failed to rename torrent {db_torrent.id}"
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
            renamed_results.append(
                {"torrent_id": torrent_id, "file_count": file_count}
            )

        for torrent_id, target in rename_conflicts:
            db_torrent = torrents_by_id.get(torrent_id)
            if db_torrent:
                db_torrent.rename_status = RenameStatus.CONFLICT
                db_torrent.rename_conflict_target = target
            renamed_results.append(
                {"torrent_id": torrent_id, "file_count": 0, "conflict": target}
            )

        if rename_successes or rename_conflicts or named or unmanaged:
            await self.session.commit()

        await self._notify_holds(planned)
        return renamed_results

    async def _plan_versions(
        self,
        downloader: DownloaderProtocol,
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
                db_torrent.name or torrent_info.name,
                media_path,
                db_torrent.mikan_subgroup_id,
                db_torrent.created_at,
                None,
            )
            if facts is None:
                continue
            official_path = self.generate_rename_path(ep, bangumi.title, self.rename_method)
            key = EpisodeKey(
                bangumi.series_id,
                bangumi.season,
                episode_slot_key(ep.episode, ep.episode_type, ep.is_movie),
            )
            candidates.append((
                Candidate(db_torrent.id, key, official_path, facts, bangumi.title),
                torrent_info.save_path,
            ))
        if not candidates:
            return PlanResult()

        listings: dict[str, dict[str, int]] = {}
        for folder in {folder for _, folder in candidates}:
            listings[folder] = await self._sizes_in(downloader, folder)
        await self.session.commit()
        active_sizes: dict[EpisodeKey, int] = {}
        sized: list[Candidate] = []
        for candidate, folder in candidates:
            sizes = listings.get(folder, {})
            media = next(m for t, d, _, m, _ in work if d.id == candidate.torrent_id)[0]
            if sizes.get(media):
                candidate = Candidate(
                    candidate.torrent_id, candidate.key, candidate.official_path,
                    _with_size(candidate.facts, sizes[media]), candidate.title,
                )
            for name, size in sizes.items():
                if posixpath.splitext(name)[0] == candidate.official_stem and self._is_media_file(name):
                    active_sizes[candidate.key] = size
            sized.append(candidate)
        return await SlotPlanner(self.session, self.policy).plan(sized, active_sizes)

    @staticmethod
    async def _sizes_in(downloader: DownloaderProtocol, folder: str) -> dict[str, int]:
        try:
            files = await downloader.list_folder(folder)
            return {f.name: f.size for f in files if isinstance(f, FileIdentity) and f.size}
        except Exception as e:
            logger.debug(f"[Renamer] No file sizes for {folder}: {e}")
            return {}

    async def _drive_swap(
        self, downloader: DownloaderProtocol, plan: VersionPlan, planner: SlotPlanner
    ) -> bool:
        """Run the swap a plan started; True once its release is active."""
        from module.services.version_swap import VersionSwapService

        await VersionSwapService(self.session, downloader, self.policy).drive(plan.swap_id)
        return await planner.is_active(plan)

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
        downloader: DownloaderProtocol,
        all_torrent_info: list,
        media_files: list[str],
        subtitle_files: list[str],
        *,
        retry_subtitles: bool,
        holds_name: bool = False,
    ) -> Optional[tuple[bool, int, Optional[str]]]:
        """Rename one torrent's media files, then its subtitles.

        Returns ``(success, file_count, conflict_target)``, or ``None`` when a
        subtitle rename errors: the torrent is then left for the next run.
        ``retry_subtitles`` renames subtitles even when the media rename failed.
        ``holds_name``: its episode slot made this release the one under the
        official name, so another torrent listing that name is the release it
        replaced, not a conflict.
        """
        success = False
        file_count = 0
        if len(media_files) == 1:
            success, file_count, conflict_target = await self._rename_single_file(
                torrent_info,
                media_files[0],
                db_torrent.name,
                bangumi,
                downloader,
                [] if holds_name else all_torrent_info,
            )
        elif len(media_files) > 1:
            success, file_count, conflict_target = await self._rename_collection(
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
        if conflict_target is not None:
            return success, file_count, conflict_target

        if subtitle_files and (success or retry_subtitles or not media_files):
            subtitle_outcome, subtitle_conflict = await self._rename_subtitles(
                torrent_info,
                subtitle_files,
                bangumi,
                downloader,
            )
            if subtitle_conflict is not None:
                return success, file_count, subtitle_conflict
            if subtitle_outcome == RenameOutcome.ERROR:
                return None
        return success, file_count, None

    async def _rename_single_file(
        self,
        torrent_info: TorrentInfo,
        media_path: str,
        source_torrent_name: str,
        bangumi: Bangumi,
        downloader: DownloaderProtocol,
        all_torrent_info: list,
    ) -> tuple[bool, int, Optional[str]]:
        """Returns (success, file_count, conflict_target).

        conflict_target is a non-None target path string when a rename was
        skipped due to a collision (spec §10.3).
        """
        _season = bangumi.season
        _title = bangumi.title
        ep = self._parse_episode(torrent_info, media_path, source_torrent_name, bangumi)
        if ep is None:
            return False, 0, None

        new_path = self.generate_rename_path(
            ep, _title, self.rename_method
        )
        logger.info(
            f"[Renamer] Rename check: '{media_path}' -> '{new_path}' "
            f"(parsed season={ep.season}, target season={_season})"
        )

        if media_path == new_path:
            logger.debug(f"[Renamer] Skipped (same path): {media_path}")
            return True, 1, None

        if self._target_exists_with_different_hash(
            all_torrent_info, torrent_info.hash, new_path,
        ):
            logger.warning(
                f"[Renamer] Conflict: '{new_path}' already exists for a "
                f"different torrent — skipping (spec §10.3)"
            )
            return False, 0, new_path

        outcome = await downloader.torrents_rename_file(
            torrent_info, media_path, new_path
        )
        if outcome == RenameOutcome.OK:
            return True, 1, None
        if outcome == RenameOutcome.CONFLICT:
            logger.warning(
                "[Renamer] Downloader-reported name conflict for '%s' -> '%s'",
                media_path,
                new_path,
            )
            return False, 0, new_path
        logger.warning(f"[Renamer] rename_torrent_file failed: {media_path}")
        return False, 0, None

    def _parse_episode(
        self,
        torrent_info: TorrentInfo,
        media_path: str,
        source_torrent_name: Optional[str],
        bangumi: Bangumi,
    ) -> Optional[EpisodeFile]:
        """The episode a single media file is renamed as, offset applied."""
        ep = self.parser.torrent_parser(
            torrent_name=torrent_info.name,
            torrent_path=media_path,
            season=bangumi.season,
        )
        if ep and not ep.is_movie and ep.episode is None and source_torrent_name:
            fallback_ep = self.parser.torrent_parser(
                torrent_name=source_torrent_name,
                torrent_path=media_path,
                season=bangumi.season,
            )
            if fallback_ep and fallback_ep.episode is not None:
                ep = fallback_ep
        if not ep:
            logger.warning(
                f"[Renamer] Failed to parse: torrent_name={torrent_info.name}, "
                f"media_path={media_path}"
            )
            return None
        return self._apply_offset(ep, bangumi.offset or 0)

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

    @staticmethod
    def _apply_offset(
        ep: EpisodeFile | SubtitleFile, offset: int
    ) -> EpisodeFile | SubtitleFile | None:
        """Shift the parsed episode number by ``bangumi.offset``.

        Returns the same instance with episode mutated, or ``None`` when the
        offset would push the episode to a non-positive value (which would
        produce ``SxxE-1`` style filenames that no library scraper handles).

        Movies / specials (``is_movie=True`` or ``episode is None``) are
        passed through untouched because offsets only apply to numbered
        episodes.
        """
        if not offset:
            return ep
        if ep.is_movie or ep.episode is None:
            return ep
        new_ep = ep.episode + offset
        if new_ep <= 0:
            logger.warning(
                "[Renamer] Skipping rename — offset %+d would produce "
                "non-positive episode %s for '%s'",
                offset, new_ep, ep.media_path,
            )
            return None
        ep.episode = new_ep
        return ep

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
        downloader: DownloaderProtocol,
    ) -> tuple[bool, int, Optional[str]]:
        """Returns ``(success, file_count, conflict_target)``.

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
        for media_path in media_files:
            if not self._is_media_file(media_path):
                continue

            ep = self.parser.torrent_parser(
                torrent_path=media_path,
                season=_season,
            )
            if not ep:
                logger.warning(f"[Renamer] Failed to parse: {media_path}")
                continue

            ep = self._apply_offset(ep, _offset)
            if ep is None:
                continue

            new_path = self.generate_rename_path(ep, _title, self.rename_method)
            if media_path == new_path:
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
                    return False, 0, target_path

                torrent_ep = self.parser.torrent_parser(
                    torrent_name=torrent_info.name,
                    torrent_path=media_path,
                    season=_season,
                )
                if not torrent_ep:
                    return False, 0, target_path
                torrent_ep = self._apply_offset(torrent_ep, _offset)
                if torrent_ep is None:
                    return False, 0, target_path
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
                return False, 0, target_path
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
            return False, 0, conflict_target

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
                return False, 0, new_path
            else:
                logger.warning(f"[Renamer] {media_path} rename failed")
                return False, 0, None

        return renamed_count > 0, renamed_count, None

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
        downloader: DownloaderProtocol,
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
