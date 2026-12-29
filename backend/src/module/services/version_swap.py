"""Version swaps: put another release of an episode under its official name.

Download-Before-Delete. A swap walks ``requested -> fetching -> staged ->
old_retired -> placed -> done``; it removes the file in use only in
``staged``, once the release it switches to is a verified file, and only
through the downloader's ``retire_file`` (one file, by id). A failure before
then (dead source, timeout, mismatch, refused removal) only marks the swap
``failed`` and cleans what this swap staged: the file in use stays.

Every step reads what the cloud holds now and does only the difference, so
a step that crashed anywhere is run again from the stored step:

* ``requested``   the release is already in the Season folder -> staged (it
                  waits while that file is still downloading); else a staged
                  task of its hash in ``.ab-staging/<slot>`` is adopted, or a
                  new one is staged -> fetching (``unsupported`` when the
                  downloader cannot stage).
* ``fetching``    the staged task is complete, one file, size > 0, of this
                  slot -> staged; failed / gone / past ``SWAP_FETCH_TIMEOUT``
                  -> failed and its task and file cleaned.
* ``staged``      the release switched to must still be there (else failed
                  ``source_dead``) and complete on disk (else it waits: a
                  qBittorrent recheck downloads it again); the file under the
                  official name, with any extension, must be the replaced
                  release's file, by the id recorded when it was placed or
                  as its download (else failed ``retire_refused``); with no
                  release replaced, any such file fails ``name_taken``. Its
                  id and the retire action are written first, then it is
                  retired by that id with that action; a rerun finds it gone
                  (or finishes the delete on that id) -> old_retired.
* ``old_retired`` the staged file is moved and renamed to the official name;
                  the slot's active member changes, records the placed file's
                  id and its torrent is marked renamed in the same commit ->
                  placed. Another file holding the name -> failed
                  (``name_taken``). A name held only by the retired file's
                  own id is the listing catching up (PikPak still lists a
                  file for a moment after it moved it to the recycle bin):
                  the step lists again after ``RETIRED_SETTLE_DELAYS``, then
                  waits for the next run, and fails ``name_taken`` only past
                  ``RETIRED_SETTLE_TIMEOUT`` after the retire. ``place_file``
                  answering CONFLICT waits only when the folder, listed
                  again, shows the retired file and nothing else under the
                  name; a name taken by anything the listing leaves out (a
                  folder, an entry with no id) fails at once.
* ``placed``      the old version's official subtitles are retired and that
                  is committed (``old_subtitles_retired``); then the new
                  release's subtitles take the official name and the staging
                  task and folder are removed -> done.

Two failures can come after the old file was retired, and both keep its id
(``retired_file_id``) so the owner can restore it: ``name_taken``, and
``source_dead`` when the release switched to vanished after the retire.
``source_dead`` keeps any id ``staged`` recorded: a listing cannot tell the
file still in place from the retired one PikPak still lists.

A swap fails ``rule_disabled`` before it removes anything when the rule of
the release switched to, or of the release it replaces, is disabled. It is
cancelled before it removes anything when the slot is pinned to
another release (the user chose it after the swap was requested): checked
when the step starts and again in the write that records the file to retire.
Only a release the user assigned to an episode (``manual_assign``) is not read again
for its episode: the parser misread it, which is why the user chose. "Use
this one" (``conflict_resolve``) is checked like any other swap.

This is qBittorrent's executor only. With PikPak the file ledger owns every
file (``ledger_runtime.ledger_enabled``): this service never runs, so no
swap row of before the ledger, a failed one holding ``retired_file_id``
(prod's ``version_swap.id=1``) included, is ever resumed at start or on a
tick; ``services/legacy_swaps.py`` shows them read-only and puts a retired
file back only when the owner asks.

Each step reads, commits, calls the downloader with no write pending, then
writes its move with ``advance_swap`` (from the step it read) and commits.
The caller holds the rename lock; each step holds the locks of every bangumi
with a member in the slot.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized, yielding
from module.conf import settings
from module.domain.episode_naming import read_episode, slot_key_of
from module.domain.episode_versions import (
    SlotView,
    VersionPolicy,
    desired_member,
)
from module.domain.models.episode_version import (
    FINISHED_SWAP_STEPS,
    MemberFileState,
    SwapStep,
    SwapTrigger,
)
from module.domain.models.torrent import Torrent
from module.domain.parser.episode import episode_key_for_name
from module.domain.value_objects import (
    MEDIA_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    TrackedTorrent,
    folder_contains,
    folder_key,
)
from module.repositories.bangumi import BangumiRepository
from module.repositories.episode_version import EpisodeVersionRepository, release_facts
from module.repositories.torrent import TorrentRepository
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
RETIRED_SETTLE_DELAYS = (1.0, 2.0, 4.0)
RETIRED_SETTLE_TIMEOUT = timedelta(minutes=10)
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
    RULE_DISABLED = "rule_disabled"


_LANGUAGE_RE = re.compile(r"[A-Za-z]{2,3}(?:[-_][A-Za-z]{2,4})?")
_GONE = (MemberFileState.TRASHED, MemberFileState.MISSING)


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


def subtitle_suffix(name: str, stem: str) -> Optional[str]:
    """``.ass`` or ``.zh.ass`` when ``name`` is a subtitle of the media file
    ``stem`` (its extension, or a language code and its extension, of the
    same episode); None for any other file, such as ``<stem>.5.zh.ass`` of
    episode 6.5 or ``<stem>.commentary.en.srt``."""
    suffix = _subtitle_tail(name, stem)
    if suffix is None or episode_key_for_name(name) != episode_key_for_name(f"{stem}.mkv"):
        return None
    return suffix


def official_subtitles(files: list[FileIdentity], official_name: str) -> list[FileIdentity]:
    """The subtitles named for ``official_name`` (``<name>.<lang>.ass``)."""
    return [f for f in files if subtitle_suffix(f.name, official_name) is not None]


def _subtitle_tail(name: str, stem: str) -> Optional[str]:
    """``.ass`` or ``.chs.ass`` when ``name`` is ``stem`` plus a subtitle
    extension and at most a language code; None otherwise."""
    if not _is_subtitle(name) or not name.startswith(f"{stem}."):
        return None
    suffix = name[len(stem):]
    parts = suffix[1:].split(".")
    if len(parts) > 2 or (len(parts) == 2 and not _LANGUAGE_RE.fullmatch(parts[0])):
        return None
    return suffix


def _language_suffix(name: str) -> str:
    """The ``.chs.ass`` (or ``.ass``) end of a subtitle name."""
    rest, extension = posixpath.splitext(name)
    language = posixpath.splitext(rest)[1][1:]
    return f".{language}{extension}" if _LANGUAGE_RE.fullmatch(language) else extension


def release_subtitles(
    files: list[FileIdentity], stems: list[str], torrent_hash: Optional[str]
) -> list[tuple[FileIdentity, str]]:
    """The subtitles of one release, each with the suffix it keeps under the
    official name: those named like one of its media names (``stems``: the
    name its file had before it was switched to, ``<official>vN``) plus a
    language code, and those the downloader says are its download."""
    found: list[tuple[FileIdentity, str]] = []
    owner = (torrent_hash or "").lower()
    for file in files:
        if not _is_subtitle(file.name):
            continue
        suffix = next((s for s in (_subtitle_tail(file.name, stem) for stem in stems) if s), None)
        if suffix is None and owner and file.owner_hash == owner:
            suffix = _language_suffix(file.name)
        if suffix is not None:
            found.append((file, suffix))
    return found


def member_media(
    files: list[FileIdentity], torrent_hash: Optional[str], cloud_file_id: Optional[str]
) -> list[FileIdentity]:
    """The media files of ``files`` that are one release's file: the file
    AutoBangumi put under the official name for it (``cloud_file_id``), or
    one the downloader says is the download of ``torrent_hash``."""
    owner = (torrent_hash or "").lower()
    return [
        f for f in files
        if _is_media(f.name)
        and ((cloud_file_id and f.file_id == cloud_file_id) or (owner and f.owner_hash == owner))
    ]


def slot_key_of_file(
    name: str, torrent_name: Optional[str], season: int, offset: int
) -> Optional[str]:
    """The slot key the media file's own name reads as (the torrent name only
    when the file name reads no episode), with the rule's offset."""
    episode = read_episode(name, (None, torrent_name), season, offset)
    return slot_key_of(episode) if episode else None


@dataclass(frozen=True)
class _SwapSnapshot:
    swap_id: int
    step: SwapStep
    created_at: datetime
    deadline_at: Optional[datetime]
    staged_path: Optional[str]
    staging_task_id: Optional[str]
    staging_file_id: Optional[str]
    retired_file_id: Optional[str]
    retired_action: Optional[str]
    old_subtitles_retired: bool
    trigger: SwapTrigger
    slot_id: int
    episode_key: str
    official_name: str
    active_member_id: Optional[int]
    pinned_member_id: Optional[int]
    to_member_id: int
    to_torrent_id: Optional[int]
    from_member_id: Optional[int]
    from_hash: Optional[str]
    from_cloud_file_id: Optional[str]
    to_file_state: MemberFileState
    to_hash: str
    to_cloud_file_id: Optional[str]
    to_version_marked: bool
    to_release_version: int
    to_url: str
    to_name: str
    to_cloud_path: Optional[str]
    season_folder: Optional[str]
    season: int
    offset: int
    rule_disabled: bool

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
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.session = session
        # Every cloud call hands the change queue back while it runs; the
        # steps that call it hold the downloader lane (concurrency/mutation.py).
        self.downloader = yielding(downloader, session)
        self.policy = policy
        self.now = now
        self.sleep = sleep
        self.repo = EpisodeVersionRepository(session)

    @staticmethod
    def _ledger_owns_files() -> bool:
        from module.services.ledger_runtime import ledger_enabled

        return ledger_enabled(settings)

    async def reconcile_slots(self) -> list[int]:
        """Start a swap for each slot whose desired member is not active.
        Never with PikPak (the file ledger owns its files).

        Skips a slot with a swap in flight, and one whose last swap to the
        same member failed or was cancelled: that waits for the user's retry,
        so a dead source is not fetched again every tick. Skips a slot whose
        active or desired release belongs to a disabled rule, and every slot
        with a release in use when the downloader cannot remove a file the
        way the settings ask, or whose desired release is no longer in the
        Season folder when the downloader cannot download it again
        (``can_stage``). One queue turn from the reads through the commit.
        """
        if self._ledger_owns_files():
            return []
        async with serialized(self.session):
            return await self._reconcile_slots()

    async def _reconcile_slots(self) -> list[int]:
        latest = await self.repo.latest_swaps()
        paused = await self.repo.series_with_multi_candidates()
        disabled = await self.repo.members_of_disabled_rules()
        capabilities = self.downloader.capabilities
        can_retire = self.policy.retire_action in capabilities.retire_actions
        created: list[int] = []
        for slot, members in await self.repo.all_slots_with_members():
            last = latest.get(slot.id)
            if last is not None and last.step not in FINISHED_SWAP_STEPS:
                continue
            if slot.active_member_id is not None and not can_retire:
                continue
            by_id = {member.id: release_facts(member) for member in members}
            view = SlotView.of(
                slot, by_id, swap_in_flight=False, auto_paused=slot.series_id in paused
            )
            desired = desired_member(view, list(by_id.values()), self.policy)
            if desired is None or desired == slot.active_member_id:
                continue
            if desired in disabled or slot.active_member_id in disabled:
                continue
            target = next(m for m in members if m.id == desired)
            if target.needs_staging and not capabilities.can_stage:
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
                slot.id, desired, trigger, from_member_id=slot.active_member_id, honor_pin=True
            )
            if swap is not None:
                await self.session.flush()
                created.append(swap.id)
        await self.session.commit()
        return created

    async def run_pending_swaps(self) -> list[int]:
        """Advance every unfinished swap as far as it goes now, then clean
        what cancelled swaps staged. Returns the swaps that moved. Never with
        PikPak: no swap row is resumed there."""
        if self._ledger_owns_files():
            return []
        swap_ids = [swap.id for swap in await self.repo.inflight_swaps()]
        await self.session.commit()
        moved: list[int] = []
        for swap_id in swap_ids:
            if await self.drive(swap_id):
                moved.append(swap_id)
        await self._clean_cancelled()
        return moved

    async def drive(self, swap_id: int) -> bool:
        """Advance one swap step by step until it waits or ends (never with PikPak)."""
        if self._ledger_owns_files():
            return False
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
        async with downloader_lane(), serialized(self.session):
            ctx = await self._load(swap_id)
            await self.session.commit()
            if ctx is None:
                return False
            if ctx.rule_disabled and _before_retire(ctx):
                return await self._fail(ctx, SwapError.RULE_DISABLED, "the rule is disabled")
            if _pinned_elsewhere(ctx) and _before_retire(ctx):
                return await self._cancel(ctx)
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

    async def _load(self, swap_id: int) -> Optional[_SwapSnapshot]:
        swap = await self.repo.get_swap(swap_id, fresh=True)
        if swap is None or swap.step in FINISHED_SWAP_STEPS:
            return None
        slot = await self.repo.get_slot(swap.slot_id, fresh=True)
        to_member = await self.repo.get_member(swap.to_member_id, fresh=True)
        if slot is None or to_member is None:
            return None
        to_torrent = await self.session.get(Torrent, to_member.torrent_id, populate_existing=True)
        trigger = SwapTrigger(swap.trigger)
        bangumi_repo = BangumiRepository(self.session)
        from_hash = from_cloud_file_id = None
        from_rule_disabled = False
        if swap.from_member_id is not None:
            from_member = await self.repo.get_member(swap.from_member_id, fresh=True)
            if from_member is not None:
                from_cloud_file_id = from_member.cloud_file_id
                from_torrent = await self.session.get(
                    Torrent, from_member.torrent_id, populate_existing=True
                )
                from_hash = from_torrent.hash if from_torrent else None
                if from_torrent is not None and from_torrent.bangumi_id is not None:
                    from_bangumi = await bangumi_repo.get_by_id(from_torrent.bangumi_id, fresh=True)
                    from_rule_disabled = from_bangumi is not None and from_bangumi.deleted
        bangumi = None
        if to_torrent is not None and to_torrent.bangumi_id is not None:
            bangumi = await bangumi_repo.get_by_id(to_torrent.bangumi_id, fresh=True)
        return _SwapSnapshot(
            swap_id=swap.id,
            step=SwapStep(swap.step),
            trigger=trigger,
            created_at=_naive(swap.created_at),
            deadline_at=_naive(swap.deadline_at),
            staged_path=swap.staged_path,
            staging_task_id=swap.staging_task_id,
            staging_file_id=swap.staging_file_id,
            retired_file_id=swap.retired_file_id,
            retired_action=swap.retired_action,
            old_subtitles_retired=bool(swap.old_subtitles_retired),
            slot_id=slot.id,
            episode_key=slot.episode_key,
            official_name=slot.official_name,
            active_member_id=slot.active_member_id,
            pinned_member_id=slot.pinned_member_id,
            to_member_id=to_member.id,
            to_torrent_id=to_torrent.id if to_torrent else None,
            from_member_id=swap.from_member_id,
            from_hash=from_hash,
            from_cloud_file_id=from_cloud_file_id,
            to_file_state=MemberFileState(to_member.file_state),
            to_hash=(to_torrent.hash or "").lower() if to_torrent else "",
            to_cloud_file_id=to_member.cloud_file_id,
            to_version_marked=bool(to_member.version_marked),
            to_release_version=to_member.release_version,
            to_url=to_torrent.url if to_torrent else "",
            to_name=to_torrent.name if to_torrent else "",
            to_cloud_path=to_torrent.pikpak_cloud_path if to_torrent else None,
            season_folder=None if bangumi is None or bangumi.path_override else bangumi.save_path,
            season=bangumi.season if bangumi else 1,
            offset=(bangumi.offset or 0) if bangumi else 0,
            rule_disabled=bangumi is None or bangumi.deleted or from_rule_disabled,
        )

    async def _advance(self, ctx: _SwapSnapshot, new_step: SwapStep, **values) -> bool:
        moved = await self.repo.advance_swap(ctx.swap_id, ctx.step, new_step, **values)
        await self.session.commit()
        return moved

    async def _leave_before_retire(
        self, ctx: _SwapSnapshot, new_step: SwapStep, **values
    ) -> Optional[bool]:
        """``_advance`` out of the steps where nothing is removed yet (to
        ``old_retired``, or recording the file ``staged`` retires), unless
        the slot is pinned to another release by now: then the swap is
        cancelled instead. The pin is read after the swap's write, under
        SQLite's write lock, so a pin committed since ``_load`` counts and
        none can commit before this one. True once written, False when the
        swap moved meanwhile, None when it was cancelled."""
        if not await self.repo.advance_swap(ctx.swap_id, ctx.step, new_step, **values):
            await self.session.commit()
            return False
        if await self.repo.pinned_elsewhere(ctx.slot_id, ctx.to_member_id):
            await self.session.rollback()
            await self._cancel(ctx)
            return None
        await self.session.commit()
        return True

    async def _cancel(self, ctx: _SwapSnapshot) -> bool:
        """The user pinned another release before anything was removed:
        cancel, clean what was staged, leave every file as it is."""
        values: dict = {}
        if ctx.staging_task_id or self._is_staged_copy(ctx):
            await self.downloader.cleanup_staging(
                ctx.staging,
                ctx.staging_task_id,
                ctx.staging_file_id if self._is_staged_copy(ctx) else None,
            )
            values.update(staging_task_id=None, staging_file_id=None)
        logger.info(f"[VersionSwap] Swap {ctx.swap_id} cancelled: the slot is pinned to another version")
        return await self._advance(ctx, SwapStep.CANCELLED, **values)

    async def _fail(
        self, ctx: _SwapSnapshot, code: str, detail: str, clean: bool = True, retired: bool = False
    ) -> bool:
        """Mark the swap failed. ``retired``: the old file is already in the
        recycle bin, so its id stays recorded (``name_taken`` always)."""
        values: dict = {"error_code": code, "error_detail": detail[:500]}
        if clean and (ctx.staging_task_id or self._is_staged_copy(ctx)):
            await self.downloader.cleanup_staging(
                ctx.staging,
                ctx.staging_task_id,
                ctx.staging_file_id if self._is_staged_copy(ctx) else None,
            )
            values.update(staging_task_id=None, staging_file_id=None)
        if code != SwapError.NAME_TAKEN and not retired:
            values["retired_file_id"] = None
            values["retired_action"] = None
        logger.warning(f"[VersionSwap] Swap {ctx.swap_id} failed ({code}): {detail}")
        return await self._advance(ctx, SwapStep.FAILED, **values)

    def _is_staged_copy(self, ctx: _SwapSnapshot) -> bool:
        return bool(ctx.staged_path) and folder_contains(ctx.staging, posixpath.dirname(ctx.staged_path))

    def _expired(self, ctx: _SwapSnapshot) -> bool:
        deadline = ctx.deadline_at or (ctx.created_at + SWAP_FETCH_TIMEOUT)
        return self.now() > deadline

    def _verify(self, ctx: _SwapSnapshot, file: FileIdentity) -> Optional[str]:
        """Why ``file`` is not this slot's episode, or None. Only a release
        the user assigned to this episode (``manual_assign``) is checked as a
        media file only: the parser misread it, which is why they assigned
        it. Every other swap, "use this one" too, must read as this episode."""
        if not _is_media(file.name):
            return f"{file.name} is not a media file"
        if not file.size or file.size <= 0:
            return f"{file.name} is empty"
        if ctx.trigger is SwapTrigger.MANUAL_ASSIGN:
            return None
        key = slot_key_of_file(file.name, ctx.to_name, ctx.season, ctx.offset)
        if key != ctx.episode_key:
            return f"{file.name} reads as {key}, not {ctx.episode_key}"
        return None

    async def _requested(self, ctx: _SwapSnapshot) -> bool:
        if ctx.active_member_id == ctx.to_member_id:
            return await self._advance(ctx, SwapStep.DONE)
        if ctx.season_folder is None:
            return await self._fail(ctx, SwapError.UNSUPPORTED, "rule uses a custom path", clean=False)
        if self._expired(ctx):
            return await self._fail(ctx, SwapError.TIMEOUT, "not started within the time limit")
        source = await self._source_in_season(ctx)
        if source is not None:
            if not source.complete:
                return False
            mismatch = self._verify(ctx, source)
            if mismatch:
                return await self._fail(ctx, SwapError.VERIFY_MISMATCH, mismatch, clean=False)
            return await self._stage_done(ctx, source)
        if not ctx.to_url or not ctx.to_hash:
            return await self._fail(ctx, SwapError.SOURCE_DEAD, "the release has no saved URL", clean=False)
        if not self.downloader.capabilities.can_stage:
            return await self._fail(
                ctx, SwapError.UNSUPPORTED, "the downloader cannot download the release again", clean=False
            )
        existing = await self.downloader.inspect_staged(ctx.staging, ctx.to_hash)
        if existing.state != StagingState.MISSING and existing.task_id:
            task_id = existing.task_id
        else:
            task_id = (await self.downloader.stage_torrent(ctx.to_url, ctx.staging)).task_id
        if await self._advance(
            ctx,
            SwapStep.FETCHING,
            staging_task_id=task_id,
            deadline_at=self.now() + SWAP_FETCH_TIMEOUT,
        ):
            return True
        swap = await self.repo.get_swap(ctx.swap_id, fresh=True)
        cancelled = swap is not None and swap.step == SwapStep.CANCELLED
        await self.session.commit()
        if cancelled:
            await self.downloader.cleanup_staging(ctx.staging, task_id)
        return False

    async def _source_in_season(self, ctx: _SwapSnapshot) -> Optional[FileIdentity]:
        """The release's own file directly in the Season folder: the one media
        file there that is its file (``member_media``). It may still be
        downloading (``complete`` False); the caller waits for it."""
        if ctx.to_file_state in _GONE:
            return None
        owned = member_media(
            await self.downloader.list_folder(ctx.season_folder), ctx.to_hash, ctx.to_cloud_file_id
        )
        return owned[0] if len(owned) == 1 else None

    async def _stage_done(self, ctx: _SwapSnapshot, file: FileIdentity) -> bool:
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

    async def _fetching(self, ctx: _SwapSnapshot) -> bool:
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

    async def _staged(self, ctx: _SwapSnapshot) -> bool:
        source = ctx.source
        if ctx.season_folder is None or source is None:
            return await self._advance(ctx, SwapStep.OLD_RETIRED)
        files = await self.downloader.list_folder(ctx.season_folder)
        holders = _holders(ctx, source, files)
        current = await self._staged_file(source, ctx.season_folder, files)
        if current is None:
            return await self._fail(
                ctx, SwapError.SOURCE_DEAD, f"{source.name} is gone after it was checked",
                retired=ctx.retired_file_id is not None,
            )
        if not current.complete:
            if _before_retire(ctx) and self._expired(ctx):
                return await self._fail(
                    ctx, SwapError.TIMEOUT, f"{source.name} did not finish downloading again in time"
                )
            return False
        if ctx.from_member_id is None:
            if holders:
                return await self._fail(
                    ctx, SwapError.NAME_TAKEN, f"{holders[0].name} already holds the official name"
                )
            return await self._leave_before_retire(ctx, SwapStep.OLD_RETIRED) is not False
        if ctx.retired_file_id is None:
            if not holders:
                return await self._leave_before_retire(ctx, SwapStep.OLD_RETIRED) is not False
            if len(holders) > 1:
                return await self._fail(
                    ctx, SwapError.RETIRE_REFUSED, "several files hold the official name"
                )
            target = holders[0]
            if not target.file_id:
                return await self._fail(ctx, SwapError.RETIRE_REFUSED, "the file in use has no id")
            if not member_media([target], ctx.from_hash, ctx.from_cloud_file_id):
                return await self._fail(
                    ctx, SwapError.RETIRE_REFUSED,
                    f"{target.name} is not the download of the release it replaces",
                )
            action = self.policy.retire_action
            recorded = await self._leave_before_retire(
                ctx, SwapStep.STAGED,
                retired_file_id=target.file_id, retired_action=action,
            )
            if not recorded:
                return recorded is None
        else:
            target = _recorded_retire_target(ctx, holders)
            action = ctx.retired_action or self.policy.retire_action
        outcome, _ = await self.downloader.retire_file(
            TrackedTorrent(hash=ctx.from_hash or "", save_path=ctx.season_folder),
            target,
            action,
        )
        if outcome in (RetireOutcome.RETIRED, RetireOutcome.ALREADY_GONE):
            moved = await self.repo.advance_swap(
                ctx.swap_id, SwapStep.STAGED, SwapStep.OLD_RETIRED,
                deadline_at=self.now() + RETIRED_SETTLE_TIMEOUT,
            )
            if moved:
                await self.repo.set_file_state(ctx.from_member_id, MemberFileState.TRASHED)
            await self.session.commit()
            return moved
        code = SwapError.UNSUPPORTED if outcome == RetireOutcome.UNSUPPORTED else SwapError.RETIRE_REFUSED
        return await self._fail(ctx, code, f"retire_file answered {outcome.value}")

    async def _staged_file(
        self, source: FileIdentity, season_folder: str, season_files: list[FileIdentity]
    ) -> Optional[FileIdentity]:
        """The release switched to where it was checked, when it is still a
        non-empty file there; its ``complete`` says whether it is on disk
        whole or downloading again (a qBittorrent recheck)."""
        in_season = folder_key(source.folder) == folder_key(season_folder)
        files = season_files if in_season else await self.downloader.list_folder(source.folder)
        return next(
            (
                f for f in files
                if (f.file_id == source.file_id if source.file_id else f.name == source.name)
                and (f.size or 0) > 0
            ),
            None,
        )

    async def _old_retired(self, ctx: _SwapSnapshot) -> bool:
        source = ctx.source
        if source is None or ctx.season_folder is None:
            return await self._fail(ctx, SwapError.DOWNLOADER_ERROR, "no staged file recorded", clean=False)
        extension = posixpath.splitext(source.name)[1]
        for delay in (*RETIRED_SETTLE_DELAYS, None):
            taken = _holders(ctx, source, await self.downloader.list_folder(ctx.season_folder))
            stranger = next((f for f in taken if not _is_retired(ctx, f)), None)
            if stranger is not None:
                return await self._fail(
                    ctx, SwapError.NAME_TAKEN, f"{stranger.name} holds the official name", clean=False
                )
            if not taken:
                outcome = await self.downloader.place_file(
                    source, ctx.season_folder, f"{ctx.official_name}{extension}"
                )
                if outcome == RenameOutcome.OK:
                    return await self._record_placed(ctx, source)
                if outcome != RenameOutcome.CONFLICT:
                    logger.warning(f"[VersionSwap] Swap {ctx.swap_id}: placing {source.name} failed, will retry")
                    return False
                blocking = _holders(ctx, source, await self.downloader.list_folder(ctx.season_folder))
                if not blocking or not all(_is_retired(ctx, f) for f in blocking):
                    return await self._fail(
                        ctx, SwapError.NAME_TAKEN,
                        "another file took the official name after the old one was retired", clean=False,
                    )
            if delay is not None:
                await self.sleep(delay)
        if self._expired(ctx):
            return await self._fail(
                ctx, SwapError.NAME_TAKEN,
                f"the retired file {ctx.retired_file_id} still holds the official name", clean=False,
            )
        logger.info(
            f"[VersionSwap] Swap {ctx.swap_id}: the retired file {ctx.retired_file_id} "
            "still lists under the official name, will retry"
        )
        return False

    async def _record_placed(self, ctx: _SwapSnapshot, source: FileIdentity) -> bool:
        moved = await self.repo.advance_swap(ctx.swap_id, SwapStep.OLD_RETIRED, SwapStep.PLACED)
        if moved:
            await self.repo.set_active(ctx.slot_id, ctx.to_member_id)
            await self.repo.set_file_state(
                ctx.to_member_id, MemberFileState.READY, cloud_file_id=source.file_id
            )
            if ctx.to_torrent_id is not None:
                torrent = await TorrentRepository(self.session).mark_renamed(ctx.to_torrent_id, 1)
                torrent.downloaded = True
        await self.session.commit()
        return moved

    async def _placed(self, ctx: _SwapSnapshot) -> bool:
        """Retire the old release's official subtitles and record that in
        its own commit, then give the new release's subtitles the official
        name: a rerun after that commit never retires those."""
        if ctx.season_folder is not None:
            if ctx.from_member_id is not None and not ctx.old_subtitles_retired:
                await self._retire_old_subtitles(ctx)
                if not await self._advance(
                    ctx, SwapStep.PLACED, old_subtitles_retired=True
                ):
                    return False
            await self._name_new_subtitles(ctx)
        if ctx.staging_task_id or self._is_staged_copy(ctx):
            await self.downloader.cleanup_staging(ctx.staging, ctx.staging_task_id)
        return await self._advance(ctx, SwapStep.DONE)

    async def _retire_old_subtitles(self, ctx: _SwapSnapshot) -> None:
        files = await self.downloader.list_folder(ctx.season_folder)
        for subtitle in official_subtitles(files, ctx.official_name):
            if subtitle.owner_hash and subtitle.owner_hash == ctx.to_hash:
                continue
            outcome, _ = await self.downloader.retire_file(
                TrackedTorrent(hash=ctx.from_hash or "", save_path=ctx.season_folder),
                subtitle,
                ctx.retired_action or self.policy.retire_action,
            )
            if outcome not in (RetireOutcome.RETIRED, RetireOutcome.ALREADY_GONE):
                logger.warning(f"[VersionSwap] Keeping subtitle {subtitle.name}: {outcome.value}")

    async def _name_new_subtitles(self, ctx: _SwapSnapshot) -> None:
        """Give the new release's subtitles in the Season folder the official
        name: those named like its file before it was switched to (``[Group]
        Show - 06v2 [1080p].chs.ass``, ``Show S01E06v2.chs.ass``) and those
        the downloader says are its download (``release_subtitles``)."""
        source = ctx.source
        if source is None:
            return
        stems = []
        if folder_key(source.folder) == folder_key(ctx.season_folder):
            stems.append(posixpath.splitext(source.name)[0])
        if ctx.to_version_marked:
            stems.append(f"{ctx.official_name}v{ctx.to_release_version}")
        stems = [stem for stem in stems if stem != ctx.official_name]
        files = await self.downloader.list_folder(ctx.season_folder)
        for file, suffix in release_subtitles(files, stems, ctx.to_hash):
            if file.name == f"{ctx.official_name}{suffix}":
                continue
            outcome = await self.downloader.place_file(file, ctx.season_folder, f"{ctx.official_name}{suffix}")
            if outcome != RenameOutcome.OK:
                logger.warning(f"[VersionSwap] Keeping subtitle {file.name}: {outcome.value}")

    async def _clean_cancelled(self) -> None:
        """Clean what a swap cancelled while fetching had staged, once. Each
        one in a turn of the downloader lane: read again (still cancelled,
        same staging task), clean, record."""
        swaps = [(s.id, s.staging_task_id) for s in await self.repo.cancelled_with_staging()]
        await self.session.commit()
        for swap_id, task_id in swaps:
            async with downloader_lane(), serialized(self.session):
                swap = await self.repo.get_swap(swap_id, fresh=True)
                if swap is None or swap.step != SwapStep.CANCELLED or swap.staging_task_id != task_id:
                    continue
                slot_id = swap.slot_id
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

    async def converge_legacy_names(self) -> list[str]:
        """Rename a lone ``<official>v2.mp4`` (named before official names
        dropped vN) to ``<official>.mp4``, its subtitles with it.

        Only where no file holds the official name and exactly one ``vN``
        file does; it renames, never removes. Two names side by side are a
        ``pre_existing`` swap for the owner to approve. Returns the new names.
        """
        if self._ledger_owns_files():
            return []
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
                async with downloader_lane(), serialized(self.session):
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


def _holders(ctx: _SwapSnapshot, source: FileIdentity, files: list[FileIdentity]) -> list[FileIdentity]:
    """The media files under the official name, with any extension, other
    than the release switched to."""
    return [
        f for f in official_media_files(files, ctx.official_name)
        if not (source.file_id and f.file_id == source.file_id)
        and not (folder_key(f.folder) == folder_key(source.folder) and f.name == source.name)
    ]


def _before_retire(ctx: _SwapSnapshot) -> bool:
    return ctx.step in (SwapStep.REQUESTED, SwapStep.FETCHING) or (
        ctx.step == SwapStep.STAGED and ctx.retired_file_id is None
    )


def _pinned_elsewhere(ctx: _SwapSnapshot) -> bool:
    """The user pinned a release other than the one this swap switches to."""
    return ctx.pinned_member_id not in (None, ctx.to_member_id)


def _is_retired(ctx: _SwapSnapshot, file: FileIdentity) -> bool:
    """The file is the one this swap retired, still listed: the listing has
    not caught up with the retire yet."""
    return ctx.retired_file_id is not None and file.file_id == ctx.retired_file_id


def _recorded_retire_target(ctx: _SwapSnapshot, holders: list[FileIdentity]) -> FileIdentity:
    return next(
        (f for f in holders if f.file_id == ctx.retired_file_id),
        FileIdentity(ctx.season_folder, ctx.official_name, ctx.retired_file_id),
    )


def _replace_staged(ctx: _SwapSnapshot, file: FileIdentity) -> _SwapSnapshot:
    return replace(ctx, staged_path=f"{file.folder.rstrip('/')}/{file.name}", staging_file_id=file.file_id)


async def retire_member_file(
    session: AsyncSession, downloader: DownloaderProtocol, policy: VersionPolicy, member_id: int
) -> str:
    """Retire the one file of a held member (the version center's
    ``keep_current``), through ``retire_file`` by its id: the one media file
    directly in its Season folder that is its file (``member_media``). Never
    the file under its slot's official name; ``refused`` when that file
    cannot be found that way. Returns the ``RetireOutcome`` value. The
    caller holds the slot's bangumi locks; no write is pending here."""
    repo = EpisodeVersionRepository(session)
    member = await repo.get_member(member_id, fresh=True)
    if member is None or member.file_state in _GONE:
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
    owned = member_media(await downloader.list_folder(season), torrent.hash, member.cloud_file_id)
    if len(owned) != 1:
        return RetireOutcome.REFUSED.value
    if slot is not None and posixpath.splitext(owned[0].name)[0] == slot.official_name:
        return RetireOutcome.REFUSED.value
    tracked = TrackedTorrent(hash=torrent.hash.lower(), save_path=season)
    outcome, _ = await downloader.retire_file(tracked, owned[0], policy.retire_action)
    return outcome.value


def wants_hold_notices(config: Config) -> bool:
    return config.notification.enable and config.bangumi_manage.notify_version_conflict


async def notify_version_hold(config: Config, title: str, detail: str) -> None:
    """Tell the owner a release was held, when they asked for it and a
    notification channel is set; never fails the caller."""
    if not wants_hold_notices(config):
        return
    from module.services.notification import send_notification

    try:
        await send_notification(f"[AutoBangumi] 版本需要確認：{title}", detail, config)
    except Exception as e:
        logger.warning(f"[VersionSwap] Could not send the hold notification: {e}")
