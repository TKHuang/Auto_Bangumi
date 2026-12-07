"""The season scope of an old video the owner bound (``SeasonScope`` in
``domain/legacy_binding.py``): what the confirm approved, read back from the
database, and the folder chain a cloud read gives. The confirm and every op
that would touch the video after it judge them with ``out_of_scope``.

The scope is the audit the confirm bound from (``legacy_bind_candidate``,
``confirmed``): its account, Season folder ID and path. The rules of the
video's season must still name that path alone, and the folder the video is
in, read up its parent chain by IDs, must be that folder at that path (its
``.versions/`` for a video on the shelf). A media-library ancestor or the
direct parent's ID alone is never enough: a Season folder renamed or moved
whole keeps its ID.
"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from module.domain.inbox_paths import clean_cloud_path
from module.domain.ledger_states import AuditState, Seen
from module.domain.legacy_binding import Audit, FolderChain, SeasonScope
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import CloudFile, LegacyBindCandidate
from module.domain.value_objects import folder_below
from module.services.downloader.cloud_drive import CloudDrive, FileStat
from module.services.inbox import DRIVE_ROOT_IDS

CHAIN_DEPTH = 32


async def folder_chain(drive: CloudDrive, folder_id: Optional[str]) -> Optional[FolderChain]:
    """Out of the queue: ``folder_id`` read up its parent chain by IDs to the
    drive's root. None when a link is not visible or the chain is deeper
    than ``CHAIN_DEPTH``; ``broken`` at the first link read trashed, gone or
    not a folder."""
    links: list[tuple[str, str]] = []
    current = folder_id
    for _ in range(CHAIN_DEPTH):
        if current in DRIVE_ROOT_IDS:
            return FolderChain(tuple(reversed(links)))
        found = await drive.stat(current)
        if found.seen is Seen.NOT_VISIBLE:
            return None
        if found.seen is not Seen.LIVE or found.entry is None or not found.entry.is_folder:
            return FolderChain(tuple(reversed(links)), broken=True)
        links.append((current, found.entry.name))
        current = found.entry.parent_id
    return None


async def chain_of_file(drive: CloudDrive, file_id: str, found: Optional[FileStat] = None) -> Optional[FolderChain]:
    """Out of the queue: the folder the file is in now (``found``, else read
    by its ID), read up its parent chain. None when the file or a link is
    not visible; ``broken`` when the file reads trashed or gone."""
    found = found if found is not None else await drive.stat(file_id)
    if found.seen is Seen.NOT_VISIBLE:
        return None
    if found.seen is not Seen.LIVE or found.entry is None or found.entry.file_id != file_id:
        return FolderChain(broken=True)
    return await folder_chain(drive, found.entry.parent_id)


async def season_rule_paths(session: AsyncSession, series_id: int, season: int, library: str) -> set[str]:
    """The Season folder paths (``save_path``) inside the library of the
    rules of a series and season."""
    rules = (await session.execute(
        select(Bangumi).options(joinedload(Bangumi.series, innerjoin=True))
        .where(Bangumi.series_id == series_id, Bangumi.deleted.is_(False)))).scalars()
    paths = {clean_cloud_path(rule.save_path) for rule in rules
             if rule.series is not None and rule.season == season}
    return {path for path in paths if folder_below(library, path)}


async def approved_scope(session: AsyncSession, file_ref: int,
                         library: str) -> tuple[Optional[SeasonScope], frozenset[str]]:
    """Inside a turn: the scope the owner's confirm bound the ledger file
    ``file_ref`` in, and the Season folder paths the rules of its slot's
    season name now. No scope when no single confirmed audit of a member
    bound to the file names one, or the file is no longer in that member's
    slot."""
    rows = (await session.execute(
        select(LegacyBindCandidate.evidence_note, SlotMember.slot_id)
        .join(SlotMember, SlotMember.id == LegacyBindCandidate.slot_member_id)
        .where(SlotMember.file_ref == file_ref, LegacyBindCandidate.audit_state == AuditState.CONFIRMED))).all()
    if len(rows) != 1:
        return None, frozenset()
    note, slot_id = rows[0]
    audit = Audit.read(note)
    file = await session.get(CloudFile, file_ref, populate_existing=True)
    slot = await session.get(EpisodeSlot, slot_id, populate_existing=True)
    if audit is None or file is None or slot is None or file.slot_id != slot.id:
        return None, frozenset()
    paths = await season_rule_paths(session, slot.series_id, slot.season, library)
    return SeasonScope(audit.account_key, audit.season_path or "", audit.season_folder_id or ""), frozenset(paths)
