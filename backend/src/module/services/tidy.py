"""The first tidy of a complete download attempt: its ledger files to their
episodes' Season folders, by a PLACE op.

It reads only the ledger, never a Season folder for its sources: the files
of a ``complete`` attempt still ``inbox`` with no op and no slot yet, with
the path, size, MIME type and kind the inventory recorded (an extensionless
``video/*`` file gets its extension from the MIME type, 令和 EP11/12). A
file is read under the path of its manifest entry
(``InboxService.manifest_for_attempt``); an attempt whose manifest cannot
be read, or a file whose entry it lacks, is not tidied. An attempt with no
video left to place is done.

1. ``classify_attempt`` gives each video and subtitle its episode only when
   the file name, every folder above it (the manifest's root folder too)
   and the torrent title agree, on the bangumi's season. Any disagreement,
   a video no source places, an extension still unknown or no video leaves
   the whole attempt in the inbox with its problem (``ambiguous_episode``,
   ``no_extension``, ``no_media``) for the owner; nothing is guessed.
   A special (``SP01``) gets its own slot and name (``Show SP 01``), never a
   regular episode's; the rule's offset moves regular episodes only.
2. Each episode gets its slot (the rule's offset applied). An episode that
   already holds an official video (an active member, an official ledger
   file, a legacy one with no file ID included) or whose official name is
   another slot's is never overwritten here: its files stay in the inbox,
   bound to the slot (``cloud_file.slot_id``), each video with a member
   ``disposition='awaiting_owner'`` bound to its file, for the version
   center to replace, switch or reject. One exception (the owner's
   decision 2): a single video of an episode whose official video has a
   ledger file (never one the owner bound from before the ledger,
   ``origin='owner_confirmed'``) and no version on the shelf, that the version rules call an
   upgrade of it (same group and line, a newer version mark: ``v2``,
   ``ledger_upgrade``), replaces it by itself right after, by the same safe
   REPLACE the owner's button runs (``LedgerOps.replace``, ``auto``); the
   old video goes to ``.versions/``. An episode another op is
   changing (a release before it stopped for the owner, ``needs_owner``)
   waits for the next pass with its files in the inbox; the attempt's
   other episodes are placed meanwhile, and its torrent is not done while
   a video of it waits. When such an episode's official video is from before
   the ledger and unbound, its Season folder is then read once for the
   owner (``LegacyBinding.audit_arrivals``, read-only).
3. The other episodes get one PLACE (``ledger_plan.plan_place``): per
   episode one video takes the official name (uncensored first), the
   release's other videos go to ``.versions/<official> - <label><ext>``,
   each with its own member; the official video's subtitles follow, never
   required. The slots, the op, its members and its official names are
   written in one turn, then ``LedgerExecutor.run`` moves the files.

That turn first reads the attempt and its rule again, as the tidy does
before it makes a folder: when anything of them is not what the plan was
made from (the owner edited the title, season, year or offset, the torrent
went to another card), nothing is written and the next pass starts over.
The op keeps its Season folder's path, which the executor reads again before
a file goes in and before it counts there.

A file is tidied only while it is still under its attempt's inbox folder:
the owner may move the download's folder, with its files, out of the inbox
(their own parent IDs do not change), or the attempt's numbered folder
``<inbox>/a/<id>`` itself. Before the op is opened, out of the queue, the
attempt's folder is read up to ``<inbox>/a`` (``inbox.folder_place``) and
each file up its parent chain (``CloudDrive.is_under``); a file that left,
every file when the folder left ``<inbox>/a``, is let go of
(``placement='gone'``, ``moved_elsewhere``) and never moved, and a place a
read cannot tell waits for the next pass.

A Season folder outside the library (``downloader.path``) is never tidied
into.
"""

from __future__ import annotations

import logging
import posixpath
from collections import Counter
from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, serialized
from module.domain.collection import pack_videos
from module.domain.editions import EditionKind
from module.domain.episode_naming import rename_path
from module.domain.episode_versions import (
    EpisodeKey,
    ReleaseFacts,
    VersionPolicy,
    episode_slot_key,
    ledger_upgrade,
    release_group_key,
    release_shape,
)
from module.domain.file_classify import (
    AttemptFile,
    Classification,
    Episode,
    EpisodeVerdict,
    Special,
    attempt_classifier,
)
from module.domain.inbox_paths import clean_cloud_path
from module.domain.ledger_plan import (
    LedgerFile,
    OpPlan,
    Refused,
    SlotTarget,
    is_multi_version,
    plan_place,
)
from module.domain.ledger_states import (
    AttemptProblem,
    AttemptState,
    CloudOrigin,
    FileKind,
    MemberBinding,
    MemberDisposition,
    OpState,
    OpTrigger,
    Placement,
    Seen,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.ledger import (
    CloudFile,
    DownloadAttempt,
    LedgerOp,
    OfficialTarget,
)
from module.domain.models.torrent import Torrent
from module.domain.op_kinds import folders_text
from module.domain.value_objects import EpisodeFile, EpisodeType, folder_contains
from module.repositories.bangumi import BangumiRepository
from module.repositories.episode_version import EpisodeVersionRepository, release_facts
from module.repositories.ledger import LedgerRepository, ledger_file
from module.services.attempt_note import InventoryNote
from module.services.downloader.cloud_drive import CloudDrive, DriveError
from module.services.episode_slots import release_facts_of
from module.services.inbox import (
    IN_INBOX,
    PLACE_UNKNOWN,
    InboxService,
    folder_place,
)
from module.services.ledger_executor import (
    LedgerExecutor,
    OpRefused,
    Reservation,
    stem_key,
)
from module.services.ledger_ops import VERSIONS_FOLDER, Decision, LedgerOps
from module.services.legacy_binding import LegacyBinding
from module.services.relocate import relocating_series

logger = logging.getLogger(__name__)
TIDY_PROBLEMS: frozenset[AttemptProblem] = frozenset(
    {AttemptProblem.AMBIGUOUS_EPISODE, AttemptProblem.NO_EXTENSION, AttemptProblem.NO_MEDIA}
)
"""Problems the tidy writes on a complete attempt: it waits for the owner."""


@dataclass(frozen=True)
class _Context:
    attempt_id: int
    torrent_id: int
    torrent_title: str
    bangumi_id: int
    title: str
    season: int
    offset: int
    series_id: int
    save_path: str
    files: tuple[LedgerFile, ...]
    rel_paths: dict[int, str]
    manifest_indexes: dict[int, Optional[int]]
    positions: dict[int, tuple[Optional[str], Optional[str]]]
    file_ids: dict[int, str]
    inbox_folder_id: Optional[str]
    assigned_episode: Optional[float] = None
    held: frozenset[int] = frozenset()


@dataclass
class TidyResult:
    """What one tidy of an attempt did: the op it opened, the slots whose
    new files wait for the owner, or the problem it left the attempt with."""

    op_id: Optional[int] = None
    waiting_slots: list[int] = field(default_factory=list)
    problem: Optional[AttemptProblem] = None
    upgrades: list[tuple[int, int]] = field(default_factory=list)
    """``(slot_id, member_id)`` of each waiting release that replaces the
    official video by itself (decision 2)."""
    op_state: Optional[OpState] = None
    """Where the op stood once this tidy ran it (``committed``, or
    ``needs_owner`` when it stopped for the owner)."""
    upgraded: dict[int, "Decision"] = field(default_factory=dict)
    """What each automatic upgrade of ``upgrades`` did, by slot."""


def official_stem(title: str, season: int, episode: float, episode_type: Optional[EpisodeType] = None) -> str:
    """``<title> S01E06``: the name an episode's files take, as the renamer's
    ``advance`` method names it (``<title> SP 01`` for a special)."""
    name = rename_path(
        EpisodeFile(media_path="x.mkv", title=title, season=season, episode=episode, suffix=".mkv",
                    episode_type=episode_type),
        title, "advance",
    )
    return name[: -len(".mkv")]


def _classifier(files: list[AttemptFile], context: "_Context"):
    return attempt_classifier(files, context.torrent_title, season=context.season,
                              assigned_episode=context.assigned_episode)


def _order(episode: Episode) -> tuple:
    if isinstance(episode, Special):
        return (1, episode.kind, float(episode.number))
    return (0, "", float(episode))


class TidyService:
    """Tidies the complete attempts of one drive's account."""

    def __init__(
        self,
        session: AsyncSession,
        drive: CloudDrive,
        *,
        library_path: str,
        inbox: Optional[str] = None,
        executor: Optional[LedgerExecutor] = None,
        policy: Optional[VersionPolicy] = None,
    ):
        self.session = session
        self.drive = drive
        self.repo = LedgerRepository(session)
        self.library = clean_cloud_path(library_path)
        self.inbox_service = InboxService(session, drive, library_path=library_path, inbox=inbox)
        self.executor = executor or LedgerExecutor(session, drive, library_path=library_path, inbox=inbox)
        self.ops = LedgerOps(session, drive, library_path=library_path, inbox=inbox, executor=self.executor)
        self.legacy = LegacyBinding(session, drive, library_path=library_path, ops=self.ops)
        self.ops.legacy = self.legacy
        self.ops.retidy = self.tidy
        self._policy = policy

    @property
    def policy(self) -> VersionPolicy:
        if self._policy is None:
            from module.conf import settings
            from module.services.version_swap import version_policy

            return version_policy(settings.bangumi_manage)
        return self._policy

    @asynccontextmanager
    async def _turn(self) -> AsyncIterator[None]:
        async with serialized(self.session):
            try:
                yield
            except BaseException:
                await self.session.rollback()
                raise
            await self.session.commit()

    async def run_once(self) -> None:
        """Tidy every complete attempt of this account that still has files
        to place and no problem waiting for the owner."""
        async with self._turn():
            attempts = [a.id for a in await self.repo.attempts_in([AttemptState.COMPLETE],
                                                                   account_key=self.drive.account_key)
                        if a.problem is None or AttemptProblem(a.problem) not in TIDY_PROBLEMS]
        for attempt_id in attempts:
            try:
                await self.tidy(attempt_id)
            except DriveError as e:
                logger.warning("[tidy] attempt %s waits: %s", attempt_id, e)

    async def tidy(self, attempt_id: int, *, chosen: Optional[Mapping[int, int]] = None,
                   held: Collection[int] = ()) -> Optional[TidyResult]:
        """Tidy one complete attempt; None when it has nothing to tidy now.
        ``chosen``: the official video the owner picked for a slot (slot id to
        ledger file id, ``LedgerOps.place``) instead of the uncensored-first
        pick. ``held``: files of the attempt still waiting for the owner in a
        slot that ``LedgerOps.place`` hands back; they stay bound and waiting
        until the turn that opens their PLACE (``_release``), so a read of the
        cloud that cannot tell leaves them waiting as they were."""
        async with self._turn():
            context = await self._read(attempt_id, frozenset(held))
        if context is None:
            return None
        if not folder_contains(self.library, clean_cloud_path(context.save_path)):
            logger.warning("[tidy] attempt %s: %s is outside the library %s; left in the inbox",
                           attempt_id, context.save_path, self.library)
            return None
        context = await self._still_in_inbox(context)
        if context is None:
            return None
        manifest = await self.inbox_service.manifest_for_attempt(attempt_id)
        entries = {} if manifest is None else {e.index: e.rel_path for e in manifest.files}
        paths = {ref: entries.get(index) for ref, index in context.manifest_indexes.items()}
        if any(path is None for path in paths.values()):
            logger.warning("[tidy] attempt %s: its manifest does not name every file; left in the inbox", attempt_id)
            return None
        files = [AttemptFile(f.id, paths[f.id], f.size, f.kind) for f in context.files]
        # A collection's videos never replace an episode by themselves.
        collection = bool(pack_videos([AttemptFile(e.index, e.rel_path, e.size, e.kind) for e in manifest.files],
                                      context.torrent_title, context.season))
        classify = _classifier(files, context)
        episodes = classify({})
        if episodes.problem is not None:
            return await self._problem(context, episodes)
        numbers = sorted({v.episode for v in episodes.verdicts if v.episode is not None}, key=_order)
        if any(not isinstance(n, Special) and n + context.offset <= 0 for n in numbers):
            return await self._problem(context, episodes, AttemptProblem.AMBIGUOUS_EPISODE,
                                       f"the rule's offset {context.offset} puts an episode at or below 0")
        async with downloader_lane():
            async with self._turn():
                if await self._read(attempt_id, context.held) != context:
                    return None
            season_id = await self.drive.ensure_folder(clean_cloud_path(context.save_path))
            versions_id, shelf_taken = await self._versions(context, episodes)
            async with self._turn():
                if await self._read(attempt_id, context.held) != context:
                    return None
                classification = classify(await self._slots(context, numbers))
                result = await self._open(context, classification, season_id, versions_id, shelf_taken,
                                          chosen, collection=collection)
            if result.op_id is not None:
                result.op_state = await self.executor.run(result.op_id)
            for slot_id, member_id in result.upgrades:
                decision = await self.ops.replace(slot_id, member_id, None, trigger=OpTrigger.AUTO,
                                                  classification=classification)
                result.upgraded[slot_id] = decision
                logger.info("[tidy] attempt %s: slot %s upgrades by itself: %s %s", attempt_id, slot_id,
                            decision.result.value, decision.code or "")
        if result.waiting_slots:
            await self.legacy.audit_arrivals(result.waiting_slots)
        return result

    async def _read(self, attempt_id: int, held: frozenset[int] = frozenset()) -> Optional[_Context]:
        attempt = await self.session.get(DownloadAttempt, attempt_id, populate_existing=True)
        if (attempt is None or attempt.account_key != self.drive.account_key
                or AttemptState(attempt.state) is not AttemptState.COMPLETE or attempt.torrent_id is None):
            return None
        rows = [f for f in await self.repo.files_of_attempt(attempt_id)
                if Placement(f.placement) is Placement.INBOX and f.op_id is None
                and (f.slot_id is None or f.id in held)]
        if not any(FileKind(f.kind) in (FileKind.VIDEO, FileKind.UNKNOWN) for f in rows):
            return None
        torrent = await self.session.get(Torrent, attempt.torrent_id, populate_existing=True)
        if torrent is None or torrent.bangumi_id is None:
            return None
        bangumi = await BangumiRepository(self.session).get_by_id(torrent.bangumi_id, fresh=True)
        if bangumi is None or bangumi.series_id is None:
            return None
        if bangumi.series_id in await relocating_series(self.session):
            return None
        return _Context(
            attempt_id=attempt_id, torrent_id=torrent.id, torrent_title=torrent.name or "",
            bangumi_id=bangumi.id, title=bangumi.title, season=bangumi.season, offset=bangumi.offset or 0,
            series_id=bangumi.series_id, save_path=bangumi.save_path,
            files=tuple(LedgerFile(f.id, FileKind(f.kind), Placement(f.placement),
                                   posixpath.basename(f.source_rel_path) or (f.seen_name or ""),
                                   attempt_id=f.attempt_id, mime_type=f.mime_type, size=f.size) for f in rows),
            rel_paths={f.id: f.source_rel_path or (f.seen_name or "") for f in rows},
            manifest_indexes={f.id: f.manifest_index for f in rows},
            positions={f.id: (f.seen_parent_id, f.seen_name) for f in rows},
            file_ids={f.id: f.file_id for f in rows},
            inbox_folder_id=attempt.inbox_folder_id,
            assigned_episode=InventoryNote.read(attempt.problem_detail).assigned(),
            held=held,
        )

    async def _still_in_inbox(self, context: _Context) -> Optional[_Context]:
        """Out of the queue: the attempt's inbox folder read up to
        ``<inbox>/a``, then each file up its parent chain to that folder.
        Files that left it, every file when the owner moved the folder
        itself out of ``<inbox>/a``, are let go of (``placement='gone'``),
        then the attempt is read again; None when a read cannot tell, or
        nothing is left to tidy."""
        if context.inbox_folder_id is None:
            return None
        place = await folder_place(self.drive, self.inbox_service.inbox, context.inbox_folder_id)
        if place == PLACE_UNKNOWN:
            return None
        left: list[tuple[int, Seen, Optional[str], Optional[str]]] = []
        for ref, file_id in context.file_ids.items():
            found = await self.drive.stat(file_id)
            if found.seen is Seen.NOT_VISIBLE:
                return None
            if found.seen is not Seen.LIVE or found.entry is None:
                continue
            if place == IN_INBOX and found.entry.parent_id == context.inbox_folder_id:
                continue
            under = False if place != IN_INBOX else await self.drive.is_under(file_id, context.inbox_folder_id)
            if under is None:
                return None
            if under is False:
                parent, name = found.position
                left.append((ref, found.seen, parent, name))
        if not left:
            return context
        async with self._turn():
            for ref, seen, parent, name in left:
                if await self.repo.release_inbox_file(ref, seen, parent_id=parent, name=name):
                    logger.warning("[tidy] attempt %s: file %s moved_elsewhere: it left the inbox folder (now in "
                                   "%s as %r); never tidied", context.attempt_id, ref, parent, name)
            return await self._read(context.attempt_id, context.held)

    async def _problem(self, context: _Context, classification: Classification,
                       problem: Optional[AttemptProblem] = None, message: Optional[str] = None) -> TidyResult:
        """Leave the attempt in the inbox with its problem, keeping its note
        (the owner's confirmed manifest lives there)."""
        problem = problem or classification.problem
        if message is None:
            conflicts = [f"file {v.file_ref}: {v.conflict}" for v in classification.verdicts if v.conflict]
            message = "; ".join(conflicts) or problem.value
        async with self._turn():
            attempt = await self.session.get(DownloadAttempt, context.attempt_id, populate_existing=True)
            if attempt is not None and AttemptState(attempt.state) is AttemptState.COMPLETE:
                note = InventoryNote.read(attempt.problem_detail)
                note.left_to_owner(message)
                await self.repo.set_attempt_problem(context.attempt_id, problem, note.text(), None)
        logger.info("[tidy] attempt %s waits for the owner: %s (%s)", context.attempt_id, problem.value, message)
        return TidyResult(problem=problem)

    async def _slots(self, context: _Context, numbers: list[Episode]) -> dict:
        """Each episode number of the attempt to its slot (made when
        missing); offset applied to regular episodes."""
        versions = EpisodeVersionRepository(self.session)
        slots = {}
        for number in numbers:
            if isinstance(number, Special):
                episode, kind = number.number, EpisodeType(number.kind)
            else:
                episode, kind = number + context.offset, None
            key = EpisodeKey(context.series_id, context.season, episode_slot_key(episode, kind))
            slot, _ = await versions.get_or_create_slot(
                key, official_stem(context.title, context.season, episode, kind))
            slots[number] = slot.id
        return slots

    async def _versions(self, context: _Context, episodes: Classification) -> tuple[str, frozenset[str]]:
        """The ``.versions/`` folder and the names in it, when an episode of
        the attempt has more than one video; else no folder."""
        videos = Counter(v.episode for v in episodes.verdicts if v.kind is FileKind.VIDEO)
        if max(videos.values()) < 2:
            return "", frozenset()
        folder = await self.drive.ensure_folder(f"{clean_cloud_path(context.save_path)}/{VERSIONS_FOLDER}")
        listing = await self.drive.children(folder)
        if not listing.exhaustive:
            raise DriveError(f"{folder} is not listed in full")
        return folder, frozenset(entry.name for _, entry in listing.entries)

    async def _open(self, context: _Context, classification: Classification, season_id: str,
                    versions_id: str, shelf_taken: frozenset[str],
                    chosen: Optional[Mapping[int, int]] = None, *, collection: bool = False) -> TidyResult:
        """Inside the turn that made the slots: what each episode is now, the
        waiting files' members, then the PLACE op with its members and names."""
        by_slot: dict[int, list[EpisodeVerdict]] = {}
        for v in classification.verdicts:
            if v.slot_id is not None:
                by_slot.setdefault(v.slot_id, []).append(v)
        result = TidyResult()
        targets: dict[int, SlotTarget] = {}
        reservations: list[Reservation] = []
        for slot_id in sorted(by_slot):
            if not any(v.kind is FileKind.VIDEO for v in by_slot[slot_id]):
                continue
            slot = await self.session.get_one(EpisodeSlot, slot_id, populate_existing=True)
            if slot.op_id is not None:
                logger.info("[tidy] attempt %s: op %s is changing slot %s; its files wait for the next pass",
                            context.attempt_id, slot.op_id, slot_id)
                continue
            name = slot.official_name
            if await self._occupied(slot, season_id, name):
                if any(v.file_ref in context.held for v in by_slot[slot_id]):
                    result.waiting_slots.append(slot_id)
                    continue
                await self._wait_for_owner(context, slot_id, by_slot[slot_id])
                result.waiting_slots.append(slot_id)
                upgrade = None if collection else await self._upgrade_of(context, slot, classification)
                if upgrade is not None:
                    result.upgrades.append((slot_id, upgrade))
                continue
            targets[slot_id] = SlotTarget(slot_id, name, season_id, versions_id or "", shelf_taken)
            reservations.append(Reservation(season_id, name, slot_id))
        if not targets:
            return result
        handed = {v.file_ref for slot_id in targets for v in by_slot[slot_id]}
        plan = plan_place(context.attempt_id, classification, [f for f in context.files if f.id in handed], targets,
                          chosen=chosen)
        if isinstance(plan, Refused):
            logger.warning("[tidy] attempt %s: no PLACE (%s %s)", context.attempt_id, plan.reason, plan.detail)
            return result
        if any(s.to_parent == "" for s in plan.steps):
            raise DriveError(f"attempt {context.attempt_id}: a step needs a .versions folder that was not made")

        season_path = clean_cloud_path(context.save_path)
        folders = {season_id: season_path}
        if versions_id:
            folders[versions_id] = f"{season_path}/{VERSIONS_FOLDER}"

        async def members(_repo: LedgerRepository, op_id: int) -> bool:
            await self._members(context, plan, classification)
            await self.session.execute(
                update(LedgerOp).where(LedgerOp.id == op_id).values(season_scope=folders_text(folders))
                .execution_options(synchronize_session=False))
            return True

        try:
            await self._release(context)
            result.op_id = await self.executor.open_op_in_turn(
                plan, positions=context.positions, reservations=reservations, prepare=members)
        except OpRefused as refused:
            logger.info("[tidy] attempt %s: %s; next pass", context.attempt_id, refused)
            raise _Retry from refused
        logger.info("[tidy] attempt %s: op %s places %d files in %d episodes", context.attempt_id, result.op_id,
                    len(plan.steps), len(targets))
        return result

    async def _occupied(self, slot: EpisodeSlot, season_id: str, name: str) -> bool:
        """Whether the episode already holds an official video, or its name
        in this Season folder is another slot's."""
        if slot.active_member_id is not None:
            return True
        official = await self.session.scalar(
            select(CloudFile.id).where(CloudFile.slot_id == slot.id, CloudFile.placement == Placement.OFFICIAL,
                                       CloudFile.kind == FileKind.VIDEO)
        )
        if official is not None:
            return True
        held = await self.session.get(OfficialTarget, (self.drive.account_key, season_id, stem_key(name)))
        return held is not None and held.slot_id != slot.id

    async def _upgrade_of(self, context: _Context, slot: EpisodeSlot,
                          classification: Classification) -> Optional[int]:
        """Inside the turn, the release's files just left waiting: the member
        that replaces the official video by itself, when the release brings
        one video of the episode (no other cut, no extra), the episode keeps
        no version on the shelf, its official video is a ledger file no op
        holds, and the version rules call the release an upgrade of it
        (``ledger_upgrade``). None otherwise: the owner decides."""
        videos = classification.videos_of(slot.id)
        if len(videos) != 1 or videos[0].extra or videos[0].conflict or slot.active_member_id is None:
            return None
        active = await self.session.get(SlotMember, slot.active_member_id, populate_existing=True)
        if active is None or active.file_ref is None:
            return None
        official = await self.session.get(CloudFile, active.file_ref, populate_existing=True)
        if (official is None or official.account_key != self.drive.account_key
                or CloudOrigin(official.origin) is CloudOrigin.OWNER_CONFIRMED
                or Placement(official.placement) is not Placement.OFFICIAL
                or official.slot_id != slot.id or official.op_id is not None):
            return None
        kept = await self.repo.files(
            (await self.session.execute(select(CloudFile.id).where(
                CloudFile.slot_id == slot.id, CloudFile.kind == FileKind.VIDEO,
                CloudFile.placement.in_([Placement.OFFICIAL, Placement.SHELF])))).scalars().all())
        if is_multi_version([ledger_file(f) for f in kept]):
            return None
        member = await self.session.scalar(select(SlotMember).where(SlotMember.file_ref == videos[0].file_ref))
        if member is None or not ledger_upgrade(release_facts(member), release_facts(active), self.policy):
            return None
        return member.id

    async def _release(self, context: _Context) -> None:
        """Inside the turn that opens the PLACE: the held files' waiting
        members go and the files leave their slot, so the PLACE binds them
        as the tidy does any new file. An exception later in the turn rolls
        this back with the op."""
        if not context.held:
            return
        refs = sorted(context.held)
        waiting = (await self.session.scalars(select(SlotMember.id).where(
            SlotMember.file_ref.in_(refs),
            SlotMember.disposition == MemberDisposition.AWAITING_OWNER))).all()
        await EpisodeVersionRepository(self.session).delete_members(list(waiting))
        await self.session.execute(
            update(CloudFile).where(CloudFile.id.in_(refs), CloudFile.op_id.is_(None),
                                    CloudFile.placement == Placement.INBOX)
            .values(slot_id=None).execution_options(synchronize_session=False))

    async def _wait_for_owner(self, context: _Context, slot_id: int, verdicts: list[EpisodeVerdict]) -> None:
        """The episode holds an official video: its new files stay in the
        inbox bound to the slot, each video with an ``awaiting_owner``
        member, for the owner to decide (U5)."""
        for v in verdicts:
            if not await self.repo.note_waiting_slot(v.file_ref, slot_id):
                raise DriveError(f"file {v.file_ref} changed while it was tidied")
            if v.kind is FileKind.VIDEO:
                await self._member(context, slot_id, v, MemberDisposition.AWAITING_OWNER)
        logger.info("[tidy] attempt %s: slot %s already holds an official video; %d new files wait for the owner",
                    context.attempt_id, slot_id, len(verdicts))

    async def _members(self, context: _Context, plan: OpPlan, classification: Classification) -> None:
        verdicts = {v.file_ref: v for v in classification.verdicts}
        for step in plan.steps:
            v = verdicts.get(step.file_ref)
            if v is not None and v.kind is FileKind.VIDEO and step.target_slot_id is not None:
                await self._member(context, step.target_slot_id, v, MemberDisposition.KEPT)

    async def _member(self, context: _Context, slot_id: int, v: EpisodeVerdict,
                      disposition: MemberDisposition) -> None:
        """The slot's member of one video of the attempt, bound to its
        ledger file (made once; a rerun finds it). A member of the same
        torrent and path bound to another file, or to none (made before the
        ledger), is never rebound: this file gets its own member, its path
        marked with the attempt (``<path> #<attempt id>``)."""
        existing = await self.session.scalar(select(SlotMember).where(SlotMember.file_ref == v.file_ref))
        if existing is not None:
            return
        f = next(f for f in context.files if f.id == v.file_ref)
        facts = await self._facts(context, f)
        path = context.rel_paths[f.id]
        taken = await self.session.scalar(select(SlotMember.id).where(
            SlotMember.slot_id == slot_id, SlotMember.torrent_id == context.torrent_id, SlotMember.file_path == path))
        if taken is not None:
            path = f"{path} #{context.attempt_id}"
        member, created = await EpisodeVersionRepository(self.session).add_member(
            slot_id, context.torrent_id, path, facts, MemberFileState.PENDING)
        if not created:
            raise DriveError(f"slot {slot_id} already has a member {path!r} of torrent {context.torrent_id}")
        member.file_ref = f.id
        member.binding = MemberBinding.VERIFIED
        member.edition_kind = EditionKind(v.edition) if v.edition is not None else None
        member.edition_label = v.label
        member.disposition = disposition
        await self.session.flush()

    async def _facts(self, context: _Context, f: LedgerFile) -> ReleaseFacts:
        """What the names say of the release: from the torrent title, or
        the file name for a batch; else the rule alone."""
        torrent = await self.session.get(Torrent, context.torrent_id)
        bangumi = await self.session.get(Bangumi, context.bangumi_id)
        for name in (torrent.name, f.name):
            facts = release_facts_of(torrent, bangumi, f.name, f.size, torrent_name=name)
            if facts is not None:
                return facts
        return ReleaseFacts(
            member_id=0, group_key=release_group_key(torrent.mikan_subgroup_id, None, bangumi.group_name, bangumi.id),
            title_key=context.title, episode_token=None, shape=release_shape(None, None), release_version=1,
            version_marked=False, first_seen_at=torrent.created_at, file_size=f.size,
        )


class _Retry(DriveError):
    """A slot, file or name was taken between the read and the op: the
    next pass reads again."""
