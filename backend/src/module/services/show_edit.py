"""A card edit of title, season, year or offset with qBittorrent: one queue
turn that writes what is wanted and calls no downloader.

The whole show is edited: each release is first put in the one slot of its
episode (``seat_show``), then the series gets its new identity and folder, every
episode slot its new key and official name, no card keeps a folder of its own
after a change of the folder, and every torrent of every card is ``pending``
until the settle (``services/renamer.py``) read its files back in place. With
PikPak the same edit opens a RELOCATE op (``services/relocate.py``); both are
refused for the same reasons, in the same words.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from module.domain.models.bangumi import Bangumi
from module.domain.relocate import SlotFacts, relocate_blocks
from module.domain.show_layout import name_after_edit
from module.domain.value_objects import ResponseModel, gen_root_path
from module.repositories.bangumi import BangumiPatch, BangumiRepository, SeriesPatch
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.series import SeriesRepository, identity_with
from module.repositories.torrent import TorrentRepository
from module.services.episode_slots import seat_show
from module.services.relocate import Edit, RelocateService, _blocked, _changed, _refusal


async def edit_show(
    session: AsyncSession, row: Bangumi, edit: Edit, columns: dict, series_fields: dict, *,
    library: str, method: str,
) -> ResponseModel | int:
    """Inside the caller's turn: how many downloads the settle has to put in
    place, or the refusal with nothing written. Commits either way."""
    series, slots = row.series, EpisodeVersionRepository(session)
    refusal = await _refused(session, row, edit, library)
    if refusal is not None:
        await session.commit()
        return refusal
    await seat_show(session, series, method)
    delta = edit.offset - (row.offset or 0)
    rows = await slots.list_slots(series.id)
    cards_of = await slots.member_cards([slot.id for slot in rows])
    owners = {slot.id: cards_of.get(slot.id, {row.id}) for slot in rows}
    facts = [SlotFacts(slot.id, slot.season, slot.episode_key, shifts=row.id in owners[slot.id]) for slot in rows]
    # A slot an earlier season edit left behind takes the season of the show
    # again, unless another slot has that episode then.
    targets = Counter(fact.key_after(delta) for fact in facts)
    blocks = relocate_blocks(
        [replace(fact, season=series.season) if targets[fact.key_after(delta)] == 1 else fact for fact in facts],
        series_season=series.season, delta=delta,
        offset_shared=any(
            row.id in owners[fact.slot_id] and len(owners[fact.slot_id]) > 1 and fact.key_after(delta) != fact.key
            for fact in facts),
    )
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
    moves = []
    for slot, fact in zip(rows, facts):
        key = fact.key_after(delta) or slot.episode_key
        name = name_after_edit(slot.official_name, (slot.season, slot.episode_key), edit.title,
                               (edit.season, key), method)
        if (slot.season, slot.episode_key, slot.official_name) != (edit.season, key, name):
            moves.append((slot.id, edit.season, key, name))
    if not await BangumiRepository(session).update_if_unchanged(
            row, BangumiPatch(**columns), SeriesPatch(**fields)):
        await session.rollback()
        return _changed()
    if edit.moves_location:
        await session.execute(
            update(Bangumi).where(Bangumi.series_id == series.id, Bangumi.path_override.is_not(None))
            .values(path_override=None).execution_options(synchronize_session=False))
    await slots.rekey(moves)
    cards = await BangumiRepository(session).list_by_series(series.id, include_deleted=True)
    waiting = await TorrentRepository(session).ask_to_settle([card.id for card in cards])
    await session.commit()
    return waiting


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
    if await repo.holds_folder(root, edit.season, other_than=series.id):
        return RelocateService._folder_taken(row, f"{root}/Season {edit.season}")
    return None
