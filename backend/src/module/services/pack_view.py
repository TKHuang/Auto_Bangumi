"""What the version center shows of each collection (pack,
``domain/collection.py``), read from the database alone.

A pack is one torrent with download attempts whose manifest holds videos of
two or more episodes of its rule. Each shows one ``status``:

* ``incomplete`` — fewer files arrived than the manifest promises and the
  newest attempt has a problem; ``mismatched`` — as many arrived, but they do
  not match the manifest. The owner keeps what plays or downloads it again.
* ``downloading`` — a download started again (or one with a problem whose
  task still runs): nothing to decide.
* ``waiting`` — the newest attempt is complete and at least one episode that
  already has a video waits for the owner.
* ``unwanted`` — the owner does not want it (the torrent is excluded) and no
  file of it is in use: it can be downloaded again from here.

A pack with none of these is left to the episode views. ``services/ledger_center``
hides a pack's attempt and its waiting releases from those views, and
``services/pack_actions`` acts on them.
"""

from __future__ import annotations

import posixpath
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.collection import (
    bind_choice,
    codec_label,
    guess_by_size,
    hash_named,
    pack_videos,
)
from module.domain.editions import EditionKind, pick_official
from module.domain.episode_versions import episode_slot_key
from module.domain.file_classify import AttemptFile, Episode, Special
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
from module.domain.value_objects import EpisodeType
from module.repositories.batching import in_chunks
from module.services.inbox import NOT_SENT, InventoryNote
from module.services.legacy_binding import binding_views
from module.services.version_center import episode_label

_VIDEOS = (FileKind.VIDEO, FileKind.UNKNOWN)
_LIBRARY = (Placement.OFFICIAL, Placement.SHELF)
TASK_STILL_RUNS = "the task still runs"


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
    """The old version's file a replace binds first; ``bind_skip``: why none."""
    bind_skip: Optional[str] = None
    pack: dict[str, Any] = field(default_factory=dict)

    def json(self) -> dict[str, Any]:
        return {
            "key": self.key, "label": self.label, "number": self.number, "special": self.special,
            "received": self.received, "guessed": self.guessed, "state": self.state,
            "slot_id": self.slot.id if self.slot else None,
            "slot_version": self.slot.version if self.slot else None,
            "busy": self.slot is not None and self.slot.op_id is not None,
            "member_id": self.member_id, "current": self.current, "bind": self.bind,
            "bind_skip": self.bind_skip, "pack": self.pack,
        }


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
    inbox_files: int
    inbox_size: int
    history: list[dict[str, Any]]

    @property
    def attempt(self) -> DownloadAttempt:
        """The newest attempt: what the page showed is checked against it."""
        return self.attempts[-1]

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
            "status": self.status, "attempt_id": self.attempt.id, "attempt_state": state.value,
            "group_name": BangumiParser().parse(self.torrent.name).group or self.bangumi.group_name,
            "codec": codec_label(self.torrent.name, *(e.rel_path for e in self.manifest)),
            "received": self.received, "promised": self.promised,
            "size": sum(e.size or 0 for e in self.manifest),
            "episodes": [e.json() for e in self.episodes],
            "received_files": self.received_files,
            "manifest": [{"path": e.rel_path, "size": e.size} for e in self.manifest],
            "inbox": {"files": self.inbox_files, "size": self.inbox_size},
            "history": self.history, "hash": self.attempt.info_hash, "message": note.message,
            # Who sends a refused download again: the owner, or the next refresh.
            "refused": None if not _refused(self.attempt) else "owner" if self.torrent.downloaded else "auto",
            "next_check_at": self.attempt.next_check_at.isoformat() if self.attempt.next_check_at else None,
            "can_recheck": state is AttemptState.INVENTORYING,
            "excluded_at": self.torrent.updated_at.isoformat()
            if self.status == "unwanted" and self.torrent.updated_at else None,
        }


async def _rows(session: AsyncSession, model, column, ids: Iterable[int]) -> list:
    found = []
    for chunk in in_chunks({i for i in ids if i is not None}):
        result = await session.execute(select(model).where(column.in_(chunk)).order_by(model.id))
        found.extend(result.scalars())
    return found


def _refused(attempt: DownloadAttempt, *, given_up: bool = False) -> bool:
    """Whether PikPak refused to take the download, so no task was made;
    ``given_up``: also one abandoned since."""
    states = (AttemptState.FAILED, AttemptState.ABANDONED) if given_up else (AttemptState.FAILED,)
    return AttemptState(attempt.state) in states and InventoryNote.read(attempt.problem_detail).submit == NOT_SENT


def _order(episode: Episode) -> tuple:
    if isinstance(episode, Special):
        return (1, episode.kind, float(episode.number))
    return (0, "", float(episode))


def _episodes(found: dict[int, Episode], offset: int) -> list[PackEpisode]:
    by_episode: dict[Episode, list[int]] = defaultdict(list)
    for index, episode in found.items():
        by_episode[episode].append(index)
    episodes = []
    for episode in sorted(by_episode, key=_order):
        special = episode.kind if isinstance(episode, Special) else None
        number = float(episode.number if isinstance(episode, Special) else episode + offset)
        if number <= 0:
            continue
        key = episode_slot_key(number, EpisodeType(special) if special else None)
        episodes.append(PackEpisode(key, episode_label(key), int(number) if number.is_integer() else number,
                                    special, sorted(by_episode[episode])))
    return episodes


def _unmatched(note: InventoryNote) -> list[tuple[str, Optional[int]]]:
    """The video files of the attempt's folder that no manifest entry names."""
    return [(path, note.foreign_sizes.get(path)) for path in note.foreign
            if file_kind(posixpath.basename(path)) in _VIDEOS]


def _recorded(files: list[CloudFile]) -> set[int]:
    return {f.manifest_index for f in files if f.manifest_index is not None and FileKind(f.kind) in _VIDEOS}


def _received(attempt: DownloadAttempt, files: list[CloudFile], promised: int) -> int:
    if AttemptState(attempt.state) is AttemptState.COMPLETE:
        return promised
    return min(promised, len(_recorded(files)) + len(_unmatched(InventoryNote.read(attempt.problem_detail))))


def _status(torrent: Torrent, attempts: list[DownloadAttempt], files: dict[int, list[CloudFile]],
            episodes: list[PackEpisode], received: int, promised: int) -> Optional[str]:
    newest = attempts[-1]
    if torrent.state == TorrentState.EXCLUDED:
        used = any(Placement(f.placement) in _LIBRARY for a in attempts for f in files[a.id])
        return None if used else "unwanted"
    state = AttemptState(newest.state)
    note = InventoryNote.read(newest.problem_detail)
    if state is AttemptState.ABANDONED:
        return None if torrent.downloaded else "downloading"
    running = state in (AttemptState.DOWNLOADING, AttemptState.INVENTORYING) and (
        newest.problem is None or bool(note.downloading) or note.message.startswith(TASK_STILL_RUNS))
    if state is AttemptState.SUBMITTING or running:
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
            .order_by(DownloadAttempt.id))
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

    packs_found = []
    for torrent, bangumi, show, entries, episodes in found:
        rows = attempts[torrent.id]
        videos = {e.file_index: e.size for e in entries if FileKind(e.kind) in _VIDEOS}
        newest = rows[-1]
        # A download queued again has nothing yet; the one given up is history.
        queued = AttemptState(newest.state) is AttemptState.ABANDONED
        recorded = set() if queued else _recorded(files[newest.id])
        complete = AttemptState(newest.state) is AttemptState.COMPLETE
        unmatched = [] if queued else _unmatched(InventoryNote.read(newest.problem_detail))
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
                _fill_slot(episode, episode.slot, torrent, members[episode.slot.id], member_files, member_torrents,
                           orphan_officials.get(episode.slot.id), bindings.get(episode.slot.id))
        count = 0 if queued else _received(newest, files[newest.id], len(videos))
        status = _status(torrent, rows, files, episodes, count, len(videos))
        if status is None:
            continue
        inbox_files, inbox_size = _inbox(rows, files, [e.size for e in entries])
        packs_found.append(Pack(
            torrent, bangumi, show, rows, status, episodes, count, len(videos), entries,
            [{"name": f.seen_name or posixpath.basename(f.source_rel_path or ""), "size": f.size}
             for f in ([] if queued else files[newest.id]) if FileKind(f.kind) in _VIDEOS]
            + [{"name": path, "size": size} for path, size in (() if complete else unmatched)],
            inbox_files, inbox_size,
            [{"number": n, "attempt_id": a.id, "state": AttemptState(a.state).value,
              "sent_at": InventoryNote.read(a.problem_detail).sent_at
              or (a.created_at.isoformat() if a.created_at else None),
              "received": _received(a, files[a.id], len(videos)), "promised": len(videos),
              "refused": _refused(a, given_up=True)}
             for n, a in enumerate(rows, start=1)],
        ))
    return packs_found


def _inbox(attempts: list[DownloadAttempt], files: dict[int, list[CloudFile]],
           sizes: list[int]) -> tuple[int, int]:
    """The files a drop with the trash would put there, as far as the ledger
    knows, how many and their bytes: of a finished download the videos it
    recorded in the inbox; of an unfinished one every file it recorded there,
    and the ones PikPak named by the info-hash that a manifest size proves
    (``sizes``) and no drop has trashed or found gone."""
    found: list[Optional[int]] = []
    for attempt in attempts:
        done = AttemptState(attempt.state) is AttemptState.COMPLETE
        found += [f.size for f in files[attempt.id]
                  if Placement(f.placement) is Placement.INBOX and (not done or FileKind(f.kind) in _VIDEOS)]
        if not done:
            note = InventoryNote.read(attempt.problem_detail)
            left = set(note.left_inbox)
            found += [size for path, size in _unmatched(note) if path not in left
                      and hash_named(posixpath.basename(path), size, attempt.info_hash, sizes)]
    return len(found), sum(size or 0 for size in found)


async def _slots(session: AsyncSession, seasons: set[tuple[int, int]]) -> dict[tuple[int, int, str], EpisodeSlot]:
    slots = {}
    for series_id, season in seasons:
        result = await session.execute(
            select(EpisodeSlot).where(EpisodeSlot.series_id == series_id, EpisodeSlot.season == season))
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


def _fill_slot(episode: PackEpisode, slot: EpisodeSlot, torrent: Torrent, members: list[SlotMember],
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
             and MemberDisposition(m.disposition) is MemberDisposition.AWAITING_OWNER]
    waiting = [m for m in open_ if m.kept_current_at is None]
    pool = waiting or open_
    if pool:
        best = pick_official([(m.id, m.edition_kind or EditionKind.OTHER, m.file_size) for m in pool])
        episode.member_id = best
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
    if binding is not None and release is not torrent:
        choice, skip = bind_choice(binding["audit"])
        episode.bind_skip = skip
        if choice is not None:
            episode.bind = {"member_id": binding["member_id"], "file_id": choice["file_id"],
                            "name": choice["name"], "size": choice["size"],
                            "fingerprint": binding["audit"]["fingerprint"]}


def _current(name: Optional[str], size: Optional[int], codec: Optional[str], from_pack: bool, bound: bool,
             group: Optional[str] = None) -> dict[str, Any]:
    return {"name": name, "size": size, "codec": codec or codec_label(name), "from_pack": from_pack,
            "bound": bound, "group": group}
