"""Version swaps: put another release of an episode under its official name.

Download-Before-Delete. A swap walks ``requested -> fetching -> staged ->
old_retired -> placed -> done``; it removes the file in use only in
``staged``, once the release it switches to is a verified file, and only
through the downloader's ``retire_file`` (one file, by id). A failure before
then (release gone, timeout, mismatch, refused removal) only marks the swap
``failed``: the file in use stays. A failure after it says in the same turn what
the episode has left (``_end``).

Past ``requested`` the show cannot be edited, merged or undone, so each step
there reads whether its files are still there and ends when they are not, or
when qBittorrent went on refusing past a time limit. Only a qBittorrent that
does not answer is waited for without end.

Every step reads what the cloud holds now and does only the difference, so
a step that crashed anywhere is run again from the stored step:

* ``requested``   nothing was touched yet. It waits while the show settles:
                  while the file in use is still to be put in place under the
                  official name, and while the release switched to is moving,
                  or in another folder the settle still moves it from. A file
                  in use the settle gave up on -> failed ``in_use_not_held``
                  (qBittorrent does not have it) or ``in_use_not_in_place``
                  (its name is taken, or it cannot be named). Then the other
                  release is in the Season folder -> staged (it waits while
                  that file is still downloading); else failed
                  ``unsupported``: no downloader downloads a release again.
                  The turn that leaves ``requested`` reads the show again and
                  goes on only when it is what the step checked.
* ``fetching``    a download no downloader runs -> failed ``unsupported``.
* ``staged``      the release switched to must still be in the Season folder
                  (else failed: ``source_dead`` while the file in use is
                  there, ``source_lost`` when that is gone too) and complete
                  on disk (else it waits: a qBittorrent recheck downloads it
                  again; failed ``timeout`` past the time limit); the
                  file under the official name, with any extension, must be
                  the replaced release's file, by the id recorded when it was
                  placed or as its download (else failed ``retire_refused``);
                  with no release replaced, any such file fails
                  ``name_taken``. Its id and the retire action are written
                  first, then it is retired by that id with that action; a
                  rerun finds it gone (or finishes the delete on that id) ->
                  old_retired. One qBittorrent does not remove within
                  ``RETIRED_SETTLE_TIMEOUT`` -> failed ``retire_refused``.
* ``old_retired`` the staged file must still be there (else failed
                  ``source_lost``); it is renamed to the official name;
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
                  folder, an entry with no id) fails at once. A rename
                  qBittorrent refuses past the time limit -> failed
                  ``downloader_error``.
* ``placed``      the old version's official subtitles are retired and that
                  is committed (``old_subtitles_retired``); then the new
                  release's subtitles take the official name -> done.

A failure once ``staged`` recorded the file to retire keeps its id
(``retired_file_id``), so the page can say what became of it. While that file
is still there the version in use stays, and the settle gives it back a name it
was set aside from. When it is gone, the episode has no file in use: the swap
that fails clears the slot's active member, and hands the release switched to
to the settle, which puts it in place once it can. With that release gone too
(``source_lost``) a pin on it is cleared: the next version downloaded is used.

A swap fails before it removes anything when ``SwitchRules`` says no switch
can run: ``rule_disabled`` when the rule of the release switched to, or of the
release it replaces, is disabled, else ``unsupported``. A torrent another
card has too is never removed (``retire_refused``). It is
cancelled before it removes anything when the slot is pinned to
another release (the user chose it after the swap was requested): checked
when the step starts and again in the write that records the file to retire.
Only a release the user assigned to an episode (``manual_assign``) is not read again
for its episode: the parser misread it, which is why the user chose. "Use
this one" (``conflict_resolve``) is checked like any other swap. The episode
is read from the name in the ``.torrent``, as the settle reads it.

This is qBittorrent's executor only. With PikPak the file ledger owns every
file (``ledger_runtime.ledger_enabled``): this service never runs, so no
swap row of before the ledger, a failed one holding ``retired_file_id``
(prod's ``version_swap.id=1``) included, is ever resumed at start or on a
tick; ``services/legacy_swaps.py`` shows them read-only and puts a retired
file back only when the owner asks.

Each step reads, commits, calls the downloader with no write pending, then
writes its move with ``advance_swap`` (from the step it read) and commits.
The caller holds the rename lock; each step holds the downloader lane.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import TYPE_CHECKING, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized, yielding
from module.conf import settings
from module.domain.episode_naming import read_episode, slot_key_of
from module.domain.episode_versions import (
    SlotView,
    SwitchBlock,
    SwitchRules,
    VersionPolicy,
    desired_member,
)
from module.domain.models.episode_version import (
    FINISHED_SWAP_STEPS,
    GONE_FILE_STATES,
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapStep,
    SwapTrigger,
)
from module.domain.models.torrent import RenameError, RenameStatus, Torrent
from module.domain.parser.episode import episode_key_for_name
from module.domain.show_layout import same_folder
from module.domain.torrent_manifest import ManifestError
from module.domain.value_objects import (
    MEDIA_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    TrackedTorrent,
    folder_key,
)
from module.repositories.bangumi import BangumiRepository
from module.repositories.episode_version import EpisodeVersionRepository, release_facts
from module.repositories.torrent import TorrentRepository
from module.services.downloader.interface import (
    DownloaderRefused,
    DownloaderUnsupported,
    FileIdentity,
    RenameOutcome,
    RetireOutcome,
)

if TYPE_CHECKING:
    from module.conf import Config
    from module.conf.models import BangumiManage
    from module.services.downloader.interface import PathDownloaderProtocol

logger = logging.getLogger(__name__)

SWAP_FETCH_TIMEOUT = timedelta(hours=6)
RETIRED_SETTLE_DELAYS = (1.0, 2.0, 4.0)
RETIRED_SETTLE_TIMEOUT = timedelta(minutes=10)
MAX_STEPS_PER_RUN = 8


class SwapError:
    SOURCE_DEAD = "source_dead"
    """The release switched to is gone; the file in use was kept."""
    SOURCE_LOST = "source_lost"
    """The release switched to is gone, and so is the file it replaced."""
    IN_USE_NOT_HELD = "in_use_not_held"
    IN_USE_NOT_IN_PLACE = "in_use_not_in_place"
    TIMEOUT = "timeout"
    VERIFY_MISMATCH = "verify_mismatch"
    RETIRE_REFUSED = "retire_refused"
    NAME_TAKEN = "name_taken"
    DOWNLOADER_ERROR = "downloader_error"
    UNSUPPORTED = "unsupported"
    RULE_DISABLED = "rule_disabled"


_NO_DOWNLOAD_AGAIN = "the downloader cannot download the release again"
_WHY_BLOCKED = {
    SwitchBlock.RULE_DISABLED: (SwapError.RULE_DISABLED, "the rule is disabled"),
    SwitchBlock.OWN_FOLDER: (SwapError.UNSUPPORTED, "rule uses a custom path"),
    SwitchBlock.NAMING_METHOD: (SwapError.UNSUPPORTED, "the rename method gives files no name of their own"),
    SwitchBlock.RETIRE_ACTION: (
        SwapError.UNSUPPORTED, "the settings ask for the recycle bin and the downloader has none"),
}
_LANGUAGE_RE = re.compile(r"[A-Za-z]{2,3}(?:[-_][A-Za-z]{2,4})?")


def version_policy(manage: BangumiManage) -> VersionPolicy:
    """The switching rules ``settings.bangumi_manage`` sets."""
    return VersionPolicy(
        auto_upgrade_release=manage.auto_upgrade_release,
        auto_upgrade_silent_repost=manage.auto_upgrade_silent_repost,
        retire_action=manage.replaced_file_action,
    )


def switch_rules(
    config: Config, downloader: PathDownloaderProtocol, policy: Optional[VersionPolicy] = None
) -> SwitchRules:
    """The verdict on versions as the settings and ``downloader`` have it."""
    manage = config.bangumi_manage
    return SwitchRules(
        policy or version_policy(manage), manage.rename_method, downloader.capabilities.retire_actions)


def _settles(torrent: Torrent) -> bool:
    """The settle still puts its file in place; it tries an error again."""
    return torrent.bangumi_id is not None and torrent.rename_status in (RenameStatus.PENDING, RenameStatus.ERROR)


def _not_in_place(torrent: Torrent) -> Optional[str]:
    """Why its file is not in place and nothing works on it any more."""
    if torrent.rename_status == RenameStatus.DONE or _settles(torrent):
        return None
    held = torrent.rename_error != RenameError.NOT_HELD.value
    return SwapError.IN_USE_NOT_IN_PLACE if held else SwapError.IN_USE_NOT_HELD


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
    from_torrent_id: Optional[int]
    from_hash: Optional[str]
    from_cloud_file_id: Optional[str]
    to_file_state: MemberFileState
    to_hash: str
    to_cloud_file_id: Optional[str]
    to_version_marked: bool
    to_release_version: int
    to_name: str
    season_folder: Optional[str]
    season: int
    offset: int
    block: Optional[SwitchBlock]
    in_use_settles: bool
    """The settle still puts the slot's active file in place."""
    in_use_error: Optional[str]
    """Why that file is not in place, once the settle gave up on it."""
    to_settles: bool
    """The settle still moves the release switched to."""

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
        downloader: PathDownloaderProtocol,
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
        so a dead source is not tried again every tick. Skips a slot where
        no switch can run (``SwitchRules``) and one whose desired release is
        no longer in the Season folder. One queue turn from the reads through
        the commit.
        """
        if self._ledger_owns_files():
            return []
        async with serialized(self.session):
            return await self._reconcile_slots()

    async def _reconcile_slots(self) -> list[int]:
        rules = switch_rules(settings, self.downloader, self.policy)
        latest = await self.repo.latest_swaps()
        paused = await self.repo.series_with_multi_candidates()
        due: list[tuple[EpisodeSlot, SlotMember, Optional[SlotMember]]] = []
        for slot, members in await self.repo.all_slots_with_members():
            last = latest.get(slot.id)
            if last is not None and last.step not in FINISHED_SWAP_STEPS:
                continue
            by_id = {member.id: release_facts(member) for member in members}
            view = SlotView.of(
                slot, by_id, swap_in_flight=False, auto_paused=slot.series_id in paused
            )
            desired = desired_member(view, list(by_id.values()), self.policy)
            if desired is None or desired == slot.active_member_id:
                continue
            target = next(m for m in members if m.id == desired)
            if target.file_gone or (
                last is not None
                and last.to_member_id == desired
                and last.step in (SwapStep.FAILED, SwapStep.CANCELLED)
            ):
                continue
            due.append((slot, target, next((m for m in members if m.id == slot.active_member_id), None)))
        states = await self.repo.rule_states(
            {m.torrent_id for _, *pair in due for m in pair if m is not None and m.torrent_id is not None})
        created: list[int] = []
        for slot, target, in_use in due:
            if rules.block(states.get(target.torrent_id), states.get(in_use.torrent_id) if in_use else None,
                           replaces=in_use is not None):
                continue
            trigger = (
                SwapTrigger.MANUAL_SWITCH if slot.pinned_member_id is not None else SwapTrigger.AUTO_UPGRADE
            )
            swap = await self.repo.create_swap(
                slot.id, target.id, trigger, from_member_id=slot.active_member_id, honor_pin=True
            )
            if swap is not None:
                await self.session.flush()
                created.append(swap.id)
        await self.session.commit()
        return created

    async def run_pending_swaps(self) -> list[int]:
        """Advance every unfinished swap as far as it goes now. Returns the
        swaps that moved. Never with PikPak: no swap row is resumed there."""
        if self._ledger_owns_files():
            return []
        swap_ids = [swap.id for swap in await self.repo.inflight_swaps()]
        await self.session.commit()
        moved: list[int] = []
        for swap_id in swap_ids:
            if await self.drive(swap_id):
                moved.append(swap_id)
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
            if ctx.block is not None and _before_retire(ctx):
                code, detail = _WHY_BLOCKED[ctx.block]
                return await self._fail(ctx, code, detail)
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
        from_hash = from_cloud_file_id = from_torrent = None
        if swap.from_member_id is not None:
            from_member = await self.repo.get_member(swap.from_member_id, fresh=True)
            if from_member is not None:
                from_cloud_file_id = from_member.cloud_file_id
                from_torrent = await self.session.get(
                    Torrent, from_member.torrent_id, populate_existing=True
                )
                from_hash = from_torrent.hash if from_torrent else None
        in_use = None
        if slot.active_member_id is not None:
            in_use = await self.repo.torrent_of_member(slot.active_member_id)
        bangumi = None
        if to_torrent is not None and to_torrent.bangumi_id is not None:
            bangumi = await bangumi_repo.get_by_id(to_torrent.bangumi_id, fresh=True)
        states = await self.repo.rule_states([t.id for t in (to_torrent, from_torrent) if t is not None])
        block = switch_rules(settings, self.downloader, self.policy).block(
            states.get(to_torrent.id) if to_torrent is not None else None,
            states.get(from_torrent.id) if from_torrent is not None else None,
            replaces=swap.from_member_id is not None)
        return _SwapSnapshot(
            swap_id=swap.id,
            step=SwapStep(swap.step),
            trigger=trigger,
            created_at=_naive(swap.created_at),
            deadline_at=_naive(swap.deadline_at),
            staged_path=swap.staged_path,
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
            from_torrent_id=from_torrent.id if from_torrent else None,
            from_hash=from_hash,
            from_cloud_file_id=from_cloud_file_id,
            to_file_state=MemberFileState(to_member.file_state),
            to_hash=(to_torrent.hash or "").lower() if to_torrent else "",
            to_cloud_file_id=to_member.cloud_file_id,
            to_version_marked=bool(to_member.version_marked),
            to_release_version=to_member.release_version,
            to_name=to_torrent.name if to_torrent else "",
            season_folder=None if bangumi is None or bangumi.path_override else bangumi.save_path,
            season=bangumi.season if bangumi else 1,
            offset=(bangumi.offset or 0) if bangumi else 0,
            block=block,
            in_use_settles=in_use is not None and _settles(in_use),
            in_use_error=None if in_use is None else _not_in_place(in_use),
            to_settles=to_torrent is not None and _settles(to_torrent),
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
        cancel and leave every file as it is."""
        logger.info(f"[VersionSwap] Swap {ctx.swap_id} cancelled: the slot is pinned to another version")
        return await self._advance(ctx, SwapStep.CANCELLED)

    async def _fail(self, ctx: _SwapSnapshot, code: str, detail: str) -> bool:
        """Mark a swap failed that removed nothing: the episode stays as it is."""
        logger.warning(f"[VersionSwap] Swap {ctx.swap_id} failed ({code}): {detail}")
        return await self._advance(
            ctx, SwapStep.FAILED, error_code=code, error_detail=detail[:500], retired_file_id=None, retired_action=None)

    async def _end(self, ctx: _SwapSnapshot, code: str, detail: str, files: list[FileIdentity]) -> bool:
        """Mark a swap failed whose files may have gone, the old one or the
        one switched to, and write in the same turn what the episode has left.
        ``files``: the Season folder as the step saw it. A release switched to
        that is not in it is the reason, whatever else stopped the step."""
        confirmed = ctx.step == SwapStep.OLD_RETIRED and ctx.retired_file_id is not None
        kept = not confirmed and any(_is_old(ctx, f) for f in files)
        lost = ctx.source is None or _checked_file(ctx.source, ctx.source.folder, files) is None
        if lost:
            code = SwapError.SOURCE_DEAD if kept else SwapError.SOURCE_LOST
            detail = f"{ctx.to_name} is no longer in the show's folder"
        logger.warning(f"[VersionSwap] Swap {ctx.swap_id} failed ({code}): {detail}")
        moved = await self.repo.advance_swap(
            ctx.swap_id, ctx.step, SwapStep.FAILED, error_code=code, error_detail=detail[:500])
        if moved and lost:
            await self.repo.set_file_state(ctx.to_member_id, MemberFileState.MISSING)
        if moved and kept:
            # It may be under the name it was set aside to.
            await self._ask_to_settle(ctx.from_torrent_id)
        elif moved:
            slot = await self.repo.get_slot(ctx.slot_id, fresh=True)
            if ctx.from_member_id is not None:
                await self.repo.set_file_state(
                    ctx.from_member_id,
                    MemberFileState.MISSING if ctx.retired_file_id is None else MemberFileState.TRASHED)
                if slot.active_member_id == ctx.from_member_id:
                    await self.repo.clear_active(slot.id)
            if lost and slot.pinned_member_id == ctx.to_member_id:
                slot = await self.repo.get_slot(slot.id, fresh=True)
                await self.repo.set_pinned(slot.id, None, slot.version)
            await self._ask_to_settle(ctx.to_torrent_id)
        await self.session.commit()
        return moved

    async def _ask_to_settle(self, torrent_id: Optional[int]) -> None:
        if torrent_id is not None:
            await TorrentRepository(self.session).clear_rename_conflict(torrent_id)

    def _expired(self, ctx: _SwapSnapshot) -> bool:
        deadline = ctx.deadline_at or (ctx.created_at + SWAP_FETCH_TIMEOUT)
        return self.now() > deadline

    async def _verify(self, ctx: _SwapSnapshot, file: FileIdentity) -> Optional[str]:
        """Why ``file`` is not this slot's episode, or None. Only a release
        the user assigned to this episode (``manual_assign``) is checked as a
        media file only: the parser misread it, which is why they assigned
        it. Every other swap, "use this one" too, must read as this episode,
        by the name the release group gave the file: AutoBangumi may have
        named it before, with another offset."""
        if not _is_media(file.name):
            return f"{file.name} is not a media file"
        if not file.size or file.size <= 0:
            return f"{file.name} is empty"
        if ctx.trigger is SwapTrigger.MANUAL_ASSIGN:
            return None
        try:
            names = await self.downloader.original_names(ctx.to_hash)
        except ManifestError as e:
            return f"the names in the torrent of {file.name} cannot be read: {e}"
        name = next((path for path in names.values() if _is_media(path)), file.name)
        key = slot_key_of_file(name, ctx.to_name, ctx.season, ctx.offset)
        if key != ctx.episode_key:
            return f"{name} reads as {key}, not {ctx.episode_key}"
        return None

    async def _requested(self, ctx: _SwapSnapshot) -> bool:
        if ctx.active_member_id == ctx.to_member_id:
            return await self._advance(ctx, SwapStep.DONE)
        if ctx.in_use_settles:
            return False
        if ctx.in_use_error is not None:
            return await self._fail(ctx, ctx.in_use_error, "the file in use is not in its place, and nothing puts it there")
        held = (await self.downloader.held([ctx.to_hash])).get(ctx.to_hash) if ctx.to_hash else None
        if held is not None and (
                held.moving or (ctx.to_settles and not same_folder(held.folder, ctx.season_folder))):
            return False
        source = await self._source_in_season(ctx)
        if source is None:
            return await self._fail(ctx, SwapError.UNSUPPORTED, _NO_DOWNLOAD_AGAIN)
        if not source.complete:
            if self._expired(ctx):
                return await self._fail(ctx, SwapError.TIMEOUT, "not downloaded within the time limit")
            return False
        mismatch = await self._verify(ctx, source)
        if mismatch:
            return await self._fail(ctx, SwapError.VERIFY_MISMATCH, mismatch)
        return await self._stage_done(ctx, source)

    async def _source_in_season(self, ctx: _SwapSnapshot) -> Optional[FileIdentity]:
        """The release's own file directly in the Season folder: the one media
        file there that is its file (``member_media``). It may still be
        downloading (``complete`` False); the caller waits for it."""
        if ctx.to_file_state in GONE_FILE_STATES:
            return None
        owned = member_media(
            await self.downloader.list_folder(ctx.season_folder), ctx.to_hash, ctx.to_cloud_file_id
        )
        return owned[0] if len(owned) == 1 else None

    async def _stage_done(self, ctx: _SwapSnapshot, file: FileIdentity) -> bool:
        """Leave ``requested``, in the turn that finds the show as the step
        checked it: an edit since then waits for its settle again."""
        if await self._load(ctx.swap_id) != ctx:
            await self.session.commit()
            return False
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
        return await self._fail(ctx, SwapError.UNSUPPORTED, _NO_DOWNLOAD_AGAIN)

    async def _staged(self, ctx: _SwapSnapshot) -> bool:
        source = ctx.source
        if ctx.season_folder is None or source is None:
            return await self._without_a_folder(ctx)
        files = await self.downloader.list_folder(ctx.season_folder)
        fail = self._fail if _before_retire(ctx) else partial(self._end, files=files)
        holders = _holders(ctx, source, files)
        current = _checked_file(source, ctx.season_folder, files)
        if current is None:
            return await self._end(ctx, SwapError.SOURCE_DEAD, f"{source.name} is gone after it was checked", files)
        if not current.complete:
            if self._expired(ctx):
                return await fail(ctx, SwapError.TIMEOUT, f"{source.name} did not finish downloading again in time")
            return False
        limit = self.now() + RETIRED_SETTLE_TIMEOUT
        if ctx.from_member_id is None:
            if holders:
                return await self._fail(
                    ctx, SwapError.NAME_TAKEN, f"{holders[0].name} already holds the official name"
                )
            return await self._leave_before_retire(ctx, SwapStep.OLD_RETIRED, deadline_at=limit) is not False
        if ctx.retired_file_id is None:
            if not holders:
                return await self._leave_before_retire(ctx, SwapStep.OLD_RETIRED, deadline_at=limit) is not False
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
            if await self.repo.others_have(ctx.from_member_id):
                return await self._fail(
                    ctx, SwapError.RETIRE_REFUSED, f"another card has the torrent of {target.name} too")
            action = self.policy.retire_action
            recording = {"retired_file_id": target.file_id, "retired_action": action, "deadline_at": limit}
            recorded = await self._leave_before_retire(ctx, SwapStep.STAGED, **recording)
            if not recorded:
                return recorded is None
            ctx = replace(ctx, **recording)
        else:
            target = _recorded_retire_target(ctx, holders)
            action = ctx.retired_action or self.policy.retire_action
        try:
            outcome, _ = await self.downloader.retire_file(
                TrackedTorrent(hash=ctx.from_hash or "", save_path=ctx.season_folder),
                target,
                action,
            )
        except DownloaderRefused as e:
            if not self._expired(ctx):
                raise
            files = await self.downloader.list_folder(ctx.season_folder)
            return await self._end(ctx, SwapError.RETIRE_REFUSED, str(e), files)
        if outcome in (RetireOutcome.RETIRED, RetireOutcome.ALREADY_GONE):
            moved = await self.repo.advance_swap(
                ctx.swap_id, SwapStep.STAGED, SwapStep.OLD_RETIRED, deadline_at=self.now() + RETIRED_SETTLE_TIMEOUT)
            if moved:
                await self.repo.set_file_state(ctx.from_member_id, MemberFileState.TRASHED)
            await self.session.commit()
            return moved
        code = SwapError.UNSUPPORTED if outcome == RetireOutcome.UNSUPPORTED else SwapError.RETIRE_REFUSED
        # An answer to the first try says that nothing was touched.
        return await fail(ctx, code, f"retire_file answered {outcome.value}")

    async def _without_a_folder(self, ctx: _SwapSnapshot) -> bool:
        """The release switched to has no card in the show's folder any more."""
        detail = "the release switched to has no rule with the show's folder any more"
        if _before_retire(ctx):
            return await self._fail(ctx, SwapError.UNSUPPORTED, detail)
        files = await self.downloader.list_folder(ctx.source.folder) if ctx.source is not None else []
        return await self._end(ctx, SwapError.UNSUPPORTED, detail, files)

    async def _old_retired(self, ctx: _SwapSnapshot) -> bool:
        source = ctx.source
        if source is None or ctx.season_folder is None:
            return await self._without_a_folder(ctx)
        extension = posixpath.splitext(source.name)[1]
        for delay in (*RETIRED_SETTLE_DELAYS, None):
            files = await self.downloader.list_folder(ctx.season_folder)
            if _checked_file(source, ctx.season_folder, files) is None:
                return await self._end(ctx, SwapError.SOURCE_LOST, f"{source.name} is gone", files)
            taken = _holders(ctx, source, files)
            stranger = next((f for f in taken if not _is_retired(ctx, f)), None)
            if stranger is not None:
                return await self._end(
                    ctx, SwapError.NAME_TAKEN, f"{stranger.name} holds the official name", files
                )
            if not taken:
                outcome = await self.downloader.place_file(
                    source, ctx.season_folder, f"{ctx.official_name}{extension}"
                )
                if outcome == RenameOutcome.OK:
                    return await self._record_placed(ctx, source)
                if outcome != RenameOutcome.CONFLICT:
                    if self._expired(ctx):
                        return await self._end(
                            ctx, SwapError.DOWNLOADER_ERROR,
                            f"{source.name} did not get the official name in time", files)
                    logger.warning(f"[VersionSwap] Swap {ctx.swap_id}: placing {source.name} failed, will retry")
                    return False
                files = await self.downloader.list_folder(ctx.season_folder)
                blocking = _holders(ctx, source, files)
                if not blocking or not all(_is_retired(ctx, f) for f in blocking):
                    return await self._end(
                        ctx, SwapError.NAME_TAKEN,
                        "another file took the official name after the old one was retired", files,
                    )
            if delay is not None:
                await self.sleep(delay)
        if self._expired(ctx):
            return await self._end(
                ctx, SwapError.NAME_TAKEN,
                f"the retired file {ctx.retired_file_id} still holds the official name", files,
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
                torrent = await TorrentRepository(self.session).mark_renamed(ctx.to_torrent_id, 1, keep_time=True)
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


def _checked_file(
    source: FileIdentity, season_folder: str, season_files: list[FileIdentity]
) -> Optional[FileIdentity]:
    """The release switched to where it was checked, when it is still a
    non-empty file in the Season folder; its ``complete`` says whether it is
    on disk whole or downloading again (a qBittorrent recheck)."""
    if folder_key(source.folder) != folder_key(season_folder):
        return None
    return next(
        (
            f for f in season_files
            if (f.file_id == source.file_id if source.file_id else f.name == source.name)
            and (f.size or 0) > 0
        ),
        None,
    )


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


def _is_old(ctx: _SwapSnapshot, file: FileIdentity) -> bool:
    """The file is the one the swap replaces, under whatever name."""
    return file.file_id is not None and file.file_id in (ctx.retired_file_id, ctx.from_cloud_file_id) or (
        ctx.from_hash is not None and file.owner_hash == ctx.from_hash.lower())


def _recorded_retire_target(ctx: _SwapSnapshot, holders: list[FileIdentity]) -> FileIdentity:
    return next(
        (f for f in holders if f.file_id == ctx.retired_file_id),
        FileIdentity(ctx.season_folder, ctx.official_name, ctx.retired_file_id),
    )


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
