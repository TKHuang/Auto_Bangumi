"""Change a saved bangumi rule and the downloader files that belong to it."""

import logging
from collections.abc import Callable
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import (
    changing,
    downloader_lane,
    lane_held,
    mutation_held,
    outside_queue,
)
from module.concurrency.rename_lock import rename_lock_guard
from module.conf import settings
from module.domain.models.bangumi import Bangumi
from module.domain.value_objects import (
    ResponseModel,
    folder_key,
    gen_save_path,
)
from module.models.bangumi import BangumiRead, BangumiUpdate
from module.repositories.bangumi import BangumiPatch, BangumiRepository, SeriesPatch
from module.repositories.torrent import TorrentRepository
from module.services import shown as shown_check
from module.services.download_removal import remove_downloads
from module.services.downloader.factory import create_downloader, path_downloader
from module.services.downloader.interface import DownloaderRefused
from module.services.ledger_runtime import ledger_drive, ledger_enabled
from module.services.relocate import (
    Edit,
    RelocateService,
    relocating_cards_of,
    relocating_refusal,
)
from module.services.renamer import RenamerService
from module.services.shown import Shown

logger = logging.getLogger(__name__)

_BANGUMI_COLUMNS = {
    "rss_id", "group_name", "dpi", "source", "subtitle", "eps_collect", "offset",
    "filter", "rss_link", "added", "rule_name",
}


def _ok(msg_en: str, msg_zh: str) -> ResponseModel:
    return ResponseModel(status=True, status_code=200, msg_en=msg_en, msg_zh=msg_zh)


def _not_found(bangumi_id: int) -> ResponseModel:
    return ResponseModel(
        status=False,
        status_code=404,
        msg_en=f"Can't find id {bangumi_id}",
        msg_zh=f"无法找到 id {bangumi_id}",
    )


def _conflict(msg_en: str, msg_zh: str) -> ResponseModel:
    return ResponseModel(status=False, status_code=409, msg_en=msg_en, msg_zh=msg_zh)


def _is_stale(
    row, data: BangumiUpdate, changes_bangumi: bool, changes_series: bool
) -> bool:
    """True when the request changes a row whose version the client sent
    and that row has moved past it. A version counts only when the request
    changes its row: the bangumi columns, or the Series (title, season,
    year, poster) that other subtitle groups share. A request that changes
    nothing loses nothing, so it is never stale."""
    if changes_bangumi and data.version is not None and data.version != row.version:
        return True
    return (
        changes_series
        and data.series_version is not None
        and data.series_version != row.series.version
    )


#: Bangumi columns whose change needs the version the page showed.
_REBINDS = {"rss_id", "rss_link", "path_override"}


def _version_conflict(msg_en: str, msg_zh: str) -> ResponseModel:
    return ResponseModel(
        status=False,
        status_code=409,
        msg_en=msg_en,
        msg_zh=msg_zh,
        error_type="version_conflict",
    )


def _move_failed(old_path: str, new_path: str) -> ResponseModel:
    return ResponseModel(
        status=False,
        status_code=502,
        msg_en=(
            f"Could not move the files to {new_path}. They are still in "
            f"{old_path} and nothing was saved. Save again to retry."
        ),
        msg_zh=(
            f"无法将文件移动到 {new_path}，文件仍在 {old_path}，"
            "本次修改未保存。请再次保存以重试。"
        ),
    )


def _series_changes(row, data: BangumiUpdate) -> dict:
    """The series fields the request sets to a value other than the stored one."""
    sent = data.model_fields_set
    fields = {}
    if "official_title" in sent:
        fields["canonical_title"] = data.official_title
    if "season" in sent:
        fields["season"] = data.season
    if "poster_link" in sent:
        fields["poster_url"] = data.poster_link
    if "year" in sent:
        fields["year"] = int(data.year) if data.year is not None else None
    return {k: v for k, v in fields.items() if getattr(row.series, k) != v}


def _bangumi_changes(row, data: BangumiUpdate, path: str | None) -> dict:
    """The bangumi columns the request sets to a value other than the
    stored one; ``path`` is the folder a title, season or year edit puts
    the files in. It is a change only when it names another folder than
    the one the files are in now (by ``folder_key``, as PikPak reads it), so a first save of a new bangumi (no
    ``path_override`` yet) does not pin its default folder."""
    columns = data.model_dump(include=_BANGUMI_COLUMNS & data.model_fields_set)
    changed = {k: v for k, v in columns.items() if getattr(row, k) != v}
    if path is not None and folder_key(path) != folder_key(row.save_path):
        changed["path_override"] = path
    return changed


async def owned_hashes(
    torrent_repo: TorrentRepository, bangumi, owner_ids: set[int] | None = None
) -> list[str]:
    # Match by DB ownership only. Bangumi of the same series from other
    # subtitle groups share save_path, so a save_path match
    # would delete or move their torrents too. Hashes that a bangumi outside
    # owner_ids also owns are skipped: they share one downloader task.
    if not bangumi.id:
        return []
    db_torrents = await torrent_repo.get_visible_by_bangumi(bangumi.id)
    hashes = [t.hash for t in db_torrents if t.hash]
    if owner_ids is None:
        owner_ids = {bangumi.id}
    shared = await torrent_repo.get_hashes_owned_elsewhere(hashes, owner_ids)
    return [h for h in hashes if h not in shared]


async def delete_owned_tasks(
    torrent_repo: TorrentRepository, downloader, bangumi, owner_ids: set[int] | None = None
) -> bool:
    """Delete the downloader tasks and files only this bangumi (or
    ``owner_ids``) owns; True when there were any. The caller holds the
    downloader lane from the read that decided the delete through its
    commit, so no submit of one of these hashes for another bangumi lands
    in between; the queue is handed back while the downloader deletes, so
    nothing may be pending to write. A delete the downloader does not
    confirm (False, an error, a timeout) raises and the caller keeps its
    rows: the files may still be there."""
    if not lane_held():
        raise RuntimeError("delete_owned_tasks runs in downloader_lane()")
    hash_list = await owned_hashes(torrent_repo, bangumi, owner_ids)
    if not hash_list:
        return False
    tracked = await torrent_repo.tracked_with_ownership(hash_list)
    deleted = await remove_downloads(torrent_repo.session, downloader, hash_list, tracked, delete_files=True)
    if not deleted:
        raise DownloaderRefused(f"The downloader refused to delete {len(hash_list)} torrent(s)")
    return True


async def _trash_files(torrent_repo: TorrentRepository, bangumi) -> bool:
    """Delete the downloader tasks and files only this bangumi owns; True
    when there were any."""
    return await delete_owned_tasks(torrent_repo, create_downloader(settings), bangumi)


async def update_rule(
    session: AsyncSession, bangumi_id: int, data: BangumiUpdate,
    on_relocate: Callable[[], None] | None = None,
) -> ResponseModel:
    """Save the rule in one queue turn.

    With qBittorrent a change of title, season or year also moves its files,
    and one that changes a file name renames them: those run in the
    downloader lane and hand the queue back while the downloader works.
    With the file ledger (PikPak) a change of title, season, year or offset
    of a show with files in the library opens one RELOCATE op
    (``services/relocate.py``) and answers 202; the ledger tick moves the
    files and flips the rule when every file is in place (``on_relocate``
    wakes it). Any other edit never waits for the downloader."""
    async with changing(
        session, cards=[bangumi_id], downloader=await _calls_downloader(session, bangumi_id, data)
    ):
        answer = await _update_rule(session, bangumi_id, data)
    if answer.status_code == 202 and on_relocate is not None:
        on_relocate()
    return answer


async def _calls_downloader(session: AsyncSession, bangumi_id: int, data: BangumiUpdate) -> bool:
    """Whether saving ``data`` moves or renames files (read before the
    queue; ``_update_rule`` checks again inside it)."""
    row = await BangumiRepository(session).get_by_id(bangumi_id)
    await session.commit()
    return row is not None and _needs_downloader(row, data)


def _needs_downloader(row, data: BangumiUpdate) -> bool:
    location = _new_location(row, data)
    if ledger_enabled(settings):
        # A relocate makes the new Season folder before it opens its op.
        return location is not None or "offset" in _bangumi_changes(row, data, None)
    path = gen_save_path(settings.downloader.path, *location) if location else None
    columns = _bangumi_changes(row, data, path)
    title, season = (location[0], location[1]) if location else (row.title, row.season)
    return (
        "path_override" in columns
        or row.season != season or row.title != title or "offset" in columns
    )


def _new_location(row, data: BangumiUpdate) -> tuple[str, int, str | None] | None:
    """(title, season, year) when the request changes one of them, else None.
    The WebUI always sends all three, so presence alone is not a change."""
    sent = data.model_fields_set
    title = data.official_title if "official_title" in sent else row.title
    season = data.season if "season" in sent else row.season
    old_year = str(row.year) if row.year is not None else None
    year = data.year if "year" in sent else old_year
    if (title, season, year) == (row.title, row.season, old_year):
        return None
    return title, season, year


async def _update_rule(
    session: AsyncSession, bangumi_id: int, data: BangumiUpdate
) -> ResponseModel:
    bangumi_repo = BangumiRepository(session)
    torrent_repo = TorrentRepository(session)

    old_data = await bangumi_repo.get_by_id(bangumi_id)
    if not old_data:
        return ResponseModel(
            status=False,
            status_code=404,
            msg_en=f"Can't find data with {bangumi_id}",
            msg_zh=f"无法找到 id {bangumi_id} 的数据",
        )

    # Only a new title, season or year names a new folder. A form that sends
    # them unchanged keeps the files where they are, including a folder the
    # user picked by hand. The file ledger never pins a derived folder.
    ledger = ledger_enabled(settings)
    location = _new_location(old_data, data)
    title, season, _year = location or (old_data.title, old_data.season, None)
    path = gen_save_path(settings.downloader.path, *location) if location and not ledger else None
    columns = _bangumi_changes(old_data, data, path)
    series_fields = _series_changes(old_data, data)
    if _is_stale(old_data, data, bool(columns), bool(series_fields)):
        return _version_conflict(
            "This bangumi was changed elsewhere. Reload the page and edit again.",
            "该番剧已在别处被修改，请重新加载页面后再编辑。",
        )
    if data.version is None and _REBINDS & set(columns):
        # Rebinding a card to another feed, or moving its files, answers
        # what the page showed: without its version it may be another card
        # state than the owner saw (``services/shown.py``).
        raise shown_check.stale_view(missing=True)
    if ledger and (location or "offset" in columns) and (
            data.version is None or data.series_version is None):
        # With the file ledger a title, season, year or offset edit moves
        # the show's files (RELOCATE): it answers both versions the page
        # showed, never a request that sent none.
        raise shown_check.stale_view(missing=True)
    if not columns and not series_fields:
        # Nothing to save: no rename lock, no downloader call.
        return await _saved_response(bangumi_repo, bangumi_id, old_data.title, 0)
    if ledger:
        if (location or "offset" in columns) and not lane_held():
            return _version_conflict(
                "This bangumi was changed elsewhere. Reload the page and edit again.",
                "该番剧已在别处被修改，请重新加载页面后再编辑。",
            )
        return await _save_ledger_rule(
            session, bangumi_repo, old_data, columns, series_fields, location
        )
    if _needs_downloader(old_data, data) and not lane_held():
        # Another save changed the title, season or offset since this one
        # looked: this one moves or renames now, which needs the lane.
        return _version_conflict(
            "This bangumi was changed elsewhere. Reload the page and edit again.",
            "该番剧已在别处被修改，请重新加载页面后再编辑。",
        )

    async with rename_lock_guard() as lock:
        if lock is None:
            return ResponseModel(
                status=False,
                status_code=409,
                msg_en="Rename is already in progress. Please try Apply again shortly.",
                msg_zh="当前正在执行重命名，请稍后再试。",
            )

        # Every bangumi field the renamer puts into a file name.
        rename_fields_changed = (
            old_data.season != season or old_data.title != title or "offset" in columns
        )

        downloader = path_downloader(create_downloader(settings))

        moved = None
        if "path_override" in columns:
            match_list = await owned_hashes(torrent_repo, old_data)
            if match_list:
                tracked = await torrent_repo.tracked_with_ownership(match_list)
                try:
                    async with outside_queue(session):
                        moved = await downloader.move_torrent(
                            match_list, tracked, columns["path_override"],
                        )
                except TimeoutError:
                    moved = None
                if moved is None:
                    # Nothing is written, so the same save names a new
                    # folder again and retries the move.
                    return _move_failed(old_data.save_path, columns["path_override"])
                if moved:
                    await torrent_repo.record_moved(moved, columns["path_override"])

        # The file move can take long; a write that landed meanwhile wins.
        if (columns or series_fields) and not await bangumi_repo.update_if_unchanged(
            old_data, BangumiPatch(**columns), SeriesPatch(**series_fields)
        ):
            if moved and "path_override" in columns:
                # The files are in the new folder already; record it so the
                # rule keeps pointing at them.
                await bangumi_repo.record_location(bangumi_id, columns["path_override"])
                await session.commit()
                return _version_conflict(
                    "This bangumi was changed elsewhere while saving. Its files "
                    f"were moved to {columns['path_override']}; the other changes "
                    "were not saved. Reload the page and edit again.",
                    "保存时该番剧已在别处被修改。文件已移动到 "
                    f"{columns['path_override']}，其他修改未保存，请重新加载页面后再编辑。",
                )
            await session.commit()
            return _version_conflict(
                "This bangumi was changed elsewhere while saving; nothing was "
                "saved. Reload the page and edit again.",
                "保存时该番剧已在别处被修改，未保存任何修改，请重新加载页面后再编辑。",
            )

        renamed_count = 0
        if rename_fields_changed:
            await torrent_repo.clear_rename_status(bangumi_id)
            logger.info(f"[API] Cleared rename status (title/season/offset changed for bangumi {bangumi_id})")
            await session.commit()

            # Trigger immediate re-rename so renamed_at gets set right away
            renamer = RenamerService(
                session, rename_method=settings.bangumi_manage.rename_method
            )
            renamed_results = await renamer.rename_bangumi(downloader, bangumi_id)
            renamed_count = sum(r.get("file_count", 0) for r in renamed_results)
            logger.info(f"[API] Re-renamed {renamed_count} files for bangumi {bangumi_id}")
        else:
            await session.commit()

        return await _saved_response(bangumi_repo, bangumi_id, title, renamed_count)


def _ledger_drive():
    """The PikPak drive of the configured account (tests swap it)."""
    return ledger_drive(settings)


async def _save_ledger_rule(
    session: AsyncSession,
    bangumi_repo: BangumiRepository,
    row,
    columns: dict,
    series_fields: dict,
    location: tuple[str, int, str | None] | None,
) -> ResponseModel:
    """Save a rule whose files the file ledger keeps, by ID. A change of
    title, season, year or offset goes through ``RelocateService``: refused
    with nothing saved, saved in the database alone when no file of the
    show is in the library, or 202 with the RELOCATE op that moves them.
    Other edits save as they are."""
    if location or "offset" in columns:
        title, season, year = location or (
            row.title, row.season, str(row.year) if row.year is not None else None)
        edit = Edit(title, season, int(year) if year else None, columns.get("offset", row.offset or 0),
                    location is not None)
        answer = await RelocateService(
            session, _ledger_drive(), library_path=settings.downloader.path
        ).start(row, edit, columns, series_fields)
        if answer.status_code not in (200, 202):
            return answer
        saved = await _saved_response(bangumi_repo, row.id, title, 0)
        if answer.status_code == 202:
            saved.status_code, saved.msg_en, saved.msg_zh = 202, answer.msg_en, answer.msg_zh
            saved.data = {**(saved.data or {}), **(answer.data or {})}
        return saved
    if not await bangumi_repo.update_if_unchanged(
        row, BangumiPatch(**columns), SeriesPatch(**series_fields)
    ):
        await session.commit()
        return _version_conflict(
            "This bangumi was changed elsewhere while saving; nothing was "
            "saved. Reload the page and edit again.",
            "保存时该番剧已在别处被修改，未保存任何修改，请重新加载页面后再编辑。",
        )
    await session.commit()
    return await _saved_response(bangumi_repo, row.id, row.title, 0)


async def _saved_response(
    bangumi_repo: BangumiRepository, bangumi_id: int, title: str, renamed_count: int
) -> ResponseModel:
    """200 with the row as stored now, not as this request saw it: another
    write may have landed, and a no-op save writes nothing."""
    msg_suffix_en = f" (renamed {renamed_count} files)" if renamed_count else ""
    msg_suffix_zh = f"（重命名了 {renamed_count} 个文件）" if renamed_count else ""
    bangumi_repo.session.expire_all()
    saved = await bangumi_repo.get_by_id(bangumi_id)
    _title = saved.title if saved else title
    response = _ok(
        f"Update rule for {_title}{msg_suffix_en}",
        f"更新 {_title} 规則{msg_suffix_zh}",
    )
    if saved:
        response.data = BangumiRead.from_row(saved).model_dump(mode="json")
    return response


async def delete_rule(
    session: AsyncSession, bangumi_id: int, delete_files: bool, shown: Optional[Shown] = None
) -> ResponseModel:
    async with changing(session, cards=[bangumi_id], downloader=delete_files):
        if True:
            await shown_check.require(session, shown, cards=[bangumi_id], gone_ok=True)
        if moving := await relocating_cards_of(session, [bangumi_id]):
            return relocating_refusal(moving)
        try:
            return await _delete_rule(session, bangumi_id, delete_files)
        except (DownloaderRefused, TimeoutError) as exc:
            await session.rollback()
            return _files_not_deleted(exc)


def _files_not_deleted(exc: Exception) -> ResponseModel:
    """The downloader did not confirm the delete: nothing local changed."""
    reason = "it timed out" if isinstance(exc, TimeoutError) else "it refused"
    return ResponseModel(
        status=False,
        status_code=502,
        msg_en=f"The downloader did not delete the files ({reason}); the card and its files are kept. Try again.",
        msg_zh="下载器没有确认删除文件，卡片和文件都保留着，请稍后再试。",
        error_type="downloader_failed",
    )


async def _delete_rule(
    session: AsyncSession, bangumi_id: int, delete_files: bool
) -> ResponseModel:
    bangumi_repo = BangumiRepository(session)
    torrent_repo = TorrentRepository(session)

    data = await bangumi_repo.get_by_id(bangumi_id)
    if not data:
        return _not_found(bangumi_id)

    _title = data.title
    torrent_msg_en = ""
    torrent_msg_zh = ""
    if delete_files and await _trash_files(torrent_repo, data):
        torrent_msg_en = f"Delete rule and torrents for {_title}"
        torrent_msg_zh = f"删除 {_title} 规则和种子"

    await bangumi_repo.delete_one(bangumi_id)
    await session.commit()

    return _ok(
        f"Delete rule for {_title}. {torrent_msg_en}",
        f"删除 {_title} 规则。{torrent_msg_zh}",
    )


def _card_changed(title: str) -> ResponseModel:
    return ResponseModel(
        status=False,
        status_code=409,
        msg_en=f"{title} changed meanwhile; nothing was changed. Reload and check it.",
        msg_zh=f"{title} 在此期间已被修改，未做任何改动，请重新加载后确认。",
        error_type="card_changed",
    )


async def bury_rule(
    session: AsyncSession,
    bangumi_id: int,
    expect: Callable[[object], bool] | None = None,
) -> ResponseModel:
    """Unsubscribe without keeping the card: delete its files and torrents
    and keep the row as a hidden tombstone (``BangumiRepository.bury``), so
    items the feed still holds never build it again.

    ``expect`` says whether the row read under the lock is still the card
    the caller decided on (409 ``card_changed`` and nothing done when not):
    the row may have changed or been merged into another meanwhile. In the
    downloader lane; the queue is handed back while the files are deleted.
    A delete the downloader does not confirm raises ``DownloaderRefused``
    (or ``TimeoutError``) with the card left as it was."""
    async with changing(session, cards=[bangumi_id], downloader=True):
        bangumi_repo = BangumiRepository(session)
        torrent_repo = TorrentRepository(session)
        data = await bangumi_repo.get_by_id(bangumi_id, fresh=True)
        if not data:
            return _not_found(bangumi_id)
        _title = data.title
        if expect is not None and (
            not expect(data) or await bangumi_repo.is_merged_loser(bangumi_id)
        ):
            return _card_changed(_title)
        if moving := await relocating_cards_of(session, [bangumi_id]):
            return relocating_refusal(moving)
        await _trash_files(torrent_repo, data)
        await bangumi_repo.bury(bangumi_id)
        await session.commit()
    return _ok(f"Delete rule and files for {_title}", f"删除 {_title} 规则和文件")


async def revive_for_subscribe(
    session: AsyncSession,
    series_id: int,
    subgroup_id: int | None,
    *,
    rss_id: int | None,
    rss_link_of: Callable[[int], str],
    group_name: str | None = None,
) -> list[int]:
    """The user subscribes a show on purpose (the Mikan page, a single feed of
    it, the season collector): its tombstones, disabled or buried, come back
    on instead of a new rule beside them. Only the refresh is stopped by a
    tombstone.

    With ``subgroup_id`` the tombstone of that subgroup comes back, else the
    newest one moves to it (renamed ``group_name``); nothing when an enabled
    rule already holds it. With None every Mikan subgroup with a tombstone
    and no enabled rule comes back. A revived rule keeps its settings; it is
    fed by ``rss_id`` when given. A tombstone moved to another subgroup
    leaves a hidden stop record (``buried``) for its old one. Returns the
    revived ids; does not commit.

    The caller holds ``mutation()`` from before this call through its
    commit: the pick (which tombstone, whether an enabled rule holds the
    subgroup) and the write must see the same rows."""
    if not mutation_held():
        raise RuntimeError("revive_for_subscribe runs inside mutation()")
    repo = BangumiRepository(session)
    tombstones = [t for t in await repo.tombstones_of_series(series_id) if t.mikan_subgroup_id is not None]
    # A disabled card the user still sees comes back before a hidden
    # tombstone: reviving the hidden one would list two cards of the show.
    tombstones.sort(key=lambda t: not t.active)
    targets: dict[int, object] = {}
    if subgroup_id is None:
        for row in tombstones:
            sg = row.mikan_subgroup_id
            if sg not in targets and not await repo.get_by_series_and_subgroup(series_id, sg):
                targets[sg] = row
    elif tombstones and not await repo.get_by_series_and_subgroup(series_id, subgroup_id):
        same = [t for t in tombstones if t.mikan_subgroup_id == subgroup_id]
        targets[subgroup_id] = (same or tombstones)[0]
    for sg, row in targets.items():
        if row.mikan_subgroup_id != sg:
            # The card moves to the new subgroup; the old one keeps a hidden
            # stop record, so its items in the feed stay off.
            await repo.create({
                "series_id": series_id,
                "mikan_subgroup_id": row.mikan_subgroup_id,
                "group_name": row.group_name,
                "rss_link": row.rss_link,
                "filter": row.filter,
                "deleted": True,
                "active": False,
            })
            row.mikan_subgroup_id = sg
            row.group_name = group_name or row.group_name
            # Its Mikan page URL named the old subgroup.
            row.mikan_bangumi_url = None
        row.rss_link = rss_link_of(sg)
        row.deleted = False
        row.active = True
        if rss_id is not None:
            row.rss_id = rss_id
    await session.flush()
    return [row.id for row in targets.values()]


async def _delete_files_of(
    bangumi_repo: BangumiRepository,
    torrent_repo: TorrentRepository,
    bangumi_ids: list[int],
) -> None:
    downloader = create_downloader(settings)
    owner_ids = set(bangumi_ids)
    for _id in bangumi_ids:
        data = await bangumi_repo.get_by_id(_id)
        if data:
            await delete_owned_tasks(torrent_repo, downloader, data, owner_ids)


async def delete_rules(
    session: AsyncSession, bangumi_ids: list[int], delete_files: bool, shown: Optional[Shown] = None
) -> ResponseModel:
    async with changing(session, cards=bangumi_ids, downloader=delete_files):
        if True:
            await shown_check.require(session, shown, cards=bangumi_ids, gone_ok=True)
        if moving := await relocating_cards_of(session, bangumi_ids):
            return relocating_refusal(moving)
        try:
            return await _delete_rules(session, bangumi_ids, delete_files)
        except (DownloaderRefused, TimeoutError) as exc:
            await session.rollback()
            return _files_not_deleted(exc)


async def _delete_rules(
    session: AsyncSession, bangumi_ids: list[int], delete_files: bool
) -> ResponseModel:
    bangumi_repo = BangumiRepository(session)
    torrent_repo = TorrentRepository(session)

    if delete_files:
        await _delete_files_of(bangumi_repo, torrent_repo, bangumi_ids)

    count = await bangumi_repo.delete_many(bangumi_ids)
    await session.commit()

    return _ok(f"Deleted {count} rules", f"已删除 {count} 条规则")


async def disable_rule(
    session: AsyncSession, bangumi_id: int, delete_files: bool, shown: Optional[Shown] = None
) -> ResponseModel:
    async with changing(session, cards=[bangumi_id], downloader=delete_files):
        if delete_files:
            await shown_check.require(session, shown, cards=[bangumi_id], gone_ok=True)
            if moving := await relocating_cards_of(session, [bangumi_id]):
                return relocating_refusal(moving)
        try:
            return await _disable_rule(session, bangumi_id, delete_files)
        except (DownloaderRefused, TimeoutError) as exc:
            await session.rollback()
            return _files_not_deleted(exc)


async def _disable_rule(
    session: AsyncSession, bangumi_id: int, delete_files: bool
) -> ResponseModel:
    bangumi_repo = BangumiRepository(session)
    torrent_repo = TorrentRepository(session)

    data = await bangumi_repo.get_by_id(bangumi_id)
    if not data:
        return _not_found(bangumi_id)
    _title = data.title
    if data.deleted:
        return _ok(f"{_title} is already disabled", f"{_title} 规则已禁用")
    if data.pending_review:
        return _conflict(
            f"{_title} is waiting for review. Activate or delete it instead.",
            f"{_title} 正在等待审核，请启用或删除它。",
        )

    deleted_torrents = delete_files and await _trash_files(torrent_repo, data)

    await bangumi_repo.update_simple(bangumi_id, BangumiPatch(deleted=True))
    await session.commit()

    if deleted_torrents:
        return _ok(
            f"Delete rule and torrents for {_title}",
            f"删除 {_title} 规则和种子",
        )
    return _ok(f"Disable rule for {_title}", f"禁用 {_title} 规则")


async def disable_rules(
    session: AsyncSession, bangumi_ids: list[int], delete_files: bool, shown: Optional[Shown] = None
) -> ResponseModel:
    async with changing(session, cards=bangumi_ids, downloader=delete_files):
        if delete_files:
            await shown_check.require(session, shown, cards=bangumi_ids, gone_ok=True)
            if moving := await relocating_cards_of(session, bangumi_ids):
                return relocating_refusal(moving)
        try:
            return await _disable_rules(session, bangumi_ids, delete_files)
        except (DownloaderRefused, TimeoutError) as exc:
            await session.rollback()
            return _files_not_deleted(exc)


async def _disable_rules(
    session: AsyncSession, bangumi_ids: list[int], delete_files: bool
) -> ResponseModel:
    bangumi_repo = BangumiRepository(session)
    torrent_repo = TorrentRepository(session)

    enabled_ids = [
        _id for _id in bangumi_ids
        if (row := await bangumi_repo.get_by_id(_id))
        and not row.deleted
        and not row.pending_review
    ]
    if delete_files:
        await _delete_files_of(bangumi_repo, torrent_repo, enabled_ids)

    count = await bangumi_repo.disable_many(enabled_ids)
    await session.commit()

    return _ok(f"Disabled {count} rules", f"已禁用 {count} 条规则")


async def enable_rule(session: AsyncSession, bangumi_id: int) -> ResponseModel:
    """Turn a rule back on, unless it is a merged loser or another card the
    WebUI lists holds its show. The check and the write run in one
    ``mutation()`` block, so no undo, subscribe or merge lands between them."""
    async with changing(session, cards=[bangumi_id]):
        bangumi_repo = BangumiRepository(session)
        data = await bangumi_repo.get_by_id(bangumi_id)
        if not data:
            return _not_found(bangumi_id)
        _title = data.title
        refused = await _enable_refused(bangumi_repo, data, _title)
        if refused:
            return refused
        try:
            await bangumi_repo.update_simple(bangumi_id, BangumiPatch(deleted=False, active=True))
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return ResponseModel(
                status=False,
                status_code=409,
                msg_en=f"{_title} already has another enabled card. Disable that one first.",
                msg_zh=f"{_title} 已经有另一张启用中的卡片，请先停用那一张再启用这张。",
                error_type="show_taken",
            )
    return _ok(f"Enable rule for {_title}", f"启用 {_title} 规则")


async def _enable_refused(
    bangumi_repo: BangumiRepository, data: Bangumi, title: str
) -> ResponseModel | None:
    """Why ``data`` may not come back on: it is a merged loser, or another
    card the WebUI lists holds its show (a buried card offered by a stale
    page would stand beside it). None when it may."""
    if await bangumi_repo.is_merged_loser(data.id):
        return _conflict(
            f"{title} was merged into another bangumi. Undo the merge instead.",
            f"{title} 已合并到其他番剧，请撤销合并。",
        )
    shown = await bangumi_repo.cards_of_identity(
        data.series_id, data.mikan_subgroup_id, data.rss_id, exclude=data.id
    )
    if shown:
        other = await bangumi_repo.get_by_id(shown[0])
        group = other.group_name if other is not None else ""
        return ResponseModel(
            status=False,
            status_code=409,
            msg_en=(
                f"{title} ({group}) already has another card, #{shown[0]}. One show and subtitle "
                f"group keeps one card: use #{shown[0]}, or delete it first to use this one."
            ),
            msg_zh=(
                f"{title}（{group}）已经有另一张卡片 #{shown[0]}。同一部番、同一个字幕组只保留一张卡片："
                f"请改用 #{shown[0]}；要用这张，请先删除 #{shown[0]}。"
            ),
            error_type="show_taken",
            data={"bangumi_id": shown[0]},
        )
    return None


async def retrigger_rename(session: AsyncSession, bangumi_id: int) -> ResponseModel:
    """Clear the card's rename statuses and run the renamer again. Refused
    with PikPak: the ledger names a file when it places it and never sets a
    cleared status again, so its done episodes would count as unfinished."""
    if ledger_enabled(settings):
        return ResponseModel(
            status=False,
            status_code=409,
            error_type="ledger_owns_names",
            msg_en="With PikPak, episodes are named when they are placed. To rename them, edit the title, season or offset.",
            msg_zh="PikPak 的文件在入库时就已命名。要改名请修改标题、季度或偏移。",
        )
    async with rename_lock_guard() as lock, downloader_lane(cards=[bangumi_id]):
        if lock is None:
            return ResponseModel(
                status=False,
                status_code=409,
                msg_en="Rename is already in progress. Please try again shortly.",
                msg_zh="当前正在执行重命名，请稍后再试。",
            )

        downloader = path_downloader(create_downloader(settings))
        renamer = RenamerService(
            session, rename_method=settings.bangumi_manage.rename_method
        )
        renamed_results = await renamer.rename_bangumi(downloader, bangumi_id, retrigger=True)
        renamed_count = sum(r.get("file_count", 0) for r in renamed_results)
        return _ok(
            f"Re-rename completed, renamed {renamed_count} files",
            f"重新重命名完成，重命名了 {renamed_count} 个文件",
        )
