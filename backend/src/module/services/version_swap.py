"""Version swaps: put another release of an episode under its official name.

Download-Before-Delete. A swap walks ``requested -> fetching -> staged ->
old_retired -> placed -> done``; it removes the file in use only in
``staged``, once the release it switches to is a verified file, and only
through the downloader's ``retire_file`` (one file, by id). A failure before
then (dead source, timeout, mismatch, refused removal) only marks the swap
``failed`` and cleans what this swap staged: the file in use stays.

Every step reads what the cloud holds now and does only the difference, so
a step that crashed anywhere is run again from the stored step:

* ``requested``   the release is already in the Season folder -> staged;
                  else a staged task of its hash in ``.ab-staging/<slot>`` is
                  adopted, or a new one is staged -> fetching.
* ``fetching``    the staged task is complete, one file, size > 0, of this
                  slot -> staged; failed / gone / past ``SWAP_FETCH_TIMEOUT``
                  -> failed and its task and file cleaned.
* ``staged``      the id of the file in use is written first, then it is
                  retired by that id; a rerun finds it gone (or finishes the
                  delete on that id) -> old_retired.
* ``old_retired`` the staged file is moved and renamed to the official name;
                  the slot's active member changes in the same commit ->
                  placed. Another file holding the name -> failed
                  (``name_taken``): the only failure after a file was retired.
* ``placed``      the old version's official subtitles are retired, the
                  staging folder is removed when empty -> done.

Each step reads, commits, calls the downloader with no write pending, then
writes its move with ``advance_swap`` (from the step it read) and commits.
The caller holds the rename lock; each step holds the locks of every bangumi
with a member in the slot.
"""

from __future__ import annotations

import logging
import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.bangumi_lock import bangumi_locks
from module.conf import settings
from module.domain.episode_versions import (
    SlotView,
    VersionPolicy,
    desired_member,
    episode_slot_key,
)
from module.domain.models.episode_version import (
    FINISHED_SWAP_STEPS,
    MemberFileState,
    SwapStep,
    SwapTrigger,
)
from module.domain.models.torrent import Torrent
from module.domain.parser.title_parser import TitleParser
from module.domain.value_objects import (
    MEDIA_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    TrackedTorrent,
    folder_contains,
)
from module.repositories.bangumi import BangumiRepository
from module.repositories.episode_version import EpisodeVersionRepository, release_facts
from module.services.downloader.interface import (
    DownloaderUnsupported,
    FileIdentity,
    RenameOutcome,
    RetireOutcome,
    StagingState,
)

if TYPE_CHECKING:
    from module.conf import Config
    from module.conf.models import BangumiManage
    from module.services.downloader.interface import DownloaderProtocol

logger = logging.getLogger(__name__)

SWAP_FETCH_TIMEOUT = timedelta(hours=6)
STAGING_DIR = ".ab-staging"
MAX_STEPS_PER_RUN = 8


class SwapError:
    SOURCE_DEAD = "source_dead"
    TIMEOUT = "timeout"
    VERIFY_MISMATCH = "verify_mismatch"
    RETIRE_REFUSED = "retire_refused"
    NAME_TAKEN = "name_taken"
    DOWNLOADER_ERROR = "downloader_error"
    UNSUPPORTED = "unsupported"


def version_policy(manage: BangumiManage) -> VersionPolicy:
    """The switching rules ``settings.bangumi_manage`` sets."""
    return VersionPolicy(
        auto_upgrade_release=manage.auto_upgrade_release,
        auto_upgrade_silent_repost=manage.auto_upgrade_silent_repost,
        retire_action=manage.replaced_file_action,
    )


def staging_folder(slot_id: int) -> str:
    """``<base>/.ab-staging/<slot_id>``: Jellyfin skips dot folders."""
    return f"{settings.downloader.path.rstrip('/')}/{STAGING_DIR}/{slot_id}"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive(value: Optional[datetime]) -> Optional[datetime]:
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _is_media(name: str) -> bool:
    return name.lower().endswith(MEDIA_EXTENSIONS)


def _is_subtitle(name: str) -> bool:
    return name.lower().endswith(SUBTITLE_EXTENSIONS)


def official_media_files(files: list[FileIdentity], official_name: str) -> list[FileIdentity]:
    """The media files named ``official_name`` plus an extension."""
    return [f for f in files if _is_media(f.name) and posixpath.splitext(f.name)[0] == official_name]


def official_subtitles(files: list[FileIdentity], official_name: str) -> list[FileIdentity]:
    """The subtitles named for ``official_name`` (``<name>.<lang>.ass``)."""
    return [f for f in files if _is_subtitle(f.name) and f.name.startswith(f"{official_name}.")]


def slot_key_of_file(
    name: str, torrent_name: Optional[str], season: int, offset: int
) -> Optional[str]:
    """The slot key a media file names, read as the renamer reads it."""
    episode = TitleParser.torrent_parser(torrent_path=name, season=season)
    if episode and not episode.is_movie and episode.episode is None and torrent_name:
        episode = TitleParser.torrent_parser(torrent_path=name, torrent_name=torrent_name, season=season)
    if not episode:
        return None
    if offset and not episode.is_movie and episode.episode is not None:
        episode.episode = episode.episode + offset
        if episode.episode <= 0:
            return None
    return episode_slot_key(episode.episode, episode.episode_type, episode.is_movie)


@dataclass(frozen=True)
class _Swap:
    """One swap and what its steps need, copied out of the session."""

    swap_id: int
    step: SwapStep
    created_at: datetime
    deadline_at: Optional[datetime]
    staged_path: Optional[str]
    staging_task_id: Optional[str]
    staging_file_id: Optional[str]
    retired_file_id: Optional[str]
    slot_id: int
    episode_key: str
    official_name: str
    active_member_id: Optional[int]
    to_member_id: int
    from_member_id: Optional[int]
    from_hash: Optional[str]
    to_file_state: MemberFileState
    to_hash: str
    to_url: str
    to_name: str
    to_cloud_path: Optional[str]
    season_folder: Optional[str]
    season: int
    offset: int

    @property
    def staging(self) -> str:
        return staging_folder(self.slot_id)

    @property
    def source(self) -> Optional[FileIdentity]:
        if not self.staged_path:
            return None
        folder, name = posixpath.split(self.staged_path)
        return FileIdentity(folder=folder, name=name, file_id=self.staging_file_id)


class VersionSwapService:
    def __init__(
        self,
        session: AsyncSession,
        downloader: DownloaderProtocol,
        policy: VersionPolicy,
        now: Callable[[], datetime] = _utcnow,
    ):
        self.session = session
        self.downloader = downloader
        self.policy = policy
        self.now = now
        self.repo = EpisodeVersionRepository(session)

    # ---- creating swaps ----

    async def reconcile_slots(self) -> list[int]:
        """Start a swap for each slot whose desired member is not active.

        Skips a slot with a swap in flight, and one whose last swap to the
        same member failed or was cancelled: that waits for the user's retry,
        so a dead source is not fetched again every tick. Commits.
        """
        latest = await self.repo.latest_swaps()
        paused = await self.repo.series_with_multi_candidates()
        created: list[int] = []
        for slot, members in await self.repo.all_slots_with_members():
            last = latest.get(slot.id)
            if last is not None and last.step not in FINISHED_SWAP_STEPS:
                continue
            by_id = {member.id: release_facts(member) for member in members}
            view = SlotView(
                slot_id=slot.id,
                active=by_id.get(slot.active_member_id),
                lineage=by_id.get(slot.lineage_member_id),
                pinned_member_id=slot.pinned_member_id,
                swap_in_flight=False,
                auto_paused=slot.series_id in paused,
            )
            desired = desired_member(view, list(by_id.values()), self.policy)
            if desired is None or desired == slot.active_member_id:
                continue
            if (
                last is not None
                and last.to_member_id == desired
                and last.step in (SwapStep.FAILED, SwapStep.CANCELLED)
            ):
                continue
            trigger = (
                SwapTrigger.MANUAL_SWITCH if slot.pinned_member_id is not None else SwapTrigger.AUTO_UPGRADE
            )
            swap = await self.repo.create_swap(
                slot.id, desired, trigger, from_member_id=slot.active_member_id
            )
            if swap is not None:
                await self.session.flush()
                created.append(swap.id)
        await self.session.commit()
        return created

    # ---- running swaps ----

    async def run_pending_swaps(self) -> list[int]:
        """Advance every unfinished swap as far as it goes now, then clean
        what cancelled swaps staged. Returns the swaps that moved."""
        swap_ids = [swap.id for swap in await self.repo.inflight_swaps()]
        await self.session.commit()
        moved: list[int] = []
        for swap_id in swap_ids:
            if await self.drive(swap_id):
                moved.append(swap_id)
        await self._clean_cancelled()
        return moved

    async def drive(self, swap_id: int) -> bool:
        """Advance one swap step by step until it waits or ends."""
        progressed = False
        for _ in range(MAX_STEPS_PER_RUN):
            if not await self.advance_swap_step(swap_id):
                break
            progressed = True
        return progressed

    async def advance_swap_step(self, swap_id: int) -> bool:
        """Run the step the swap is at; True when it moved to another step."""
        swap = await self.repo.get_swap(swap_id, fresh=True)
        if swap is None or swap.step in FINISHED_SWAP_STEPS:
            await self.session.commit()
            return False
        lock_ids = await self.repo.bangumi_ids_of_slot(swap.slot_id)
        await self.session.commit()
        async with bangumi_locks(lock_ids):
            ctx = await self._load(swap_id)
            await self.session.commit()
            if ctx is None:
                return False
            handler = {
                SwapStep.REQUESTED: self._requested,
                SwapStep.FETCHING: self._fetching,
                SwapStep.STAGED: self._staged,
                SwapStep.OLD_RETIRED: self._old_retired,
                SwapStep.PLACED: self._placed,
            }[ctx.step]
            try:
                return await handler(ctx)
            except DownloaderUnsupported as e:
                await self.session.rollback()
                if ctx.step in (SwapStep.REQUESTED, SwapStep.FETCHING, SwapStep.STAGED):
                    return await self._fail(ctx, SwapError.UNSUPPORTED, str(e), clean=False)
                logger.error(f"[VersionSwap] Swap {swap_id} at {ctx.step.value}: {e}")
                return False
            except Exception as e:
                await self.session.rollback()
                logger.warning(f"[VersionSwap] Swap {swap_id} at {ctx.step.value} will retry: {e}")
                return False

    async def _load(self, swap_id: int) -> Optional[_Swap]:
        swap = await self.repo.get_swap(swap_id, fresh=True)
        if swap is None or swap.step in FINISHED_SWAP_STEPS:
            return None
        slot = await self.repo.get_slot(swap.slot_id, fresh=True)
        to_member = await self.repo.get_member(swap.to_member_id, fresh=True)
        if slot is None or to_member is None:
            return None
        to_torrent = await self.session.get(Torrent, to_member.torrent_id, populate_existing=True)
        from_hash = None
        if swap.from_member_id is not None:
            from_member = await self.repo.get_member(swap.from_member_id, fresh=True)
            if from_member is not None:
                from_torrent = await self.session.get(Torrent, from_member.torrent_id)
                from_hash = from_torrent.hash if from_torrent else None
        bangumi = None
        if to_torrent is not None and to_torrent.bangumi_id is not None:
            bangumi = await BangumiRepository(self.session).get_by_id(to_torrent.bangumi_id, fresh=True)
        return _Swap(
            swap_id=swap.id,
            step=SwapStep(swap.step),
            created_at=_naive(swap.created_at),
            deadline_at=_naive(swap.deadline_at),
            staged_path=swap.staged_path,
            staging_task_id=swap.staging_task_id,
            staging_file_id=swap.staging_file_id,
            retired_file_id=swap.retired_file_id,
            slot_id=slot.id,
            episode_key=slot.episode_key,
            official_name=slot.official_name,
            active_member_id=slot.active_member_id,
            to_member_id=to_member.id,
            from_member_id=swap.from_member_id,
            from_hash=from_hash,
            to_file_state=MemberFileState(to_member.file_state),
            to_hash=(to_torrent.hash or "").lower() if to_torrent else "",
            to_url=to_torrent.url if to_torrent else "",
            to_name=to_torrent.name if to_torrent else "",
            to_cloud_path=to_torrent.pikpak_cloud_path if to_torrent else None,
            season_folder=None if bangumi is None or bangumi.path_override else bangumi.save_path,
            season=bangumi.season if bangumi else 1,
            offset=(bangumi.offset or 0) if bangumi else 0,
        )

    async def _advance(self, ctx: _Swap, new_step: SwapStep, **values) -> bool:
        moved = await self.repo.advance_swap(ctx.swap_id, ctx.step, new_step, **values)
        await self.session.commit()
        return moved

    async def _fail(self, ctx: _Swap, code: str, detail: str, clean: bool = True) -> bool:
        """Mark the swap failed. Cleans the staging task and file this swap
        made, never a file in the Season folder."""
        values: dict = {"error_code": code, "error_detail": detail[:500]}
        if clean and (ctx.staging_task_id or self._is_staged_copy(ctx)):
            await self.downloader.cleanup_staging(
                ctx.staging,
                ctx.staging_task_id,
                ctx.staging_file_id if self._is_staged_copy(ctx) else None,
            )
            values.update(staging_task_id=None, staging_file_id=None)
        if code != SwapError.NAME_TAKEN:
            values["retired_file_id"] = None
            values["retired_action"] = None
        logger.warning(f"[VersionSwap] Swap {ctx.swap_id} failed ({code}): {detail}")
        return await self._advance(ctx, SwapStep.FAILED, **values)

    def _is_staged_copy(self, ctx: _Swap) -> bool:
        return bool(ctx.staged_path) and folder_contains(ctx.staging, posixpath.dirname(ctx.staged_path))

    def _expired(self, ctx: _Swap) -> bool:
        deadline = ctx.deadline_at or (ctx.created_at + SWAP_FETCH_TIMEOUT)
        return self.now() > deadline

    def _verify(self, ctx: _Swap, file: FileIdentity) -> Optional[str]:
        """Why ``file`` is not this slot's episode, or None."""
        if not _is_media(file.name):
            return f"{file.name} is not a media file"
        if not file.size or file.size <= 0:
            return f"{file.name} is empty"
        key = slot_key_of_file(file.name, ctx.to_name, ctx.season, ctx.offset)
        if key != ctx.episode_key:
            return f"{file.name} reads as {key}, not {ctx.episode_key}"
        return None

    # ---- steps ----

    async def _requested(self, ctx: _Swap) -> bool:
        if ctx.active_member_id == ctx.to_member_id:
            return await self._advance(ctx, SwapStep.DONE)
        if ctx.season_folder is None:
            return await self._fail(ctx, SwapError.UNSUPPORTED, "rule uses a custom path", clean=False)
        if self._expired(ctx):
            return await self._fail(ctx, SwapError.TIMEOUT, "not started within the time limit")
        source = await self._source_in_season(ctx)
        if source is not None:
            mismatch = self._verify(ctx, source)
            if mismatch:
                return await self._fail(ctx, SwapError.VERIFY_MISMATCH, mismatch, clean=False)
            return await self._stage_done(ctx, source)
        if not ctx.to_url or not ctx.to_hash:
            return await self._fail(ctx, SwapError.SOURCE_DEAD, "the release has no saved URL", clean=False)
        existing = await self.downloader.inspect_staged(ctx.staging, ctx.to_hash)
        if existing.state != StagingState.MISSING and existing.task_id:
            task_id = existing.task_id
        else:
            task_id = (await self.downloader.stage_torrent(ctx.to_url, ctx.staging)).task_id
        return await self._advance(
            ctx,
            SwapStep.FETCHING,
            staging_task_id=task_id,
            deadline_at=self.now() + SWAP_FETCH_TIMEOUT,
        )

    async def _source_in_season(self, ctx: _Swap) -> Optional[FileIdentity]:
        """The release's one media file in the Season folder, if it is there."""
        if ctx.to_file_state in (MemberFileState.TRASHED, MemberFileState.MISSING):
            return None
        tracked = TrackedTorrent(hash=ctx.to_hash, save_path=ctx.to_cloud_path or ctx.season_folder)
        infos = await self.downloader.torrents_info([tracked], status_filter="completed")
        info = next((i for i in infos if i.hash.lower() == ctx.to_hash), None)
        if info is None:
            return None
        media = [f.name for f in info.files if _is_media(f.name) and "/" not in f.name]
        if len(media) != 1:
            return None
        files = [f for f in await self.downloader.list_folder(ctx.season_folder) if f.name == media[0]]
        return files[0] if len(files) == 1 else None

    async def _stage_done(self, ctx: _Swap, file: FileIdentity) -> bool:
        moved = await self.repo.advance_swap(
            ctx.swap_id,
            ctx.step,
            SwapStep.STAGED,
            staged_path=f"{file.folder.rstrip('/')}/{file.name}",
            staging_file_id=file.file_id,
        )
        if moved:
            await self.repo.set_file_state(ctx.to_member_id, MemberFileState.READY, file.size)
        await self.session.commit()
        return moved

    async def _fetching(self, ctx: _Swap) -> bool:
        if self._expired(ctx):
            return await self._fail(ctx, SwapError.TIMEOUT, "the download did not finish in time")
        status = await self.downloader.inspect_staged(ctx.staging, ctx.to_hash, ctx.staging_task_id)
        if status.state == StagingState.DOWNLOADING:
            return False
        if status.state != StagingState.READY or status.file is None:
            return await self._fail(ctx, SwapError.SOURCE_DEAD, status.detail or status.state.value)
        mismatch = self._verify(ctx, status.file)
        if mismatch:
            ctx = _replace_staged(ctx, status.file)
            return await self._fail(ctx, SwapError.VERIFY_MISMATCH, mismatch)
        return await self._stage_done(ctx, status.file)

    async def _staged(self, ctx: _Swap) -> bool:
        source = ctx.source
        if ctx.from_member_id is None or ctx.season_folder is None or source is None:
            return await self._advance(ctx, SwapStep.OLD_RETIRED)
        files = await self.downloader.list_folder(ctx.season_folder)
        holders = [
            f for f in official_media_files(files, ctx.official_name)
            if not (source.file_id and f.file_id == source.file_id)
            and not (f.folder == source.folder and f.name == source.name)
        ]
        if ctx.retired_file_id is None:
            if not holders:
                return await self._advance(ctx, SwapStep.OLD_RETIRED)
            if len(holders) > 1:
                return await self._fail(
                    ctx, SwapError.RETIRE_REFUSED, "several files hold the official name"
                )
            target = holders[0]
            if not target.file_id:
                return await self._fail(ctx, SwapError.RETIRE_REFUSED, "the file in use has no id")
            if not await self._advance(
                ctx, SwapStep.STAGED,
                retired_file_id=target.file_id, retired_action=self.policy.retire_action,
            ):
                return False
        else:
            # A rerun: the recorded file was retired already unless it still
            # holds the name. Another file holding it now took the name after
            # the retire; placing then fails as name_taken, keeping the id.
            target = next(
                (f for f in holders if f.file_id == ctx.retired_file_id),
                FileIdentity(ctx.season_folder, ctx.official_name, ctx.retired_file_id),
            )
        outcome, _ = await self.downloader.retire_file(
            TrackedTorrent(hash=ctx.from_hash or "", save_path=ctx.season_folder),
            target,
            self.policy.retire_action,
        )
        if outcome in (RetireOutcome.RETIRED, RetireOutcome.ALREADY_GONE):
            moved = await self.repo.advance_swap(ctx.swap_id, SwapStep.STAGED, SwapStep.OLD_RETIRED)
            if moved:
                await self.repo.set_file_state(ctx.from_member_id, MemberFileState.TRASHED)
            await self.session.commit()
            return moved
        code = SwapError.UNSUPPORTED if outcome == RetireOutcome.UNSUPPORTED else SwapError.RETIRE_REFUSED
        return await self._fail(ctx, code, f"retire_file answered {outcome.value}")

    async def _old_retired(self, ctx: _Swap) -> bool:
        source = ctx.source
        if source is None or ctx.season_folder is None:
            return await self._fail(ctx, SwapError.DOWNLOADER_ERROR, "no staged file recorded", clean=False)
        extension = posixpath.splitext(source.name)[1]
        outcome = await self.downloader.place_file(
            source, ctx.season_folder, f"{ctx.official_name}{extension}"
        )
        if outcome == RenameOutcome.CONFLICT:
            return await self._fail(
                ctx, SwapError.NAME_TAKEN,
                "another file took the official name after the old one was retired", clean=False,
            )
        if outcome != RenameOutcome.OK:
            logger.warning(f"[VersionSwap] Swap {ctx.swap_id}: placing {source.name} failed, will retry")
            return False
        moved = await self.repo.advance_swap(ctx.swap_id, SwapStep.OLD_RETIRED, SwapStep.PLACED)
        if moved:
            await self.repo.set_active(ctx.slot_id, ctx.to_member_id)
            await self.repo.set_file_state(ctx.to_member_id, MemberFileState.READY)
        await self.session.commit()
        return moved

    async def _placed(self, ctx: _Swap) -> bool:
        if ctx.from_member_id is not None and ctx.season_folder is not None:
            files = await self.downloader.list_folder(ctx.season_folder)
            for subtitle in official_subtitles(files, ctx.official_name):
                outcome, _ = await self.downloader.retire_file(
                    TrackedTorrent(hash=ctx.from_hash or "", save_path=ctx.season_folder),
                    subtitle,
                    self.policy.retire_action,
                )
                if outcome not in (RetireOutcome.RETIRED, RetireOutcome.ALREADY_GONE):
                    logger.warning(f"[VersionSwap] Keeping subtitle {subtitle.name}: {outcome.value}")
        if ctx.staging_task_id or self._is_staged_copy(ctx):
            await self.downloader.cleanup_staging(ctx.staging)
        return await self._advance(ctx, SwapStep.DONE)

    async def _clean_cancelled(self) -> None:
        """Clean what a swap cancelled while fetching had staged, once."""
        for swap in await self.repo.cancelled_with_staging():
            swap_id, slot_id, task_id = swap.id, swap.slot_id, swap.staging_task_id
            await self.session.commit()
            try:
                await self.downloader.cleanup_staging(staging_folder(slot_id), task_id)
            except DownloaderUnsupported:
                pass
            await self.repo.advance_swap(
                swap_id, SwapStep.CANCELLED, SwapStep.CANCELLED,
                staging_task_id=None, staging_file_id=None,
            )
            await self.session.commit()

    # ---- legacy names ----

    async def converge_legacy_names(self) -> list[str]:
        """Rename a lone ``<official>v2.mp4`` (named before official names
        dropped vN) to ``<official>.mp4``, its subtitles with it.

        Only where no file holds the official name and exactly one ``vN``
        file does; it renames, never removes. Two names side by side are a
        ``pre_existing`` swap for the owner to approve. Returns the new names.
        """
        rows = await self.repo.active_marked_slots()
        await self.session.commit()
        renamed: list[str] = []
        by_folder: dict[str, list] = {}
        for slot_id, official_name, folder, bangumi_ids in rows:
            by_folder.setdefault(folder, []).append((slot_id, official_name, bangumi_ids))
        for folder, slots in by_folder.items():
            try:
                files = await self.downloader.list_folder(folder)
            except Exception as e:
                logger.warning(f"[VersionSwap] Cannot list {folder} for legacy names: {e}")
                continue
            for slot_id, official_name, bangumi_ids in slots:
                async with bangumi_locks(bangumi_ids):
                    renamed += await self._converge_one(folder, official_name, files)
        return renamed

    async def _converge_one(
        self, folder: str, official_name: str, files: list[FileIdentity]
    ) -> list[str]:
        if official_media_files(files, official_name):
            return []
        pattern = re.compile(re.escape(official_name) + r"v\d+")
        legacy = [
            f for f in files
            if _is_media(f.name) and pattern.fullmatch(posixpath.splitext(f.name)[0])
        ]
        if len(legacy) != 1:
            return []
        source = legacy[0]
        version = posixpath.splitext(source.name)[0][len(official_name):]
        moves = [(source, f"{official_name}{posixpath.splitext(source.name)[1]}")]
        prefix = f"{official_name}{version}."
        moves += [
            (f, f"{official_name}.{f.name[len(prefix):]}")
            for f in files
            if _is_subtitle(f.name) and f.name.startswith(prefix)
        ]
        done: list[str] = []
        for file, new_name in moves:
            if await self.downloader.place_file(file, folder, new_name) == RenameOutcome.OK:
                logger.info(f"[VersionSwap] Legacy name {file.name} -> {new_name}")
                done.append(new_name)
        return done


def _replace_staged(ctx: _Swap, file: FileIdentity) -> _Swap:
    return replace(ctx, staged_path=f"{file.folder.rstrip('/')}/{file.name}", staging_file_id=file.file_id)


async def retire_member_file(
    session: AsyncSession, downloader: DownloaderProtocol, policy: VersionPolicy, member_id: int
) -> str:
    """Retire the one file of a held member (the version center's
    ``keep_current``), through ``retire_file`` by its id. Never the file
    under its slot's official name. Returns the ``RetireOutcome`` value.
    The caller holds the slot's bangumi locks; no write is pending here."""
    repo = EpisodeVersionRepository(session)
    member = await repo.get_member(member_id, fresh=True)
    if member is None:
        return RetireOutcome.ALREADY_GONE.value
    slot = await repo.get_slot(member.slot_id, fresh=True)
    torrent = await session.get(Torrent, member.torrent_id, populate_existing=True)
    bangumi = None
    if torrent is not None and torrent.bangumi_id is not None:
        bangumi = await BangumiRepository(session).get_by_id(torrent.bangumi_id, fresh=True)
    await session.commit()
    if bangumi is None or bangumi.path_override or not torrent.hash:
        return RetireOutcome.UNSUPPORTED.value
    season = bangumi.save_path
    tracked = TrackedTorrent(hash=torrent.hash.lower(), save_path=torrent.pikpak_cloud_path or season)
    infos = await downloader.torrents_info([tracked], status_filter="completed")
    info = next((i for i in infos if i.hash.lower() == tracked.hash), None)
    media = [f.name for f in info.files if _is_media(f.name) and "/" not in f.name] if info else []
    if len(media) != 1:
        return RetireOutcome.ALREADY_GONE.value if not media else RetireOutcome.REFUSED.value
    files = [f for f in await downloader.list_folder(season) if f.name == media[0]]
    if len(files) != 1:
        return RetireOutcome.ALREADY_GONE.value if not files else RetireOutcome.REFUSED.value
    if slot is not None and posixpath.splitext(files[0].name)[0] == slot.official_name:
        return RetireOutcome.REFUSED.value
    outcome, _ = await downloader.retire_file(tracked, files[0], policy.retire_action)
    return outcome.value


async def notify_version_hold(config: Config, title: str, detail: str) -> None:
    """Tell the owner a release was held, when they asked for it and a
    notification channel is set; never fails the caller."""
    if not config.bangumi_manage.notify_version_conflict or not config.notification.enable:
        return
    from module.services.notification import send_notification

    try:
        await send_notification(f"[AutoBangumi] 版本需要確認：{title}", detail, config)
    except Exception as e:
        logger.warning(f"[VersionSwap] Could not send the hold notification: {e}")
