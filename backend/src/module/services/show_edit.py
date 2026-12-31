"""A card edit of title, season, year or offset with qBittorrent: one queue
turn that writes what is wanted and calls no downloader.

The whole show is edited: each release is first put in the one slot of its
episode (``seat_show``), then the series gets its new identity and folder, every
episode slot its new key and official name, no card keeps a folder of its own
after a change of the folder, and every torrent of every card is ``pending``
until the settle (``services/renamer.py``) read its files back in place. With
PikPak the same edit opens a RELOCATE op (``services/relocate.py``); both are
refused for the same reasons, in the same words.

Older programs moved and named the files in the request, pinned the new folder
on the edited card and left the slots with the old names. ``unpin_shows`` puts
the rows of such a show where an edit leaves them now.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import replace
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import serialized
from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series
from module.domain.relocate import Block, SlotFacts, relocate_blocks
from module.domain.show_layout import disk_folder, name_after_edit, same_folder
from module.domain.value_objects import ResponseModel, gen_root_path
from module.repositories.bangumi import BangumiPatch, BangumiRepository, SeriesPatch
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.series import SeriesRepository, identity_with
from module.repositories.torrent import TorrentRepository
from module.services.episode_slots import misnumbered, seat_show
from module.services.relocate import Edit, RelocateService, _blocked, _changed, _refusal

logger = logging.getLogger(__name__)

_SHOW_FOLDER = re.compile(r"((?:[A-Za-z]:)?[/\\]+[^/\\].*?)[/\\]+Season (\d+)[/\\]*")
"""``<folder of the show>/Season <n>``: absolute, and with a folder above it."""


async def edit_show(
    session: AsyncSession, row: Bangumi, edit: Edit, columns: dict, series_fields: dict, *,
    library: str, method: str,
) -> ResponseModel | int:
    """Inside the caller's turn: how many downloads the settle has to put in
    place, or the refusal with nothing written. Commits either way."""
    series = row.series
    refusal = await _refused(session, row, edit, library)
    if refusal is not None:
        await session.commit()
        return refusal
    # Nothing kept the slots of a pinned show in step with its offsets.
    pinned = any(card.path_override is not None for card in await BangumiRepository(session).list_by_series(
        series.id, include_deleted=True))
    moves, blocks = await _slots_after(session, series, edit.title, edit.season, method,
                                       card=row.id, delta=edit.offset - (row.offset or 0), by_offset=pinned)
    if blocks:
        await session.rollback()
        return _blocked(blocks)
    fields = dict(series_fields)
    if edit.title != series.canonical_title:
        fields["normalized_title"], _, fields["cour_part"] = identity_with(series, edit.title, edit.season)
    if edit.moves_location:
        fields["root_path"] = _root(row, edit, library)
        if row.path_override is not None:
            columns = columns | {"path_override": None}
    if not await BangumiRepository(session).update_if_unchanged(
            row, BangumiPatch(**columns), SeriesPatch(**fields)):
        await session.rollback()
        return _changed()
    waiting = await _hand_to_the_settle(session, series, moves, unpin=edit.moves_location)
    await session.commit()
    return waiting


async def unpin_shows(session: AsyncSession, method: str) -> None:
    """On every start with qBittorrent, before anything else acts on a show:
    the folder an older program pinned becomes the show's own, its slots get
    the keys and names of the show as it is now, and the settle looks at all
    its files again, as after an edit. One turn per show, and the pins go in
    it: what a crash leaves is done on the next start, and what is done has no
    pin. A show it cannot be done for stays as it was, pinned, with its
    versions unmanaged.

    The feed goes on finding the show by the title it had: only an edit by the
    owner changes ``normalized_title``."""
    for series_id in await SeriesRepository(session).pinned():
        async with serialized(session):
            try:
                kept = await _unpin(session, series_id, method)
            except Exception:
                await session.rollback()
                logger.exception("[Show] The files of show %s keep the folder they are pinned to; "
                                 "it is tried again on the next start", series_id)
                continue
            if kept is None:
                await session.commit()
            else:
                await session.rollback()
                logger.info("[Show] Show %s keeps the folder it is pinned to: %s", series_id, kept)


async def _unpin(session: AsyncSession, series_id: int, method: str) -> Optional[str]:
    """None once the show is unpinned (not committed), or why it stays."""
    repo = SeriesRepository(session)
    cards = [card for card in await BangumiRepository(session).list_by_series(series_id, include_deleted=True)
             if card.active or not card.deleted]
    series, folder = cards[0].series, cards[0].save_path
    if not all(same_folder(card.save_path, folder) for card in cards):
        return "its cards have more than one folder"
    found = _SHOW_FOLDER.fullmatch(folder)
    if found is None or found[2] != str(series.season):
        return f"{folder} is not the folder of season {series.season} of a show"
    root = found[1]
    if await repo.holds_folder(root, series.season, other_than=series.id, form=disk_folder):
        return f"another show has {folder}"
    if await repo.has_ledger_files(series.id):
        return "PikPak has files of it"
    if await EpisodeVersionRepository(session).swap_changed_files([series.id]):
        return "a version of one of its episodes is being switched"
    moves, blocks = await _slots_after(session, series, series.canonical_title, series.season, method)
    if blocks:
        return "; ".join(block.detail for block in blocks)
    # An offset an older program saved and did not carry out: with its versions
    # managed, the next one would open a second slot of the same episode. An
    # edit by the owner says which number is right.
    if contradiction := await misnumbered(session, series):
        return contradiction
    await BangumiRepository(session).update_if_unchanged(cards[0], BangumiPatch(), SeriesPatch(root_path=root))
    await _hand_to_the_settle(session, series, moves, unpin=True)
    return None


async def _slots_after(
    session: AsyncSession, series: Series, title: str, season: int, method: str, *,
    card: Optional[int] = None, delta: int = 0, by_offset: bool = False,
) -> tuple[list[tuple[int, int, str, str]], list[Block]]:
    """The slots that change once the show is ``title``, ``season``, with the
    offset of ``card`` changed by ``delta``: ``(slot, season, key, official
    name)``; or what stands in the way. Each release is first put in the one
    slot of its episode, which the caller rolls back with everything else."""
    slots = EpisodeVersionRepository(session)
    await seat_show(session, series, method, by_offset=by_offset)
    rows = await slots.list_slots(series.id)
    cards_of = await slots.member_cards([slot.id for slot in rows])
    owners = {slot.id: cards_of.get(slot.id, {card}) for slot in rows}
    facts = [SlotFacts(slot.id, slot.season, slot.episode_key, shifts=card in owners[slot.id]) for slot in rows]
    # A slot an earlier season edit left behind takes the season of the show
    # again, unless another slot has that episode then.
    targets = Counter(fact.key_after(delta) for fact in facts)
    blocks = relocate_blocks(
        [replace(fact, season=series.season) if targets[fact.key_after(delta)] == 1 else fact for fact in facts],
        series_season=series.season, delta=delta,
        offset_shared=any(
            card in owners[fact.slot_id] and len(owners[fact.slot_id]) > 1 and fact.key_after(delta) != fact.key
            for fact in facts),
    )
    moves = []
    for slot, fact in zip(rows, facts):
        key = fact.key_after(delta) or slot.episode_key
        name = name_after_edit(slot.official_name, (slot.season, slot.episode_key), title, (season, key), method)
        if (slot.season, slot.episode_key, slot.official_name) != (season, key, name):
            moves.append((slot.id, season, key, name))
    return moves, blocks


async def _hand_to_the_settle(
    session: AsyncSession, series: Series, moves: list[tuple[int, int, str, str]], *, unpin: bool
) -> int:
    """How many downloads of the show the settle has to put in place."""
    if unpin:
        await BangumiRepository(session).clear_path_overrides(series.id)
    await EpisodeVersionRepository(session).rekey(moves)
    cards = await BangumiRepository(session).list_by_series(series.id, include_deleted=True)
    return await TorrentRepository(session).ask_to_settle([card.id for card in cards])


def _root(row: Bangumi, edit: Edit, library: str) -> str:
    series = row.series
    if (edit.title, edit.year) == (series.canonical_title, series.year):
        return series.root_path
    return gen_root_path(library, edit.title, edit.year)


async def _refused(session: AsyncSession, row: Bangumi, edit: Edit, library: str) -> ResponseModel | None:
    """What stands in the way of the show as a whole."""
    series = row.series
    if await EpisodeVersionRepository(session).swap_changed_files([series.id]):
        return _refusal(
            "swap_in_flight", 409,
            f"A version of an episode of {row.title} is being switched right now, so nothing was saved. "
            "Save again once it is done.",
            f"{row.title} 有一集正在切换版本，本次修改未保存。等它完成后再保存一次。")
    if not edit.moves_location:
        return None
    repo = SeriesRepository(session)
    holder = await repo.identity_holder(series, edit.title, edit.season)
    if holder is not None:
        return _refusal(
            "identity_taken", 409,
            f"Another show (now saved to {holder.root_path}) already has the title {edit.title} and season "
            f"{edit.season}, or is being moved to them, so {row.title} was not saved. Pick another title or season.",
            f"另一部番剧（目前保存在 {holder.root_path}）已经使用标题 {edit.title} 和第 {edit.season} 季，或正在改成"
            f"它们，因此 {row.title} 的修改未保存。请换一个标题或季度。")
    root = _root(row, edit, library)
    if await repo.holds_folder(root, edit.season, other_than=series.id, form=disk_folder):
        return RelocateService._folder_taken(row, f"{root}/Season {edit.season}")
    return None
