"""What the version center shows of each collection (pack,
``domain/collection.py``), read from the database alone.

A pack is one torrent with download attempts whose manifest holds videos of
two or more episodes of its rule. Each shows one ``status``:

* ``incomplete`` — fewer files arrived than the manifest promises and the
  newest attempt has a problem; ``mismatched`` — as many arrived, but they do
  not match the manifest. The owner keeps what plays or downloads it again.
* ``downloading`` — a download started again, or queued for it
  (``Pack.queued``), or one with a problem whose task still runs: nothing to
  decide.
* ``waiting`` — the newest attempt is complete and at least one episode that
  already has a video waits for the owner.
* ``unwanted`` — the owner does not want it (the torrent is excluded) and no
  file of it is in use: it can be downloaded again from here.

A pack with none of these is left to the episode views. ``services/ledger_center``
hides a pack's attempt and its waiting releases from those views, and
``services/pack_actions`` acts on them.

While an unfinished op holds a file or an episode of the pack (``Pack.ops``) no
answer decides about all of it, and only a replace of its other episodes is
offered.

Which answers a pack takes (``ANSWERS``), what is known of the video an episode
plays now (``Standing``) and which files no answer trashes (``PackFile.held``)
are decided here alone and sent in ``json``. The page counts files for its
confirmation; ``Pack.trashes`` decides which of the counted ones go.
"""

from __future__ import annotations

import posixpath
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.collection import (
    bind_choice,
    codec_label,
    guess_by_size,
    pack_videos,
)
from module.domain.editions import EditionKind, pick_official
from module.domain.episode_versions import episode_slot_key
from module.domain.file_classify import (
    AttemptFile,
    Episode,
    SeenFile,
    Special,
    attempt_classifier,
    counted,
    entries_of,
    named_episodes,
)
from module.domain.ledger_plan import subtitle_stem, video_stem
from module.domain.ledger_states import (
    AttemptState,
    FileKind,
    MemberDisposition,
    Placement,
)
from module.domain.media_types import file_kind
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import CloudFile, DownloadAttempt, ManifestEntry
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.domain.parser.analyser.bangumi_parser import BangumiParser
from module.domain.torrent_manifest import Manifest, ManifestFile
from module.repositories.batching import in_chunks
from module.repositories.ledger import LedgerRepository, ledger_file
from module.services.attempt_note import (
    InventoryNote,
    inbox_foreign,
    owner_manifest,
    refusal,
    still_running,
    unrecorded_own,
)
from module.services.legacy_binding import binding_views
from module.services.version_center import episode_label

_VIDEOS = (FileKind.VIDEO, FileKind.UNKNOWN)
_MEDIA = (*_VIDEOS, FileKind.SUBTITLE)
_LIBRARY = (Placement.OFFICIAL, Placement.SHELF)


class PackAction(str, Enum):
    DROP = "pack_drop"
    REPLACE = "pack_replace"
    REDOWNLOAD = "pack_redownload"


ANSWERS: dict[str, tuple[PackAction, ...]] = {
    "incomplete": (PackAction.DROP, PackAction.REDOWNLOAD),
    "mismatched": (PackAction.DROP, PackAction.REDOWNLOAD),
    "downloading": (),
    "waiting": (PackAction.DROP, PackAction.REPLACE),
    "unwanted": (PackAction.REDOWNLOAD,),
}
"""The answers a pack of each status takes."""


class Standing(str, Enum):
    """What is known of the video an episode plays now. Every promise that no
    episode is lost rests on ``found``.

    * ``none``: the ledger has no official video.
    * ``lost``: the ledger has one, but the last look found no video under its
      name; it may be deleted, renamed or moved. The pack's file of it may be
      the only one, so no answer trashes it.
    * ``unsure``: nobody looked, or the folder could not be read.
    """

    NONE = "none"
    LOST = "lost"
    UNSURE = "unsure"
    FOUND = "found"


_SAW_A_VIDEO = ("ambiguous", "blocked", "size_mismatch", "id_mismatch")
"""The ``bind_skip`` of a look that did find a video under the official name,
though not one to bind."""


@dataclass
class PackEpisode:
    """One episode of a pack."""

    key: str
    label: str
    number: float
    special: Optional[str]
    indexes: list[int]
    received: bool = False
    guessed: bool = False
    state: str = "none"
    """``waiting`` (its video is in the inbox for a decision), ``kept`` (the
    owner kept the other one), ``official``, ``shelf``, ``rejected`` or
    ``none`` (not arrived, or not tidied yet)."""
    slot: Optional[EpisodeSlot] = None
    member_id: Optional[int] = None
    """The pack's video a replace takes."""
    others: list[int] = field(default_factory=list)
    """Every other waiting or kept video of the pack in this episode."""
    current: Optional[dict[str, Any]] = None
    bind: Optional[dict[str, Any]] = None
    """The old version's file a replace binds first; none for a version of the pack itself."""
    bind_skip: Optional[str] = None
    """Why the last look at the Season folder found no file to bind for an
    unbound old version (``no_file``: no video under the official name)."""
    pack: dict[str, Any] = field(default_factory=dict)

    @property
    def standing(self) -> Standing:
        if self.current is None:
            return Standing.NONE
        if self.current["bound"] or self.bind_skip is None:
            return Standing.FOUND
        if self.bind_skip == "no_file":
            return Standing.LOST
        return Standing.FOUND if self.bind_skip in _SAW_A_VIDEO else Standing.UNSURE

    @property
    def replaceable(self) -> bool:
        """The pack still holds a video for it, waiting for a decision. One
        whose old video is not found has nothing to replace: its file is kept."""
        return (self.state in ("waiting", "kept") and self.member_id is not None
                and self.slot is not None and self.slot.op_id is None and self.standing is not Standing.LOST)

    def json(self) -> dict[str, Any]:
        return {
            "key": self.key, "label": self.label, "number": self.number, "special": self.special,
            "received": self.received, "guessed": self.guessed, "state": self.state,
            "slot_id": self.slot.id if self.slot else None,
            "slot_version": self.slot.version if self.slot else None,
            "busy": self.slot is not None and self.slot.op_id is not None,
            "member_id": self.member_id, "current": self.current, "bind": self.bind,
            "bind_skip": self.bind_skip, "standing": self.standing.value, "replaceable": self.replaceable,
            "pack": self.pack,
        }


@dataclass(frozen=True)
class PackFile:
    """One file of a pack in the inbox. The page counts those not ``held``,
    and nothing else, for the trash and sends back the ``file_id`` of each one
    its confirmation counted: ``services/pack_actions.py`` trashes no other."""

    attempt_id: int
    path: str
    size: Optional[int]
    file_id: Optional[str]
    """None where an older note holds the path alone: no file of ``Pack.inbox``."""
    slot_id: Optional[int] = None
    """The episode it is of; None for one no manifest entry tells."""
    member_id: Optional[int] = None
    """The waiting video; a subtitle that goes with one has none."""
    goes: bool = False
    """A replace of its episode takes it to the library."""
    spare: bool = False
    """A replace that leaves its episode out may trash it: the newest
    download brought it and the owner has not kept it."""
    held: bool = False
    """It may be of a ``lost`` episode (``Standing``), a subtitle included
    (``_held_entries``), or it is a video or subtitle no manifest entry names
    while the pack has such an entry: no answer trashes it, whatever the
    confirmation counted."""

    def json(self) -> dict[str, Any]:
        return {"id": self.file_id, "name": posixpath.basename(self.path), "size": self.size,
                "slot_id": self.slot_id, "goes": self.goes, "spare": self.spare}


@dataclass
class Pack:
    torrent: Torrent
    bangumi: Bangumi
    series: Series
    attempts: list[DownloadAttempt]
    status: str
    episodes: list[PackEpisode]
    received: int
    promised: int
    manifest: list[ManifestEntry]
    received_files: list[dict[str, Any]]
    inbox: list[PackFile]
    """Every file known in the inbox, of every download, the held ones too: an
    answer names one that a page read before it was held counted."""
    history: list[dict[str, Any]]
    ops: list[int] = field(default_factory=list)
    """The unfinished ops that hold a file of it, or an episode it has a
    version of."""

    @property
    def attempt(self) -> DownloadAttempt:
        """The newest attempt: what the page showed is checked against it."""
        return self.attempts[-1]

    @property
    def answers(self) -> list[PackAction]:
        """The answers it takes now: a replace, which answers episode by
        episode, only while one is replaceable; any other, which decides about
        the whole pack, only while no op holds some of it."""
        return [a for a in ANSWERS[self.status]
                if (any(e.replaceable for e in self.episodes) if a is PackAction.REPLACE else not self.ops)]

    @property
    def queued(self) -> bool:
        return _queued(self.torrent, self.attempt)

    def trashes(self, counted: Collection[str], picked: Optional[Collection[int]] = None) -> list[PackFile]:
        """The files an answer puts in the trash, of the ones its confirmation
        counted (cloud IDs): a drop every one, a replace of the episodes
        ``picked`` (slot IDs) only the ``spare`` ones of the others. A held one
        never goes."""
        return [f for f in self.inbox if f.file_id in counted and not f.held
                and (picked is None or (f.spare and f.slot_id not in picked))]

    def waiting_members(self) -> set[int]:
        """Every waiting or kept video of a waiting pack."""
        if self.status != "waiting":
            return set()
        return {m for e in self.episodes for m in (e.member_id, *e.others)
                if m is not None and e.state in ("waiting", "kept", "official")}

    def json(self) -> dict[str, Any]:
        note = InventoryNote.read(self.attempt.problem_detail)
        state = AttemptState(self.attempt.state)
        return {
            "torrent_id": self.torrent.id, "torrent_name": self.torrent.name,
            "bangumi_id": self.bangumi.id, "series_id": self.series.id, "season": self.bangumi.season,
            "title": self.series.canonical_title or self.bangumi.title,
            "status": self.status, "answers": [a.value for a in self.answers],
            "busy": bool(self.ops), "queued": self.queued,
            "attempt_id": self.attempt.id, "attempt_state": state.value,
            "group_name": BangumiParser().parse(self.torrent.name).group or self.bangumi.group_name,
            "codec": codec_label(self.torrent.name, *(e.rel_path for e in self.manifest)),
            "received": self.received, "promised": self.promised,
            "size": sum(e.size or 0 for e in self.manifest),
            "episodes": [e.json() for e in self.episodes],
            "received_files": self.received_files,
            "manifest": [{"path": e.rel_path, "size": e.size} for e in self.manifest],
            "inbox": [f.json() for f in self.inbox if not f.held],
            "held": [f.json() for f in self.inbox if f.held],
            "history": self.history, "hash": self.attempt.info_hash, "message": note.message,
            # Who sends a refused download again: the owner, or the next refresh.
            "refused": None if refusal(self.attempt) is None else "owner" if self.torrent.downloaded else "auto",
            "next_check_at": self.attempt.next_check_at.isoformat() if self.attempt.next_check_at else None,
            "can_recheck": state is AttemptState.INVENTORYING,
            "excluded_at": self.torrent.updated_at.isoformat()
            if self.status == "unwanted" and self.torrent.updated_at else None,
        }


async def _rows(session: AsyncSession, model, column, ids: Iterable[int]) -> list:
    found = []
    for chunk in in_chunks({i for i in ids if i is not None}):
        result = await session.execute(select(model).where(column.in_(chunk)).order_by(model.id)
                                       .execution_options(populate_existing=True))
        found.extend(result.scalars())
    return found


def _order(episode: Episode) -> tuple:
    if isinstance(episode, Special):
        return (1, episode.kind, float(episode.number))
    return (0, "", float(episode))


def _slot_key(episode: Episode, offset: int) -> Optional[str]:
    """None when the offset leaves no such episode."""
    number, kind = counted(episode, offset)
    return None if number is None else episode_slot_key(number, kind)


def _episodes(found: dict[int, Episode], offset: int) -> list[PackEpisode]:
    by_episode: dict[Episode, list[int]] = defaultdict(list)
    for index, episode in found.items():
        by_episode[episode].append(index)
    episodes = []
    for episode in sorted(by_episode, key=_order):
        number, kind = counted(episode, offset)
        if number is None:
            continue
        key = episode_slot_key(number, kind)
        episodes.append(PackEpisode(key, episode_label(key), int(number) if number.is_integer() else number,
                                    kind and kind.value, sorted(by_episode[episode])))
    return episodes


def _unmatched(note: InventoryNote) -> list[tuple[str, Optional[int]]]:
    """The video files of the attempt's folder that no manifest entry names."""
    return [(path, size) for path, size in note.foreign_files() if file_kind(posixpath.basename(path)) in _VIDEOS]


def torrent_manifest(info_hash: str, entries: Iterable[ManifestEntry], root_name: str = "") -> Manifest:
    """The hash's manifest from its rows."""
    return Manifest(info_hash, root_name, tuple(
        ManifestFile(e.file_index, e.rel_path, e.size, FileKind(e.kind)) for e in entries))


def torrent_entries(attempt: DownloadAttempt, files: Iterable[CloudFile],
                    own: Mapping[str, Optional[ManifestFile]], manifest: Optional[Manifest]) -> dict[str, int]:
    """By cloud file ID: the entry of the torrent's ``manifest`` each file of
    the attempt is, the recorded ``files`` and the unrecorded ones that are its
    ``own`` (``unrecorded_own``). The files of an attempt whose listing the
    owner confirmed number that listing instead
    (``InboxService.manifest_for_attempt``): what they are called tells the
    entry (``entries_of``), and one that names none is left out."""
    note = InventoryNote.read(attempt.problem_detail)
    confirmed, _ = owner_manifest(note, attempt.info_hash)
    if not confirmed:
        return ({f.file_id: f.manifest_index for f in files if f.manifest_index is not None}
                | {file_id: entry.index for file_id, entry in own.items() if entry is not None})
    if manifest is None:
        return {}
    seen = [SeenFile(f.source_rel_path, f.size, f.file_id) for f in files if f.source_rel_path]
    seen += [SeenFile(note.foreign_ids[i], (note.in_root or {}).get(i), i) for i in own]
    return {file_id: entry.index for file_id, entry in entries_of(manifest, attempt.info_hash, seen).items()}


def _recorded(files: list[CloudFile]) -> set[int]:
    return {f.manifest_index for f in files if f.manifest_index is not None and FileKind(f.kind) in _VIDEOS}


def _received(attempt: DownloadAttempt, files: list[CloudFile], promised: int) -> int:
    if AttemptState(attempt.state) is AttemptState.COMPLETE:
        return promised
    return min(promised, len(_recorded(files)) + len(_unmatched(InventoryNote.read(attempt.problem_detail))))


def _queued(torrent: Torrent, newest: DownloadAttempt) -> bool:
    """Waiting to be sent again after its ``newest`` download ended."""
    return (torrent.state != TorrentState.EXCLUDED and not torrent.downloaded
            and AttemptState(newest.state) in (AttemptState.ABANDONED, AttemptState.COMPLETE, AttemptState.LEGACY))


def _status(torrent: Torrent, attempts: list[DownloadAttempt], files: dict[int, list[CloudFile]],
            episodes: list[PackEpisode], received: int, promised: int) -> Optional[str]:
    newest = attempts[-1]
    if torrent.state == TorrentState.EXCLUDED:
        used = any(Placement(f.placement) in _LIBRARY for a in attempts for f in files[a.id])
        return None if used else "unwanted"
    if _queued(torrent, newest):
        return "downloading"
    state = AttemptState(newest.state)
    if state is AttemptState.ABANDONED:
        return None
    if state is AttemptState.SUBMITTING or still_running(newest):
        return "downloading" if len(attempts) > 1 or newest.problem is not None else None
    if state is AttemptState.COMPLETE:
        return "waiting" if newest.problem is None and any(e.state == "waiting" for e in episodes) else None
    if newest.problem is None:
        return None
    return "incomplete" if received < promised else "mismatched"


async def packs(session: AsyncSession) -> list[Pack]:
    """Every pack with a status to show, the newest torrent first."""
    hashes = list((await session.execute(
        select(ManifestEntry.info_hash).where(ManifestEntry.kind.in_(_VIDEOS))
        .group_by(ManifestEntry.info_hash).having(func.count() >= 2))).scalars())
    attempts: dict[int, list[DownloadAttempt]] = defaultdict(list)
    for chunk in in_chunks(hashes):
        result = await session.execute(
            select(DownloadAttempt)
            .where(DownloadAttempt.info_hash.in_(chunk), DownloadAttempt.torrent_id.is_not(None))
            .order_by(DownloadAttempt.id).execution_options(populate_existing=True))
        for row in result.scalars():
            attempts[row.torrent_id].append(row)
    if not attempts:
        return []
    torrents = {t.id: t for t in await _rows(session, Torrent, Torrent.id, attempts)}
    rules = {b.id: b for b in await _rows(session, Bangumi, Bangumi.id, (t.bangumi_id for t in torrents.values()))}
    series = {s.id: s for s in await _rows(session, Series, Series.id, (b.series_id for b in rules.values()))}
    manifests: dict[str, list[ManifestEntry]] = defaultdict(list)
    for chunk in in_chunks({a.info_hash for rows in attempts.values() for a in rows}):
        result = await session.execute(select(ManifestEntry).where(ManifestEntry.info_hash.in_(chunk))
                                       .order_by(ManifestEntry.info_hash, ManifestEntry.file_index))
        for entry in result.scalars():
            manifests[entry.info_hash].append(entry)

    found = []
    for torrent_id in sorted(attempts, reverse=True):
        torrent = torrents.get(torrent_id)
        if torrent is None:
            continue
        bangumi = rules.get(torrent.bangumi_id)
        if bangumi is None or bangumi.deleted or bangumi.series_id not in series:
            continue
        entries = manifests[attempts[torrent_id][-1].info_hash]
        videos = pack_videos([AttemptFile(e.file_index, e.rel_path, e.size, FileKind(e.kind)) for e in entries],
                             torrent.name, bangumi.season)
        if videos:
            found.append((torrent, bangumi, series[bangumi.series_id], entries, _episodes(videos, bangumi.offset or 0)))
    if not found:
        return []

    files: dict[int, list[CloudFile]] = defaultdict(list)
    attempt_ids = [a.id for torrent, *_ in found for a in attempts[torrent.id]]
    for row in await _rows(session, CloudFile, CloudFile.attempt_id, attempt_ids):
        files[row.attempt_id].append(row)
    slots = await _slots(session, {(s.id, b.season) for _, b, s, _, _ in found})
    members: dict[int, list[SlotMember]] = defaultdict(list)
    for m in await _rows(session, SlotMember, SlotMember.slot_id, (s.id for s in slots.values())):
        members[m.slot_id].append(m)
    member_files = {f.id: f for f in await _rows(
        session, CloudFile, CloudFile.id, (m.file_ref for rows in members.values() for m in rows))}
    member_torrents = {t.id: t for t in await _rows(
        session, Torrent, Torrent.id, (m.torrent_id for rows in members.values() for m in rows))}
    orphan_officials = {f.slot_id: f for f in await _official_files(session, [s.id for s in slots.values()])}
    actives = [(slot.id, active, member_files.get(active.file_ref) if active.file_ref else None)
               for slot in slots.values()
               if (active := next((m for m in members[slot.id] if m.id == slot.active_member_id), None)) is not None]
    bindings = await binding_views(session, actives)
    # Of the whole season: a pack lists no episode whose copies it cannot tell apart.
    lost_keys: dict[tuple[int, int], set[str]] = defaultdict(set)
    for (series_id, season, key), slot in slots.items():
        view = bindings.get(slot.id)
        if view is not None and bind_choice(view["audit"])[1] == "no_file":
            lost_keys[series_id, season].add(key)

    ops = await LedgerRepository(session).ops_by_torrent([torrent.id for torrent, *_ in found])
    packs_found = []
    for torrent, bangumi, show, entries, episodes in found:
        rows = attempts[torrent.id]
        videos = {e.file_index: e.size for e in entries if FileKind(e.kind) in _VIDEOS}
        newest = rows[-1]
        manifest = torrent_manifest(newest.info_hash, entries)
        # A download queued again has nothing yet; the one before is history.
        ended = _queued(torrent, newest) or AttemptState(newest.state) is AttemptState.ABANDONED
        known = {} if ended else torrent_entries(newest, files[newest.id], {}, manifest)
        recorded = {known[f.file_id] for f in files[newest.id] if f.file_id in known and FileKind(f.kind) in _VIDEOS}
        complete = not ended and AttemptState(newest.state) is AttemptState.COMPLETE
        unmatched = [] if ended else _unmatched(InventoryNote.read(newest.problem_detail))
        guessed = guess_by_size({i: s for i, s in videos.items() if i not in recorded},
                                [size for _, size in unmatched])
        sizes = {e.file_index: e for e in entries}
        for episode in episodes:
            episode.received = complete or any(i in recorded or i in guessed for i in episode.indexes)
            episode.guessed = not complete and not any(i in recorded for i in episode.indexes) and episode.received
            entry = max((sizes[i] for i in episode.indexes), key=lambda e: e.size or 0)
            episode.pack = {"codec": codec_label(torrent.name, posixpath.basename(entry.rel_path)),
                            "size": entry.size}
            episode.slot = slots.get((show.id, bangumi.season, episode.key))
            if episode.slot is not None:
                _fill_slot(episode, episode.slot, torrent, newest, members[episode.slot.id], member_files, member_torrents,
                           orphan_officials.get(episode.slot.id), bindings.get(episode.slot.id))
        count = 0 if ended else _received(newest, files[newest.id], len(videos))
        status = _status(torrent, rows, files, episodes, count, len(videos))
        if status is None:
            continue
        unfinished = any(AttemptState(a.state) is not AttemptState.COMPLETE for a in rows)
        by_entry = _slots_by_entry(episodes, entries, torrent.name, bangumi.season) if unfinished else {}
        held = _held_entries(entries, by_entry, episodes, torrent.name, bangumi.offset or 0,
                             lost_keys[show.id, bangumi.season]) if unfinished else frozenset()
        packs_found.append(Pack(
            torrent, bangumi, show, rows, status, episodes, count, len(videos), entries,
            [{"name": f.seen_name or posixpath.basename(f.source_rel_path or ""), "size": f.size}
             for f in ([] if ended else files[newest.id]) if FileKind(f.kind) in _VIDEOS]
            + [{"name": path, "size": size} for path, size in (() if complete else unmatched)],
            _inbox(rows, files, episodes, members, member_files, manifest, by_entry, held),
            [{"number": n, "attempt_id": a.id, "state": AttemptState(a.state).value,
              "sent_at": InventoryNote.read(a.problem_detail).sent_at
              or (a.created_at.isoformat() if a.created_at else None),
              "received": _received(a, files[a.id], len(videos)), "promised": len(videos),
              "refused": refusal(a, given_up=True) is not None}
             for n, a in enumerate(rows, start=1)],
            sorted(ops.get(torrent.id, ())),
        ))
    return packs_found


def seen_files(attempt: DownloadAttempt, files: Iterable[CloudFile]) -> list[PackFile]:
    """Every file of an unfinished download last known in the inbox and not on
    its way out of it: the ones the ledger recorded (``files``: the
    attempt's), then the ones an inventory saw and could not name."""
    found = [PackFile(attempt.id, f.source_rel_path or f.seen_name or "", f.size, f.file_id)
             for f in files if Placement(f.placement) is Placement.INBOX and f.op_id is None]
    found += [PackFile(attempt.id, path, size, file_id) for path, size, file_id in inbox_foreign(attempt)]
    return found


def _slots_by_entry(episodes: list[PackEpisode], entries: list[ManifestEntry], title: str,
                    season: Optional[int]) -> dict[int, int]:
    """The slot of each manifest entry that names an episode of the pack: a
    subtitle's is the one of its episode's videos."""
    slots = {i: e.slot.id for e in episodes if e.slot is not None for i in e.indexes}
    if all(FileKind(e.kind) is not FileKind.SUBTITLE for e in entries):
        return slots
    verdicts = attempt_classifier([AttemptFile(e.file_index, e.rel_path, e.size, FileKind(e.kind)) for e in entries],
                                  title, season=season)({}).verdicts
    by_episode = {v.episode: slots[v.file_ref] for v in verdicts if v.file_ref in slots}
    return slots | {v.file_ref: by_episode[v.episode] for v in verdicts
                    if v.kind is FileKind.SUBTITLE and v.episode in by_episode}


def _held_entries(entries: list[ManifestEntry], slots: dict[int, int], episodes: list[PackEpisode], title: str,
                  offset: int, lost: set[str]) -> frozenset[int]:
    """The manifest entries that may hold the only copy of an episode of
    ``lost`` (slot keys): the ones of its slot; a video or subtitle of no slot
    (two copies nothing tells apart, sources that disagree) when any source
    names it; then every subtitle no source names an episode for."""
    if not lost:
        return frozenset()
    lost_slots = {e.slot.id for e in episodes if e.slot is not None and e.key in lost}
    held, unnamed = set(), set()
    for e in entries:
        kind = FileKind(e.kind)
        if e.file_index in slots:
            if slots[e.file_index] in lost_slots:
                held.add(e.file_index)
        elif kind in _MEDIA:
            named = named_episodes(AttemptFile(e.file_index, e.rel_path, e.size, kind), title)
            if any(_slot_key(episode, offset) in lost for episode in named):
                held.add(e.file_index)
            elif not named and kind is FileKind.SUBTITLE:
                unnamed.add(e.file_index)
    return frozenset(held | unnamed if held else held)


def _inbox(attempts: list[DownloadAttempt], files: dict[int, list[CloudFile]], episodes: list[PackEpisode],
           members: dict[int, list[SlotMember]], member_files: dict[int, CloudFile],
           manifest: Manifest, slots: dict[int, int], held_entries: frozenset[int]) -> list[PackFile]:
    """The pack's files in the inbox, as far as the ledger knows: of an
    unfinished download every file it recorded there and the others that are
    its own (``unrecorded_own``); of a finished one each waiting or kept video,
    with the subtitles its reject takes (``LedgerOps.reject``); of neither one
    an op holds. ``slots``: the slot of each manifest entry;
    ``held_entries``: ``_held_entries``."""
    found: list[PackFile] = []
    for attempt in attempts:
        if AttemptState(attempt.state) is not AttemptState.COMPLETE:
            mine = files[attempt.id]
            own = unrecorded_own(attempt, mine, manifest)
            its = {f.file_id for f in mine} | own.keys()
            known = torrent_entries(attempt, mine, own, manifest)
            for f in seen_files(attempt, mine):
                index = known.get(f.file_id)
                if index is not None:
                    found.append(replace(f, slot_id=slots.get(index), held=index in held_entries))
                elif f.file_id in its:
                    found.append(replace(f, held=bool(held_entries)
                                         and file_kind(posixpath.basename(f.path)) in _MEDIA))
    newest = attempts[-1].id
    for episode in episodes:
        if episode.slot is None or episode.member_id is None:
            continue
        slot_id, wanted = episode.slot.id, (episode.member_id, *episode.others)
        cuts: dict[int, list[tuple[SlotMember, CloudFile]]] = defaultdict(list)
        for m in members[slot_id]:
            if m.id in wanted and member_files[m.file_ref].op_id is None:
                cuts[member_files[m.file_ref].attempt_id].append((m, member_files[m.file_ref]))
        for attempt_id, videos in cuts.items():
            taken = any(m.id == episode.member_id for m, _ in videos)
            spare = {m.id: attempt_id == newest and m.kept_current_at is None for m, _ in videos}
            held = episode.standing is Standing.LOST
            found += [PackFile(attempt_id, f.source_rel_path, f.size, f.file_id, slot_id, m.id, taken, spare[m.id],
                               held) for m, f in videos]
            for sub in files[attempt_id]:
                if (sub.slot_id != slot_id or FileKind(sub.kind) is not FileKind.SUBTITLE
                        or Placement(sub.placement) is not Placement.INBOX or sub.op_id is not None):
                    continue
                stem = subtitle_stem(ledger_file(sub).name)
                named = [m.id for m, f in videos if video_stem(ledger_file(f).name) == stem]
                # One named after no cut goes to the trash with the last of them.
                found.append(PackFile(attempt_id, sub.source_rel_path, sub.size, sub.file_id, slot_id, None,
                                      taken and bool(named), all(spare[i] for i in named or spare), held))
    return found


def leaving(slot: EpisodeSlot, file: CloudFile) -> bool:
    """Whether the waiting release ``file`` is decided already and on its way
    to the trash: an op holds it that does not change its episode."""
    return file.op_id is not None and file.op_id != slot.op_id


async def _slots(session: AsyncSession, seasons: set[tuple[int, int]]) -> dict[tuple[int, int, str], EpisodeSlot]:
    slots = {}
    for series_id, season in seasons:
        result = await session.execute(
            select(EpisodeSlot).where(EpisodeSlot.series_id == series_id, EpisodeSlot.season == season)
            .execution_options(populate_existing=True))
        for slot in result.scalars():
            slots[(series_id, season, slot.episode_key)] = slot
    return slots


async def _official_files(session: AsyncSession, slot_ids: list[int]) -> list[CloudFile]:
    found = []
    for chunk in in_chunks(slot_ids):
        result = await session.execute(select(CloudFile).where(
            CloudFile.slot_id.in_(chunk), CloudFile.kind == FileKind.VIDEO, CloudFile.placement == Placement.OFFICIAL))
        found.extend(result.scalars())
    return found


def _fill_slot(episode: PackEpisode, slot: EpisodeSlot, torrent: Torrent, newest: DownloadAttempt,
               members: list[SlotMember],
               files: dict[int, CloudFile], torrents: dict[int, Torrent], official: Optional[CloudFile],
               binding: Optional[dict]) -> None:
    """The pack's videos and what plays now, in the episode's slot."""
    active = next((m for m in members if m.id == slot.active_member_id), None)

    def where(m: SlotMember) -> Optional[Placement]:
        row = files.get(m.file_ref)
        return Placement(row.placement) if row is not None else None

    mine = [m for m in members if m.torrent_id == torrent.id and m.file_ref in files
            and FileKind(files[m.file_ref].kind) in _VIDEOS]
    open_ = [m for m in mine if where(m) is Placement.INBOX and m.id != slot.active_member_id
             and MemberDisposition(m.disposition) is MemberDisposition.AWAITING_OWNER
             and not leaving(slot, files[m.file_ref])]
    waiting = [m for m in open_ if m.kept_current_at is None]
    pool = [m for m in waiting if files[m.file_ref].attempt_id == newest.id] or waiting or open_
    if pool:
        best = pick_official([(m.id, m.edition_kind or EditionKind.OTHER, m.file_size) for m in pool])
        episode.member_id = best
        episode.pack["size"] = next(files[m.file_ref].size for m in pool if m.id == best)
        episode.others = [m.id for m in open_ if m.id != best]
    if active in mine and where(active) is Placement.OFFICIAL:
        episode.state = "official"
    elif waiting:
        episode.state = "waiting"
    elif open_:
        episode.state = "kept"
    elif any(where(m) is Placement.SHELF for m in mine):
        episode.state = "shelf"
    elif any(MemberDisposition(m.disposition) is MemberDisposition.REJECTED for m in mine):
        episode.state = "rejected"
    if active is None:
        if official is not None:
            episode.current = _current(official.seen_name, official.size, None, False, True)
        return
    row = files.get(active.file_ref)
    playing = row is not None and where(active) is Placement.OFFICIAL
    release = torrents.get(active.torrent_id)
    name = row.seen_name if playing else None
    episode.current = _current(name, row.size if playing else active.file_size,
                               codec_label(release.name if release else None, name), release is torrent,
                               binding is None, group=active.group_key)
    if binding is not None:
        choice, episode.bind_skip = bind_choice(binding["audit"])
        if choice is not None and release is not torrent:
            episode.bind = {"member_id": binding["member_id"], "file_id": choice["file_id"],
                            "name": choice["name"], "size": choice["size"],
                            "fingerprint": binding["audit"]["fingerprint"]}


def _current(name: Optional[str], size: Optional[int], codec: Optional[str], from_pack: bool, bound: bool,
             group: Optional[str] = None) -> dict[str, Any]:
    return {"name": name, "size": size, "codec": codec or codec_label(name), "from_pack": from_pack,
            "bound": bound, "group": group}
