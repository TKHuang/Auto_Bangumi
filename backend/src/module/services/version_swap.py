"""Version swaps: put another release of an episode under its official name.

Download-Before-Delete. A swap walks ``requested -> fetching -> staged ->
old_retired -> placed -> done``; it removes the file in use only in
``staged``, once the release it switches to is a verified file, and only
through the downloader's ``retire_file`` (one release, by id). A failure before
then (release gone, timeout, mismatch, refused removal) only marks the swap
``failed``: the file in use stays. A failure after it says in the same turn what
the episode has left (``_end``).

Whether a file is there is what the disk shows (``Presence``), never what its
torrent says. So the old file goes only while the new one is seen there, and
the new one is in use, and the swap done, only by a look that shows it under
the official name after the last change. Whatever step finds the release
switched to gone writes it down as missing, with no pin on it, in the turn
that ends the swap. While the disk is away no step reads anything
(``LibraryAway``): the swap stays where it is, past any time limit, and goes on
once it is back.

A torrent of the owner's own (``HeldTorrent.ours``) with the hash of a release
is not that release: for a swap it is not there, and nothing touches it. A file
another torrent may have written too is no verified file: a swap to it fails
with ``same_file`` before the file in use goes.

A release is its video and the other files of its torrent: they are retired
together. A swap names the video alone. What else came with it is the settle's
(``services/renamer.py``), which the turn that ends the swap asks: that names
subtitles and says which one could not have its name. The episode has its file
in use meanwhile. A subtitle of no torrent, or of another one, stays where it
is, whatever it is called.

Past ``requested`` the show cannot be edited, merged or undone, so each step
there reads whether its files are still there and ends when they are not, when
qBittorrent went on refusing past a time limit, or at once when the downloader
cannot do the step at all (``_cannot``). Only a qBittorrent that does not
answer is waited for without end.

Every step reads what the cloud holds now and does only the difference, so
a step that crashed anywhere is run again from the stored step:

* ``requested``   nothing was touched yet. It waits while the show settles:
                  while the file in use is still to be put in place under the
                  official name (a subtitle left beside it does not count),
                  and while the release switched to is moving,
                  or in another folder the settle still moves it from. A file
                  in use the settle gave up on -> failed ``in_use_not_held``
                  (qBittorrent does not have it) or ``in_use_not_in_place``
                  (its name is taken, or it cannot be named). Then the other
                  release is in the Season folder -> staged (it waits while
                  that file is still downloading); else failed
                  ``unsupported``: no downloader downloads a release again.
                  The turn that leaves ``requested`` reads the show again and
                  goes on only when it is what the step checked. A release
                  switched to that is gone -> failed ``source_dead``. A swap
                  nobody asked for goes on only while the planner would still
                  ask for it (``_SwapSnapshot.wanted``).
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
                  ``name_taken``. A downloader that cannot show whether the
                  new file is on the disk (qBittorrent before 5.0) removes
                  nothing -> failed ``cannot_see_disk``. The old file's id and
                  the retire action are written first, then it is retired by
                  that id with that action; a rerun finds it gone (or finishes
                  the delete on that id) -> old_retired. A file in use gone from
                  the disk is retired as well while its torrent lists it: what
                  is left of that release goes with it. One qBittorrent does
                  not remove within ``RETIRED_SETTLE_TIMEOUT`` -> failed
                  ``retire_refused``.
* ``old_retired`` the staged file must still be there (else failed
                  ``source_lost``) and complete (else it waits, up to the time
                  limit); it is renamed to the official name. A look that
                  shows it there under that name changes the slot's active
                  member, records the placed file's id and marks its torrent
                  renamed in the same commit -> placed. Another file with that
                  name -> failed (``name_taken``). A name held only by the
                  retired file's own id is the listing catching up (PikPak
                  still lists a file for a moment after it moved it to the
                  recycle bin): the step lists again after
                  ``RETIRED_SETTLE_DELAYS``, then
                  waits for the next run, and fails ``name_taken`` only past
                  ``RETIRED_SETTLE_TIMEOUT`` after the retire. ``place_file``
                  answering CONFLICT waits only when the folder, listed
                  again, shows the retired file and nothing else under the
                  name; a name taken by anything the listing leaves out (a
                  folder, an entry with no id) fails at once. A rename
                  qBittorrent refuses past the time limit -> failed
                  ``downloader_error``.
* ``placed``      the video still there under the official name -> done, and
                  the settle is asked for the rest of its torrent; gone ->
                  failed ``source_lost``; under another name -> failed
                  ``downloader_error``.

A failure once ``staged`` recorded the file to retire keeps its id
(``retired_file_id``), so the page can say what became of it. While that file
is still there the version in use stays, and the settle puts it back under its
name. When it is gone, the episode has no file in use: the swap that fails
clears the slot's active member, and hands the release switched to to the
settle, which puts it in place once it can. With that release gone too
(``source_lost``) the next version downloaded is used.

A swap fails before it removes anything when ``SwitchRules`` says no switch
can run: ``rule_disabled`` when the rule of the release switched to, or of the
release it replaces, is disabled, else ``unsupported``. A torrent another
card has too is never removed (``retire_refused``). It is
cancelled before it removes anything when the slot is pinned to
another release (the user chose it after the swap was requested).
An automatic one is taken back (``WITHDRAWN``) before it removes anything when
the planner would not ask for it any more: its episode or show waits for the
owner's answer, the release is held, the setting is off. The turn that writes
a hold ends it already (``EpisodeVersionRepository.hold_members``, ``reseat``);
the planner asks again once nothing speaks against it. One the owner asked for,
a retry too, goes on. All of this is asked when a step starts, and again in the
turn that records the file to retire (``_stopped``), with the settings as they
are then.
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
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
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
    switches_by_itself,
)
from module.domain.models.episode_version import (
    FINISHED_SWAP_STEPS,
    GONE_FILE_STATES,
    WITHDRAWN,
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.torrent import RenameError, RenameStatus, Torrent
from module.domain.show_layout import same_folder
from module.domain.torrent_manifest import ManifestError
from module.domain.value_objects import (
    MEDIA_EXTENSIONS,
    TrackedTorrent,
)
from module.repositories.bangumi import BangumiRepository
from module.repositories.episode_version import (
    EpisodeVersionRepository,
    MarkedRelease,
    release_facts,
)
from module.repositories.torrent import TorrentRepository
from module.services.downloader.interface import (
    NOWHERE,
    DownloaderRefused,
    DownloaderUnsupported,
    FileIdentity,
    HeldTorrent,
    LibraryAway,
    Presence,
    PutIn,
    RenameOutcome,
    RetireOutcome,
)
from module.services.episode_slots import lose_release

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
    SAME_FILE = "same_file"
    """Another torrent may have written the file switched to as well."""
    RETIRE_REFUSED = "retire_refused"
    NAME_TAKEN = "name_taken"
    DOWNLOADER_ERROR = "downloader_error"
    CANNOT_SEE_DISK = "cannot_see_disk"
    """This downloader cannot show whether the release switched to is on the
    disk, so the file in use was kept."""
    UNSUPPORTED = "unsupported"
    RULE_DISABLED = "rule_disabled"


_NO_DOWNLOAD_AGAIN = "the downloader cannot download the release again"
_SAME_FILE = "another torrent in qBittorrent names this very file and may have written it"
_BLIND = "qBittorrent before 5.0 cannot show whether the new file is on the disk, so the file in use stays"
_WHY_BLOCKED = {
    SwitchBlock.RULE_DISABLED: (SwapError.RULE_DISABLED, "the rule is disabled"),
    SwitchBlock.OWN_FOLDER: (SwapError.UNSUPPORTED, "rule uses a custom path"),
    SwitchBlock.NAMING_METHOD: (SwapError.UNSUPPORTED, "the rename method gives files no name of their own"),
    SwitchBlock.RETIRE_ACTION: (
        SwapError.UNSUPPORTED, "the settings ask for the recycle bin and the downloader has none"),
}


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


def _in_place(torrent: Torrent) -> bool:
    """Its video is under its name; a subtitle beside it may not be."""
    return torrent.rename_status == RenameStatus.DONE or torrent.rename_error == RenameError.SUBTITLE.value


def _settles(torrent: Torrent) -> bool:
    """The settle still puts its file in place; it tries an error again."""
    return (torrent.bangumi_id is not None and not _in_place(torrent)
            and torrent.rename_status in (RenameStatus.PENDING, RenameStatus.ERROR))


def _not_in_place(torrent: Torrent) -> Optional[str]:
    """Why its file is not in place and nothing works on it any more."""
    if _in_place(torrent) or _settles(torrent):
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


def official_media_files(files: list[FileIdentity], official_name: str) -> list[FileIdentity]:
    """The media files named ``official_name`` plus an extension."""
    return [f for f in files if _is_media(f.name) and posixpath.splitext(f.name)[0] == official_name]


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
    wanted: bool
    """The owner asked for this switch, or the planner still would."""
    put_in: PutIn = field(default=NOWHERE, compare=False)
    """The folders named for each torrent of the show."""
    folder: Optional[str] = field(default=None, compare=False)
    """``season_folder`` as the downloader names it, once it was asked."""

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
        policy: Optional[VersionPolicy] = None,
        now: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.session = session
        # Every cloud call hands the change queue back while it runs; the
        # steps that call it hold the downloader lane (concurrency/mutation.py).
        self.downloader = yielding(downloader, session)
        self._policy = policy
        self.now = now
        self.sleep = sleep
        self.repo = EpisodeVersionRepository(session)

    @property
    def policy(self) -> VersionPolicy:
        """The settings now: the owner may change them while a swap runs."""
        return self._policy or version_policy(settings.bangumi_manage)

    @staticmethod
    def _ledger_owns_files() -> bool:
        from module.services.ledger_runtime import ledger_enabled

        return ledger_enabled(settings)

    async def reconcile_slots(self) -> list[int]:
        """Start a swap for each slot whose desired member is not active.
        Never with PikPak (the file ledger owns its files).

        Skips a slot with a swap in flight, and one whose last swap to the
        same member failed or was cancelled by the owner: that waits for the
        user's retry, so a dead source is not tried again every tick. Skips a
        slot where no switch can run (``SwitchRules``). One queue turn from
        the reads through the commit.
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
            target = self._planned(slot, members, slot.series_id in paused)
            if target is None or (
                last is not None
                and last.to_member_id == target.id
                and last.step in (SwapStep.FAILED, SwapStep.CANCELLED)
                and last.error_code != WITHDRAWN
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

    def _planned(self, slot: EpisodeSlot, members: list[SlotMember], paused: bool) -> Optional[SlotMember]:
        """The release the planner switches this slot to by itself, as the
        slot, its members and the settings are now."""
        facts = {member.id: release_facts(member) for member in members}
        view = SlotView.of(slot, facts, swap_in_flight=False, auto_paused=paused)
        found = switches_by_itself(view, [facts[m.id] for m in members if not m.file_gone], self.policy)
        return next((member for member in members if member.id == found), None)

    async def _wanted(self, swap: VersionSwap, slot: EpisodeSlot, target: SlotMember) -> bool:
        """The owner asked for this swap, or the planner still would. A
        version that came after its release replaces that in its turn. A swap
        that is past the point, or whose release is in use already or gone,
        ends as its step says."""
        if (swap.trigger != SwapTrigger.AUTO_UPGRADE or not _before_retire(swap)
                or target.id == slot.active_member_id or target.file_gone):
            return True
        members = await self.repo.members_of(slot.id)
        paused = await self.repo.series_has_multi_candidates(slot.series_id)
        until_then = [member for member in members if member.id <= target.id]
        return swap.from_member_id == slot.active_member_id and any(
            planned is not None and planned.id == target.id
            for planned in (self._planned(slot, among, paused) for among in (members, until_then)))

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
        """Run the step the swap is at; True when it got on, so that there is
        more to do or to look at now."""
        swap = await self.repo.get_swap(swap_id, fresh=True)
        if swap is None or swap.step in FINISHED_SWAP_STEPS:
            await self.session.commit()
            return False
        async with downloader_lane(), serialized(self.session):
            ctx = await self._load(swap_id)
            await self.session.commit()
            if ctx is None:
                return False
            if await self._stopped(ctx):
                return True
            handler = {
                SwapStep.REQUESTED: self._requested,
                SwapStep.FETCHING: self._fetching,
                SwapStep.STAGED: self._staged,
                SwapStep.OLD_RETIRED: self._old_retired,
                SwapStep.PLACED: self._placed,
            }[ctx.step]
            try:
                return await handler(await self._whole(ctx))
            except DownloaderUnsupported as e:
                await self.session.rollback()
                return await self._cannot(swap_id, str(e))
            except Exception as e:
                await self.session.rollback()
                logger.warning(f"[VersionSwap] Swap {swap_id} at {ctx.step.value} will retry: {e}")
                return False

    async def _whole(self, ctx: _SwapSnapshot) -> _SwapSnapshot:
        """The folders as the downloader names them: an older program wrote
        ``staged_path`` below a library the settings give relative."""
        staged, name = posixpath.split(ctx.staged_path or "")
        whole = await self.downloader.whole_folders({f for f in (ctx.season_folder, staged) if f})
        return replace(ctx, folder=whole.get(ctx.season_folder),
                       staged_path=f"{whole[staged]}/{name}" if staged else ctx.staged_path)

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
            to_name=to_torrent.name if to_torrent else "",
            season_folder=None if bangumi is None or bangumi.path_override else bangumi.save_path,
            season=bangumi.season if bangumi else 1,
            offset=(bangumi.offset or 0) if bangumi else 0,
            block=block,
            in_use_settles=in_use is not None and _settles(in_use),
            in_use_error=None if in_use is None else _not_in_place(in_use),
            to_settles=to_torrent is not None and _settles(to_torrent),
            wanted=await self._wanted(swap, slot, to_member),
            put_in=await TorrentRepository(self.session).put_in(slot.series_id),
        )

    async def _advance(self, ctx: _SwapSnapshot, new_step: SwapStep, **values) -> bool:
        moved = await self.repo.advance_swap(ctx.swap_id, ctx.step, new_step, **values)
        await self.session.commit()
        return moved

    async def _leave_before_retire(
        self, ctx: _SwapSnapshot, new_step: SwapStep, *, old_is_gone: bool = False, left: bool = False, **values
    ) -> Optional[bool]:
        """``_advance`` out of the steps where nothing is removed yet (to
        ``old_retired``, or recording the file ``staged`` retires), unless
        something stops the swap by now (``_stopped``): the step looked at
        the downloader since it began, and the owner may have decided
        meanwhile. ``old_is_gone``: the release it replaces has no file any
        more, ``left``: and its torrent stays. True once written, False when the swap moved meanwhile, None
        when it was stopped."""
        # The first write takes SQLite's write lock: from the look after it to
        # the commit nobody else decides anything.
        held = await self.repo.advance_swap(ctx.swap_id, ctx.step, ctx.step)
        now = await self._load(ctx.swap_id) if held else None
        if now is None:
            await self.session.commit()
            return False
        if await self._stopped(now):
            return None
        await self.repo.advance_swap(ctx.swap_id, ctx.step, new_step, **values)
        if old_is_gone:
            await self._has_no_file(ctx, MemberFileState.MISSING, left=left)
        await self.session.commit()
        return True

    async def _stopped(self, ctx: _SwapSnapshot) -> bool:
        """End a swap that removed nothing yet and must not any more; every
        file stays as it is. False when nothing speaks against it."""
        if not _before_retire(ctx):
            return False
        if ctx.block is not None:
            await self._fail(ctx, *_WHY_BLOCKED[ctx.block])
        elif ctx.pinned_member_id not in (None, ctx.to_member_id):
            logger.info(f"[VersionSwap] Swap {ctx.swap_id} cancelled: the slot is pinned to another version")
            await self._advance(ctx, SwapStep.CANCELLED)
        elif not ctx.wanted:
            logger.info(f"[VersionSwap] Swap {ctx.swap_id} taken back: the planner would not ask for it now")
            await self._advance(ctx, SwapStep.CANCELLED, error_code=WITHDRAWN,
                                error_detail="the switch is not asked for any more")
        else:
            return False
        return True

    async def _fail(self, ctx: _SwapSnapshot, code: str, detail: str) -> bool:
        """Mark a swap failed that removed nothing: the episode stays as it is."""
        logger.warning(f"[VersionSwap] Swap {ctx.swap_id} failed ({code}): {detail}")
        return await self._advance(
            ctx, SwapStep.FAILED, error_code=code, error_detail=detail[:500], retired_file_id=None, retired_action=None)

    async def _cannot(self, swap_id: int, detail: str) -> bool:
        """The downloader cannot do the step at all, however often it is
        tried: the swap ends here."""
        ctx = await self._load(swap_id)
        if ctx is None:
            await self.session.commit()
            return False
        if _before_retire(ctx):
            return await self._fail(ctx, SwapError.UNSUPPORTED, detail)
        return await self._end(ctx, SwapError.UNSUPPORTED, detail, None)

    async def _end(
        self, ctx: _SwapSnapshot, code: str, detail: str, files: Optional[list[FileIdentity]]
    ) -> bool:
        """Mark a swap failed whose files may have gone, the old one or the
        one switched to, and write in the same turn what the episode has left.
        ``files``: the Season folder as the step saw it; None when it could
        not look, and the settle finds out. A release switched to that is not
        in it is the reason, whatever else stopped the step."""
        placed = ctx.step == SwapStep.PLACED
        confirmed = ctx.retired_file_id is not None and (placed or ctx.step == SwapStep.OLD_RETIRED)
        kept = not confirmed and ctx.from_member_id is not None and (
            files is None or any(_is_old(ctx, f) for f in files)
            # The owner may have removed its torrent and kept the file.
            or _before_retire(ctx) and bool(official_media_files(files, ctx.official_name)))
        lost = ctx.source is None or (
            files is not None and _checked_file(ctx.source, ctx.source.folder, files) is None)
        if lost:
            code = SwapError.SOURCE_DEAD if kept else SwapError.SOURCE_LOST
            detail = f"{ctx.to_name} is no longer in the show's folder"
        logger.warning(f"[VersionSwap] Swap {ctx.swap_id} failed ({code}): {detail}")
        moved = await self.repo.advance_swap(
            ctx.swap_id, ctx.step, SwapStep.FAILED, error_code=code, error_detail=detail[:500])
        if not moved:
            await self.session.commit()
            return False
        if not kept and not placed and ctx.from_member_id is not None:
            await self._lose(ctx.from_member_id, ctx.from_torrent_id,
                             MemberFileState.MISSING if ctx.retired_file_id is None else MemberFileState.TRASHED)
        if lost:
            known = ctx.to_file_state in GONE_FILE_STATES
            await self._lose(ctx.to_member_id, ctx.to_torrent_id, ctx.to_file_state if known else MemberFileState.MISSING)
        elif placed or not kept:
            # In use is what the settle sees in its place.
            await self.repo.clear_active(ctx.slot_id)
            await self._ask_to_settle(ctx.to_torrent_id)
        if kept and (lost or not placed) and not _before_retire(ctx):
            # It may have another name by now.
            await self._ask_to_settle(ctx.from_torrent_id)
        await self.session.commit()
        return True

    async def _has_no_file(self, ctx: _SwapSnapshot, state: MemberFileState, *, left: bool) -> None:
        """The release this swap replaces has no file any more: nothing
        settles it, and nothing is said of a name it did not get. ``left``: its
        torrent stays with what else it has. It is another card's from now on
        when that one has it too or waits for it, else it goes with its card."""
        await self.repo.set_file_state(ctx.from_member_id, state)
        if ctx.from_torrent_id is None:
            return
        torrents = TorrentRepository(self.session)
        if left and await self._another_card_has(ctx):
            row = await torrents.get_by_id(ctx.from_torrent_id, fresh=True)
            await torrents.hand_over([row], {row.bangumi_id})
            left = False
        await (torrents.nothing_to_settle if left else torrents.put_away)([ctx.from_torrent_id])

    async def _lose(self, member_id: int, torrent_id: Optional[int], state: MemberFileState) -> None:
        """The episode goes on without this release, whose file the switch
        deleted (``TRASHED``) or did not find."""
        await lose_release(self.session, member_id, state)
        if torrent_id is not None:
            await TorrentRepository(self.session).nothing_to_settle([torrent_id])

    async def _ask_to_settle(self, torrent_id: Optional[int]) -> None:
        if torrent_id is not None:
            await TorrentRepository(self.session).clear_rename_conflict(torrent_id)

    def _expired(self, ctx: _SwapSnapshot) -> bool:
        deadline = ctx.deadline_at or (ctx.created_at + SWAP_FETCH_TIMEOUT)
        return self.now() > deadline

    async def _verify(self, ctx: _SwapSnapshot, file: FileIdentity, index: int) -> Optional[str]:
        """Why ``file``, the ``index``-th of its torrent, is not this slot's
        episode, or None. Only a release the user assigned to this episode
        (``manual_assign``) is checked as a media file only: the parser
        misread it, which is why they assigned it. Every other swap, "use
        this one" too, must read as this episode, by the name the release
        group gave this very file: AutoBangumi may have named it before, with
        another offset."""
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
        name = names[index]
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
        files = await self.downloader.list_folder(ctx.folder)
        # The torrent second: what it says decides, and is the later look.
        held = await self._held(ctx, ctx.to_hash)
        if ctx.to_file_state in GONE_FILE_STATES or held is None or _has_no_video(held):
            return await self._end(ctx, SwapError.SOURCE_DEAD, "it is gone", files)
        here = same_folder(held.folder, ctx.folder)
        if held.moving or (ctx.to_settles and not here):
            return False
        videos = {file.name: file for file in held.videos if "/" not in file.name}
        if not here or not videos:
            return await self._fail(ctx, SwapError.UNSUPPORTED, _NO_DOWNLOAD_AGAIN)
        owned = member_media(files, ctx.to_hash, ctx.to_cloud_file_id)
        if len(owned) > 1:
            return await self._fail(ctx, SwapError.UNSUPPORTED, "several videos of the release are in the folder")
        # None, or one of another name: it landed or was renamed between the looks.
        video = videos.get(owned[0].name) if owned else None
        if video is None or video.presence is Presence.GONE:
            return False
        if video.presence is Presence.COMING:
            if self._expired(ctx):
                return await self._fail(ctx, SwapError.TIMEOUT, "not downloaded within the time limit")
            return False
        [source] = owned
        if source.shared:
            return await self._fail(ctx, SwapError.SAME_FILE, _SAME_FILE)
        mismatch = await self._verify(ctx, source, video.index)
        if mismatch:
            return await self._fail(ctx, SwapError.VERIFY_MISMATCH, mismatch)
        return await self._stage_done(ctx, source)

    async def _held(self, ctx: _SwapSnapshot, info_hash: Optional[str]) -> Optional[HeldTorrent]:
        """The torrent of a release; None also when the downloader has it as
        the owner's own."""
        info_hash = (info_hash or "").lower()
        held = (await self.downloader.held([info_hash], ctx.put_in)).get(info_hash) if info_hash else None
        return held if held is not None and held.ours else None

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
        if ctx.folder is None or source is None:
            return await self._without_a_folder(ctx)
        files = await self.downloader.list_folder(ctx.folder)
        fail = self._fail if _before_retire(ctx) else partial(self._end, files=files)
        holders = _holders(ctx, source, files)
        current = _checked_file(source, ctx.folder, files)
        if current is None:
            return await self._end(ctx, SwapError.SOURCE_DEAD, f"{source.name} is gone after it was checked", files)
        if current.presence is Presence.COMING:
            if self._expired(ctx):
                return await fail(ctx, SwapError.TIMEOUT, f"{source.name} did not finish downloading again in time")
            return False
        if current.shared:
            return await fail(ctx, SwapError.SAME_FILE, _SAME_FILE)
        limit = self.now() + RETIRED_SETTLE_TIMEOUT
        if ctx.from_member_id is None:
            if holders:
                return await self._fail(
                    ctx, SwapError.NAME_TAKEN, f"{holders[0].name} already holds the official name"
                )
            return await self._leave_before_retire(ctx, SwapStep.OLD_RETIRED, deadline_at=limit) is not False
        blind = current.presence is Presence.UNSEEN
        if ctx.retired_file_id is None:
            if holders:
                if len(holders) > 1:
                    return await self._fail(
                        ctx, SwapError.RETIRE_REFUSED, "several files hold the official name"
                    )
                [target] = holders
                if not target.file_id:
                    return await self._fail(ctx, SwapError.RETIRE_REFUSED, "the file in use has no id")
                if not member_media([target], ctx.from_hash, ctx.from_cloud_file_id):
                    return await self._fail(
                        ctx, SwapError.RETIRE_REFUSED,
                        f"{target.name} is not the download of the release it replaces",
                    )
                if await self._another_card_has(ctx):
                    return await self._fail(
                        ctx, SwapError.RETIRE_REFUSED, f"another card has the torrent of {target.name} too")
                if blind:
                    return await self._fail(ctx, SwapError.CANNOT_SEE_DISK, _BLIND)
            else:
                gone, target, left = await self._old_without_a_file(ctx)
                if target is None or await self._another_card_has(ctx):
                    return await self._leave_before_retire(
                        ctx, SwapStep.OLD_RETIRED, old_is_gone=gone, left=left, deadline_at=limit) is not False
            action = self.policy.retire_action
            recording = {"retired_file_id": target.file_id, "retired_action": action, "deadline_at": limit}
            recorded = await self._leave_before_retire(ctx, SwapStep.STAGED, **recording)
            if not recorded:
                return recorded is None
            ctx = replace(ctx, **recording)
        else:
            action = ctx.retired_action or self.policy.retire_action
            target, left = next((f for f in holders if f.file_id == ctx.retired_file_id), None), False
            if blind and any(_is_old(ctx, f) for f in files):
                return await self._end(ctx, SwapError.CANNOT_SEE_DISK, _BLIND, files)
            if target is None:
                gone, target, left = await self._old_without_a_file(ctx)
                if not gone:
                    return await self._end(
                        ctx, SwapError.RETIRE_REFUSED, "the file in use is under another name now", files)
            if target is None:
                return await self._retired(ctx, left=left)
        try:
            outcome, _ = await self.downloader.retire_file(
                TrackedTorrent(hash=ctx.from_hash or "", save_path=ctx.folder),
                target,
                action,
                current,
            )
        except LibraryAway:
            raise
        except DownloaderRefused as e:
            if not self._expired(ctx):
                raise
            files = await self.downloader.list_folder(ctx.folder)
            return await self._end(ctx, SwapError.RETIRE_REFUSED, str(e), files)
        retired = outcome in (RetireOutcome.RETIRED, RetireOutcome.ALREADY_GONE)
        # Of a file that is gone only its torrent stays, which stops nothing.
        if retired or target.presence is Presence.GONE:
            return await self._retired(ctx, left=not retired)
        code = SwapError.UNSUPPORTED if outcome == RetireOutcome.UNSUPPORTED else SwapError.RETIRE_REFUSED
        # An answer to the first try says that nothing was touched.
        return await fail(ctx, code, f"retire_file answered {outcome.value}")

    async def _another_card_has(self, ctx: _SwapSnapshot) -> bool:
        """The replaced release is one download with another card's."""
        row = await self.session.get(Torrent, ctx.from_torrent_id) if ctx.from_torrent_id is not None else None
        return row is not None and row.hash is not None and bool(
            await TorrentRepository(self.session).get_hashes_owned_elsewhere([row.hash], {row.bangumi_id}))

    async def _old_without_a_file(self, ctx: _SwapSnapshot) -> tuple[bool, Optional[FileIdentity], bool]:
        """The folder shows no file of the replaced release under the official
        name. Whether its video is gone, the name its torrent still has for it
        there, and whether that torrent is there at all: it is retired by the
        name, since the torrent has other files, and would bring the video back
        over the new one."""
        held = await self._held(ctx, ctx.from_hash)
        if held is None:
            return True, None, False
        if not _has_no_video(held, ctx.official_name):
            return False, None, True
        video = held.videos[0]
        if len(held.videos) > 1 or "/" in video.name or not same_folder(held.folder, ctx.folder):
            return True, None, True
        return True, FileIdentity(ctx.folder, video.name, held.hash, video.size, held.hash, Presence.GONE), True

    async def _retired(self, ctx: _SwapSnapshot, *, left: bool) -> bool:
        moved = await self.repo.advance_swap(
            ctx.swap_id, SwapStep.STAGED, SwapStep.OLD_RETIRED, deadline_at=self.now() + RETIRED_SETTLE_TIMEOUT)
        if moved:
            await self._has_no_file(ctx, MemberFileState.TRASHED, left=left)
        await self.session.commit()
        return moved

    async def _without_a_folder(self, ctx: _SwapSnapshot) -> bool:
        """The release switched to has no card in the show's folder any more."""
        detail = "the release switched to has no rule with the show's folder any more"
        if _before_retire(ctx):
            return await self._fail(ctx, SwapError.UNSUPPORTED, detail)
        files = await self.downloader.list_folder(ctx.source.folder) if ctx.source is not None else []
        return await self._end(ctx, SwapError.UNSUPPORTED, detail, files)

    async def _old_retired(self, ctx: _SwapSnapshot) -> bool:
        source = ctx.source
        if source is None or ctx.folder is None:
            return await self._without_a_folder(ctx)
        official = f"{ctx.official_name}{posixpath.splitext(source.name)[1]}"
        for delay in (*RETIRED_SETTLE_DELAYS, None):
            files = await self.downloader.list_folder(ctx.folder)
            current = _checked_file(source, ctx.folder, files)
            if current is None or current.presence is Presence.COMING:
                return await self._not_whole(ctx, current, files)
            taken = _holders(ctx, source, files)
            stranger = next((f for f in taken if not _is_retired(ctx, f)), None)
            if stranger is not None:
                return await self._end(
                    ctx, SwapError.NAME_TAKEN, f"{stranger.name} holds the official name", files
                )
            if not taken:
                if current.name == official:
                    return await self._record_placed(ctx, source)
                outcome = await self.downloader.place_file(current, ctx.folder, official, ctx.put_in)
                if outcome == RenameOutcome.OK:
                    # The next run of the step looks whether it is there.
                    return True
                if outcome != RenameOutcome.CONFLICT:
                    if self._expired(ctx):
                        return await self._end(
                            ctx, SwapError.DOWNLOADER_ERROR,
                            f"{source.name} did not get the official name in time", files)
                    logger.warning(f"[VersionSwap] Swap {ctx.swap_id}: placing {source.name} failed, will retry")
                    return False
                files = await self.downloader.list_folder(ctx.folder)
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

    async def _not_whole(
        self, ctx: _SwapSnapshot, current: Optional[FileIdentity], files: list[FileIdentity]
    ) -> bool:
        """The old file went, and the new one is gone too, or downloads
        again: then it gets the rest of the time limit to."""
        if current is None:
            return await self._end(ctx, SwapError.SOURCE_LOST, f"{ctx.to_name} is gone", files)
        if self._expired(ctx):
            return await self._end(
                ctx, SwapError.TIMEOUT, f"{current.name} did not finish downloading again in time", files)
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
        """The new video is in place and in use, and a last look says that it
        still is. The turn that ends the swap hands its torrent back to the
        settle, which has the other files of it to finish."""
        source = ctx.source
        files = await self.downloader.list_folder(source.folder)
        current = _checked_file(source, source.folder, files)
        if current is None or current.presence is Presence.COMING:
            return await self._not_whole(ctx, current, files)
        if not official_media_files([current], ctx.official_name):
            return await self._end(
                ctx, SwapError.DOWNLOADER_ERROR, f"{current.name} does not have the official name any more", files)
        moved = await self.repo.advance_swap(ctx.swap_id, ctx.step, SwapStep.DONE)
        if moved:
            await self._ask_to_settle(ctx.to_torrent_id)
        await self.session.commit()
        return moved

    async def hand_over_legacy_names(self) -> bool:
        """A release in use whose file is still called ``<official>v2``, as it
        was named before official names dropped vN, is the settle's to name
        again, its subtitles with it. Nothing is renamed here.

        Only while no file holds the official name: two names side by side are
        a ``pre_existing`` question to the owner. False when a folder could
        not be looked at, and it has to be asked again."""
        if self._ledger_owns_files():
            return True
        by_folder: dict[str, list[MarkedRelease]] = defaultdict(list)
        for release in await self.repo.marked_in_use():
            by_folder[release.folder].append(release)
        await self.session.commit()
        finished = True
        for folder, releases in by_folder.items():
            try:
                files = await self.downloader.list_folder(folder)
            except Exception as e:
                logger.warning(f"[VersionSwap] Cannot look for old names in {folder} yet: {e}")
                finished = False
                continue
            old = [release.torrent_id for release in releases if _has_legacy_name(release, files)]
            if old:
                async with serialized(self.session):
                    await TorrentRepository(self.session).settle_again(old)
                    await self.session.commit()
        return finished


def _has_legacy_name(release: MarkedRelease, files: list[FileIdentity]) -> bool:
    legacy = re.compile(re.escape(release.official_name) + r"v\d+")
    return not official_media_files(files, release.official_name) and any(
        legacy.fullmatch(posixpath.splitext(file.name)[0])
        for file in member_media(files, release.info_hash, None))


def _checked_file(
    source: FileIdentity, season_folder: str, season_files: list[FileIdentity]
) -> Optional[FileIdentity]:
    """The release switched to where it was checked, when it is still a
    non-empty file in the Season folder; its ``presence`` says whether it is
    on disk whole or downloading again (a qBittorrent recheck)."""
    if not same_folder(source.folder, season_folder):
        return None
    return next(
        (
            f for f in season_files
            if (f.file_id == source.file_id and _is_media(f.name) if source.file_id else f.name == source.name)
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
        and not (same_folder(f.folder, source.folder) and f.name == source.name)
    ]


def _before_retire(swap: _SwapSnapshot | VersionSwap) -> bool:
    return swap.step in (SwapStep.REQUESTED, SwapStep.FETCHING) or (
        swap.step == SwapStep.STAGED and swap.retired_file_id is None
    )


def _is_retired(ctx: _SwapSnapshot, file: FileIdentity) -> bool:
    """The file is the one this swap retired, still listed: the listing has
    not caught up with the retire yet."""
    return ctx.retired_file_id is not None and file.file_id == ctx.retired_file_id


def _is_old(ctx: _SwapSnapshot, file: FileIdentity) -> bool:
    """The file is the video the swap replaces, under whatever name: what
    else came with it is no version of the episode. An older program set that
    video aside as ``<hash>.old``, without its extension."""
    if not _is_media(file.name) and file.name != f"{file.owner_hash}.old":
        return False
    return file.file_id is not None and file.file_id in (ctx.retired_file_id, ctx.from_cloud_file_id) or (
        ctx.from_hash is not None and file.owner_hash == ctx.from_hash.lower())


def _has_no_video(held: HeldTorrent, official_name: str = "") -> bool:
    """qBittorrent has the torrent, and its video is gone from the disk."""
    videos = held.videos_of(official_name)
    return bool(videos) and all(file.presence is Presence.GONE for file in videos)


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
