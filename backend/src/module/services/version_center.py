"""The version center: what the WebUI reads about episode slots, and the
choices it sends back.

Reads never touch the downloader. A switch only records the intent (the
pin and a requested ``version_swap``) and wakes the swap worker; the swap
itself runs in the rename job (``services/version_swap.py``).
``keep_current`` looks at the other release in qBittorrent first, then puts
it away in one turn, which writes what qBittorrent has to delete
(``remove_put_away``, ``services/download_removal.py``); that runs right
after it, or on a tick, and the answer says how far it got.

A switch the settings or a disabled rule stop is not offered: the pages get
the reason (``SwitchBlock``) with each version, and every write that would
need the switch answers 422 with it.

A file the settle could not put in place is either a held release
(``list_conflicts``) or under "Files not renamed" (``not_renamed``), never
under both and never under neither.

Every write that answers a choice the user made on a page is conditional on
what the page showed: ``slot_version`` for a slot, the step for a swap. A
stale page gets 409; a choice the hold does not allow gets 422.
"""

from __future__ import annotations

import functools
import logging
import posixpath
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import downloader_lane, outside_queue, serialized
from module.domain.episode_naming import (
    is_slot_key,
    official_stem,
    read_episode,
    slot_key_of,
    split_slot_key,
    with_slot_key,
)
from module.domain.episode_versions import (
    MOVIE_KEY,
    ConflictAction,
    EpisodeKey,
    HoldKind,
    HoldReason,
    RuleState,
    SlotView,
    SwitchBlock,
    SwitchRules,
    action_removes_files,
    allowed_actions_for_hold_reason,
    derive_slot_display_state,
    desired_member,
    group_label,
    hold_kind,
    same_line,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    FINISHED_SWAP_STEPS,
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.torrent import RenameError, RenameStatus, Torrent
from module.domain.show_layout import same_folder
from module.domain.value_objects import EpisodeFile, ResponseModel
from module.repositories.bangumi import BangumiRepository
from module.repositories.batching import in_chunks
from module.repositories.downloader_removal import DownloaderRemovalRepository
from module.repositories.episode_version import EpisodeVersionRepository, release_facts
from module.repositories.torrent import TorrentRepository
from module.services.download_removal import (
    FINISH_NOW,
    Left,
    Owed,
    finish_removal,
    remove_put_away,
)
from module.services.downloader.interface import HeldTorrent, LibraryAway, Presence
from module.services.episode_slots import lose_release

logger = logging.getLogger(__name__)

SWAP_LIST_MAX = 100


def _one_change(fn):
    """Run a version-center action as one change (``mutation()``): its
    checks of the slot and its writes see the same rows."""

    @functools.wraps(fn)
    async def run(session, *args, **kwargs):
        async with serialized(session):
            return await fn(session, *args, **kwargs)

    return run


def _reply(status_code: int, data: Optional[dict] = None, error_type: Optional[str] = None,
           en: str = "", zh: str = "") -> ResponseModel:
    return ResponseModel(
        status=status_code < 400, status_code=status_code, msg_en=en, msg_zh=zh,
        error_type=error_type, data=data,
    )


_NAMES_ZH = {"episode": "這一集", "version": "這個版本", "swap": "這筆換版", "bangumi": "番劇"}


def _not_found(what: str) -> ResponseModel:
    return _reply(404, error_type="not_found", en=f"{what} not found", zh=f"找不到{_NAMES_ZH[what]}")


def _stale() -> ResponseModel:
    return _reply(409, error_type="version_conflict",
                  en="The episode changed meanwhile; reload it", zh="這一集剛被改過，請重新整理")


def _ledger_owns_versions() -> Optional[ResponseModel]:
    """With PikPak the file ledger owns every file: a version swap is never
    started or retried there (``/api/v1/ledger/...`` decides instead)."""
    from module.conf import settings
    from module.services.ledger_runtime import ledger_enabled

    if not ledger_enabled(settings):
        return None
    return _reply(409, error_type="ledger_owns_versions",
                  en="With PikPak, versions are switched from the ledger's version center",
                  zh="PikPak 的版本由檔案帳本的版本中心處理")


def _in_flight() -> ResponseModel:
    return _reply(409, error_type="swap_in_flight",
                  en="A switch of this episode is still running", zh="這一集還在換版中")


_BLOCKED = {
    SwitchBlock.RULE_DISABLED: (
        "The rule of one of these versions is disabled", "其中一個版本的規則已停用"),
    SwitchBlock.OWN_FOLDER: (
        "This rule keeps its files in a folder of its own, where versions are not switched",
        "這條規則用自己的資料夾，不換版"),
    SwitchBlock.NAMING_METHOD: (
        "The rename method in the settings gives files no official name, so versions are not switched",
        "設定裡的重新命名方式不會產生正式檔名，所以不換版"),
    SwitchBlock.RETIRE_ACTION: (
        "The settings move replaced files to the trash and qBittorrent has none; "
        "choose “Delete permanently” there to switch versions",
        "設定要把換下的檔案移到回收站，但 qBittorrent 沒有回收站；要換版請在設定選「直接永久刪除」"),
}


def _blocked(block: SwitchBlock) -> ResponseModel:
    en, zh = _BLOCKED[block]
    return _reply(422, error_type="cannot_switch", data={"switch_block": block.value}, en=en, zh=zh)


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def episode_label(key: str) -> str:
    """``第 6 集``, ``SP 1``, ``劇場版`` for a slot key."""
    if key == MOVIE_KEY:
        return "劇場版"
    split = split_slot_key(key)
    if split is None:
        return key
    prefix, number = split
    return f"第 {number} 集" if prefix == "E" else f"{prefix} {number}"


def member_labels(members: list[SlotMember]) -> dict[int, str]:
    """``初版 #1``, ``修正版 #2`` (a silent repost) or ``v2``, per group."""
    labels: dict[int, str] = {}
    by_group: dict[str, list[SlotMember]] = defaultdict(list)
    for member in members:
        by_group[member.group_key].append(member)
    for group in by_group.values():
        unmarked = 0
        for member in sorted(group, key=lambda m: (m.first_seen_at, m.id)):
            if member.version_marked:
                labels[member.id] = f"v{member.release_version}"
            else:
                unmarked += 1
                labels[member.id] = "初版 #1" if unmarked == 1 else f"修正版 #{unmarked}"
    return labels


def _swap_rule(swap: VersionSwap, to_member: Optional[SlotMember]) -> str:
    if swap.trigger == SwapTrigger.AUTO_UPGRADE:
        return "release" if to_member is not None and to_member.version_marked else "silent_repost"
    if swap.trigger == SwapTrigger.FOLLOW_LATEST:
        return "follow_latest"
    return "manual"


class _Slots:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = EpisodeVersionRepository(session)
        self._auto_paused: dict[int, bool] = {}
        self._rules = _rules()
        self._states: dict[int, RuleState] = {}
        self._removing: set[str] = set()
        self._stayed: set[str] = set()

    async def read_removals(self, torrents: dict[int, Torrent]) -> None:
        """Which of these qBittorrent still has to delete (``removing``), and
        whose files are on the disk after it did (``file_stayed``)."""
        rows = await DownloaderRemovalRepository(self.session).of(t.hash for t in torrents.values() if t.hash)
        self._removing = {row.info_hash for row in rows if row.left_at is None}
        self._stayed = {row.info_hash for row in rows if row.left_at is not None}

    async def read_rules(self, torrents: dict[int, Torrent]) -> dict[int, Bangumi]:
        """The cards of these releases, by id; ``block`` goes by their rules."""
        cards = await BangumiRepository(self.session).get_by_ids(
            {t.bangumi_id for t in torrents.values() if t.bangumi_id is not None})
        self._states |= {
            t.id: RuleState(cards[t.bangumi_id].deleted, bool(cards[t.bangumi_id].path_override))
            for t in torrents.values() if t.bangumi_id in cards
        }
        return cards

    def block(
        self, member: SlotMember, active: Optional[SlotMember], action: ConflictAction = ConflictAction.USE_THIS
    ) -> Optional[SwitchBlock]:
        """What the settings and the rules of ``member`` and of ``active``,
        the release in use, say against ``action``. With PikPak the file
        ledger answers instead (``_ledger_owns_versions``)."""
        if self._rules is None:
            return None
        return self._rules.action_block(
            action, self._states.get(member.torrent_id), self._states.get(active.torrent_id) if active else None,
            replaces=active is not None)

    async def auto_paused(self, series_id: int) -> bool:
        """``series_has_multi_candidates``, asked once per series per request."""
        if series_id not in self._auto_paused:
            self._auto_paused[series_id] = await self.repo.series_has_multi_candidates(series_id)
        return self._auto_paused[series_id]

    async def torrents(self, members: list[SlotMember]) -> dict[int, Torrent]:
        found: dict[int, Torrent] = {}
        for chunk in in_chunks(m.torrent_id for m in members):
            rows = await self.session.execute(select(Torrent).where(Torrent.id.in_(chunk)))
            found.update((t.id, t) for t in rows.scalars())
        return found

    async def view(self, slot: EpisodeSlot, members: list[SlotMember], inflight: bool) -> SlotView:
        return SlotView.of(
            slot,
            {m.id: release_facts(m) for m in members},
            swap_in_flight=inflight,
            auto_paused=await self.auto_paused(slot.series_id),
        )

    def switchable(
        self, slot: EpisodeSlot, member: SlotMember, torrent: Optional[Torrent], inflight: bool
    ) -> bool:
        """Whether ``member`` is a version to switch to, whatever the settings
        say (``block``): not held for a misread or unmanaged name, and its
        file in the Season folder or still expected there. No downloader
        downloads again a release whose file is gone."""
        if self._rules is None or inflight or member.id == slot.active_member_id:
            return False
        if member.hold_reason is not None and hold_kind(member.hold_reason) in (
            HoldKind.PARSE, HoldKind.UNMANAGED
        ):
            return False
        if member.file_state == MemberFileState.READY:
            return True
        if member.file_gone:
            return False
        return bool(torrent and torrent.hash)

    def member_dict(self, slot, member, active, labels, torrent, inflight) -> dict[str, Any]:
        switchable = self.switchable(slot, member, torrent, inflight)
        block = self.block(member, active) if switchable else None
        return {
            "member_id": member.id,
            "torrent_id": member.torrent_id,
            "bangumi_id": torrent.bangumi_id if torrent else None,
            "label": labels.get(member.id, ""),
            "group_name": group_label(member.group_key),
            "torrent_name": torrent.name if torrent else "",
            "first_seen_at": _iso(member.first_seen_at),
            "file_size": member.file_size,
            "file_state": MemberFileState(member.file_state).value,
            "removing": bool(torrent and torrent.hash in self._removing),
            "file_stayed": bool(torrent and torrent.hash in self._stayed),
            "release_version": member.release_version,
            "version_marked": member.version_marked,
            "is_active": member.id == slot.active_member_id,
            "is_pinned": member.id == slot.pinned_member_id,
            "is_lineage": member.id == slot.lineage_member_id,
            "hold_reason": member.hold_reason.value if member.hold_reason else None,
            "hold_kind": hold_kind(member.hold_reason).value if member.hold_reason else None,
            "hold_detail": member.hold_detail,
            "can_switch": switchable and block is None,
            "switch_block": block.value if block else None,
        }

    @staticmethod
    def swap_dict(swap: VersionSwap, labels: dict[int, str], members: dict[int, SlotMember]) -> dict[str, Any]:
        return {
            "swap_id": swap.id,
            "slot_id": swap.slot_id,
            "from_member_id": swap.from_member_id,
            "to_member_id": swap.to_member_id,
            "from_label": labels.get(swap.from_member_id or -1),
            "to_label": labels.get(swap.to_member_id),
            "trigger": SwapTrigger(swap.trigger).value,
            "rule": _swap_rule(swap, members.get(swap.to_member_id)),
            "step": SwapStep(swap.step).value,
            "error_code": swap.error_code,
            "error_detail": swap.error_detail,
            "retired_file_id": swap.retired_file_id,
            "retired_action": swap.retired_action,
            "created_at": _iso(swap.created_at),
            "updated_at": _iso(swap.updated_at),
            "finished_at": _iso(swap.finished_at),
        }

    async def slot_dict(self, slot: EpisodeSlot, members: list[SlotMember],
                        latest: Optional[VersionSwap], policy) -> dict[str, Any]:
        inflight = latest is not None and latest.step not in FINISHED_SWAP_STEPS
        view = await self.view(slot, members, inflight)
        facts = [release_facts(m) for m in members]
        display = derive_slot_display_state(view, facts)
        labels = member_labels(members)
        unpinned = replace(view, pinned_member_id=None, swap_in_flight=False)
        latest_desired = desired_member(unpinned, facts, policy)
        # What a failed switch wanted may have come about since then.
        show_swap = latest is not None and (inflight or (
            latest.step == SwapStep.FAILED and latest.to_member_id != slot.active_member_id))
        return {
            "slot_id": slot.id,
            "slot_version": slot.version,
            "series_id": slot.series_id,
            "season": slot.season,
            "episode_key": slot.episode_key,
            "label": episode_label(slot.episode_key),
            "official_name": slot.official_name,
            "state": display.state.value,
            "needs_attention": display.needs_attention,
            "auto_paused": view.auto_paused,
            "active": (
                {"member_id": slot.active_member_id, "label": labels.get(slot.active_member_id, "")}
                if slot.active_member_id else None
            ),
            "pinned_member_id": slot.pinned_member_id,
            "version_count": len(members),
            "replaced_count": sum(1 for m in members if m.file_state == MemberFileState.TRASHED),
            "held_count": sum(1 for m in members if m.hold_reason is not None),
            "newer_available": latest_desired not in (None, slot.active_member_id),
            "swap": (
                {
                    "swap_id": latest.id,
                    "step": SwapStep(latest.step).value,
                    "trigger": SwapTrigger(latest.trigger).value,
                    "error_code": latest.error_code,
                    "error_detail": latest.error_detail,
                }
                if show_swap else None
            ),
        }


def _policy():
    from module.conf import settings
    from module.services.version_swap import version_policy

    return version_policy(settings.bangumi_manage)


def _rules() -> Optional[SwitchRules]:
    """The verdict on switching as the settings have it, without a call to
    the downloader; None with PikPak, whose versions the file ledger keeps."""
    from module.conf import settings
    from module.services.downloader import create_downloader
    from module.services.downloader.factory import path_downloader
    from module.services.ledger_runtime import ledger_enabled
    from module.services.version_swap import switch_rules

    if ledger_enabled(settings):
        return None
    return switch_rules(settings, path_downloader(create_downloader(settings)))


def _downloader():
    from module.conf import settings
    from module.services.downloader import create_downloader

    return create_downloader(settings)


def _wake() -> None:
    from module.scheduler.jobs.rename import wake_settle

    wake_settle()


async def list_episodes(session: AsyncSession, bangumi_id: int) -> Optional[list[dict]]:
    """Every slot of the bangumi's series season; None when there is no such bangumi."""
    bangumi = await BangumiRepository(session).get_by_id(bangumi_id)
    if bangumi is None:
        return None
    slots = _Slots(session)
    latest = await slots.repo.latest_swaps()
    policy = _policy()
    season_slots = await slots.repo.list_slots(bangumi.series_id, bangumi.season)
    members_by_slot = await slots.repo.members_of_slots([slot.id for slot in season_slots])
    result = []
    for slot in season_slots:
        result.append(
            await slots.slot_dict(slot, members_by_slot[slot.id], latest.get(slot.id), policy)
        )
    return result


async def episode_detail(session: AsyncSession, slot_id: int) -> Optional[dict]:
    slots = _Slots(session)
    slot = await slots.repo.get_slot(slot_id, fresh=True)
    if slot is None:
        return None
    members = await slots.repo.members_of(slot.id)
    swaps = await slots.repo.swaps_of_slot(slot.id, limit=5)
    latest = swaps[0] if swaps else None
    inflight = latest is not None and latest.step not in FINISHED_SWAP_STEPS
    labels = member_labels(members)
    torrents = await slots.torrents(members)
    await slots.read_rules(torrents)
    await slots.read_removals(torrents)
    by_id = {m.id: m for m in members}
    active = by_id.get(slot.active_member_id)
    return {
        "slot": await slots.slot_dict(slot, members, latest, _policy()),
        "members": [
            slots.member_dict(slot, m, active, labels, torrents.get(m.torrent_id), inflight) for m in members
        ],
        "swaps": [slots.swap_dict(s, labels, by_id) for s in swaps],
    }


async def _slot_ids_of_bangumi(session: AsyncSession, bangumi_id: int) -> Optional[set[int]]:
    bangumi = await BangumiRepository(session).get_by_id(bangumi_id)
    if bangumi is None:
        return None
    slots = await EpisodeVersionRepository(session).list_slots(bangumi.series_id, bangumi.season)
    return {slot.id for slot in slots}


async def list_swaps(
    session: AsyncSession, limit: int, trigger: Optional[str], bangumi_id: Optional[int]
) -> ResponseModel:
    try:
        trigger_enum = SwapTrigger(trigger) if trigger else None
    except ValueError:
        return _reply(422, error_type="invalid_trigger", en=f"Unknown trigger {trigger}", zh=f"未知的觸發方式 {trigger}")
    slot_ids = None
    if bangumi_id is not None:
        slot_ids = await _slot_ids_of_bangumi(session, bangumi_id)
        if slot_ids is None:
            return _not_found("bangumi")
    slots = _Slots(session)
    swaps = await slots.repo.find_swaps(max(1, min(limit, SWAP_LIST_MAX)), trigger_enum, slot_ids)
    swap_slot_ids = {swap.slot_id for swap in swaps}
    slot_rows = await slots.repo.get_slots(swap_slot_ids)
    members_by_slot = await slots.repo.members_of_slots(swap_slot_ids)
    to_members = {
        swap.id: next((m for m in members_by_slot[swap.slot_id] if m.id == swap.to_member_id), None)
        for swap in swaps
    }
    torrents = await slots.torrents([m for m in to_members.values() if m is not None])
    cards = await slots.read_rules(torrents)
    items = []
    for swap in swaps:
        slot = slot_rows.get(swap.slot_id)
        members = members_by_slot[swap.slot_id]
        labels = member_labels(members)
        by_id = {m.id: m for m in members}
        to_member = to_members[swap.id]
        torrent = torrents.get(to_member.torrent_id) if to_member is not None else None
        item = slots.swap_dict(swap, labels, by_id)
        item.update(
            bangumi_id=torrent.bangumi_id if torrent else None,
            bangumi_title=cards[torrent.bangumi_id].title if torrent and torrent.bangumi_id in cards else "",
            episode_key=slot.episode_key if slot else None,
            episode_label=episode_label(slot.episode_key) if slot else "",
        )
        items.append(item)
    return _reply(200, data={"swaps": items})


async def list_conflicts(session: AsyncSession, bangumi_id: Optional[int]) -> ResponseModel:
    """Held releases grouped by slot and reason, with the choices each allows.
    ``blocked_actions`` of a held release names those the settings or a
    disabled rule stop, each with the reason (``SwitchBlock``)."""
    slot_ids = None
    if bangumi_id is not None:
        slot_ids = await _slot_ids_of_bangumi(session, bangumi_id)
        if slot_ids is None:
            return _not_found("bangumi")
    slots = _Slots(session)
    groups: dict[tuple[int, HoldReason], list[SlotMember]] = defaultdict(list)
    slot_rows: dict[int, EpisodeSlot] = {}
    for slot, member in await slots.repo.held_members():
        if slot_ids is not None and slot.id not in slot_ids:
            continue
        slot_rows[slot.id] = slot
        groups[(slot.id, member.hold_reason)].append(member)
    members_by_slot = await slots.repo.members_of_slots(slot_rows)
    torrents = await slots.torrents([m for ms in members_by_slot.values() for m in ms])
    cards = await slots.read_rules(torrents)
    inflight_ids = await slots.repo.inflight_slot_ids(slot_rows)
    items = []
    for (slot_id, reason), held in groups.items():
        slot = slot_rows[slot_id]
        members = members_by_slot[slot_id]
        labels = member_labels(members)
        inflight = slot_id in inflight_ids
        active = next((m for m in members if m.id == slot.active_member_id), None)
        first_torrent = torrents.get(held[0].torrent_id)
        first_card = cards.get(first_torrent.bangumi_id) if first_torrent else None
        allowed = allowed_actions_for_hold_reason(reason)
        offered = []
        for m in held:
            blocks = {action.value: slots.block(m, active, action) for action in allowed}
            offered.append({
                **slots.member_dict(slot, m, active, labels, torrents.get(m.torrent_id), inflight),
                "blocked_actions": {action: block.value for action, block in blocks.items() if block},
            })
        items.append({
            "slot_id": slot_id,
            "slot_version": slot.version,
            "bangumi_id": first_torrent.bangumi_id if first_torrent else None,
            "bangumi_title": first_card.title if first_card else "",
            "episode_key": slot.episode_key,
            "episode_label": episode_label(slot.episode_key),
            "official_name": slot.official_name,
            "reason": reason.value,
            "hold_kind": hold_kind(reason).value,
            "detail": held[0].hold_detail,
            "removes_files": any(action_removes_files(a) for a in allowed),
            "active": (
                slots.member_dict(slot, active, active, labels, torrents.get(active.torrent_id), inflight)
                if active else None
            ),
            "held": offered,
            "actions": sorted(a.value for a in allowed),
        })
    return _reply(200, data={"conflicts": items})


@_one_change
async def switch(
    session: AsyncSession,
    slot_id: int,
    member_id: int,
    slot_version: int,
    trigger: SwapTrigger = SwapTrigger.MANUAL_SWITCH,
) -> ResponseModel:
    """Pin ``member_id`` and, unless it is active, request a swap to it."""
    refused = _ledger_owns_versions()
    if refused is not None:
        return refused
    repo = EpisodeVersionRepository(session)
    slot = await repo.get_slot(slot_id, fresh=True)
    if slot is None:
        return _not_found("episode")
    member = await repo.get_member(member_id, fresh=True)
    if member is None or member.slot_id != slot.id:
        return _not_found("version")
    if slot.version != slot_version:
        return _stale()
    if await repo.inflight_swap(slot.id) is not None:
        return _in_flight()
    if member.id != slot.active_member_id:
        slots = _Slots(session)
        if not slots.switchable(slot, member, await session.get(Torrent, member.torrent_id), False):
            return _reply(422, error_type="cannot_switch",
                          en="This version cannot be switched to", zh="這個版本不能切換")
        if block := await _switch_block(slots, slot, member):
            return _blocked(block)
    if not await repo.set_pinned(slot.id, member.id, slot_version):
        await session.rollback()
        return _stale()
    if await repo.inflight_swap(slot.id) is not None:
        await session.rollback()
        return _in_flight()
    if member.hold_reason is not None:
        await repo.clear_hold(member.id, member.version)
        await TorrentRepository(session).stand_by([member.torrent_id])
    swap_id = None
    if member.id != slot.active_member_id:
        swap = await repo.create_swap(slot.id, member.id, trigger, from_member_id=slot.active_member_id)
        if swap is None:
            await session.rollback()
            return _in_flight()
        await session.flush()
        swap_id = swap.id
    await session.commit()
    version = (await repo.get_slot(slot.id, fresh=True)).version
    if swap_id is not None:
        _wake()
        return _reply(202, data={"swap_id": swap_id, "slot_version": version},
                      en="Switch started", zh="已開始換版")
    return _reply(200, data={"swap_id": None, "slot_version": version},
                  en="Pinned the version in use", zh="已鎖定使用中的版本")


async def _switch_block(
    slots: _Slots, slot: EpisodeSlot, member: SlotMember, action: ConflictAction = ConflictAction.USE_THIS
) -> Optional[SwitchBlock]:
    active = await slots.repo.get_member(slot.active_member_id, fresh=True) if slot.active_member_id else None
    await slots.read_rules(await slots.torrents([m for m in (member, active) if m is not None]))
    return slots.block(member, active, action)


@_one_change
async def follow_latest(session: AsyncSession, slot_id: int, slot_version: int) -> ResponseModel:
    """Unpin, then request a swap when the newest of the line is not active
    and a switch to it can run; else say what stops it."""
    refused = _ledger_owns_versions()
    if refused is not None:
        return refused
    repo = EpisodeVersionRepository(session)
    slot = await repo.get_slot(slot_id, fresh=True)
    if slot is None:
        return _not_found("episode")
    if slot.version != slot_version:
        return _stale()
    if await repo.inflight_swap(slot.id) is not None:
        return _in_flight()
    if not await repo.set_pinned(slot.id, None, slot_version):
        await session.rollback()
        return _stale()
    if await repo.inflight_swap(slot.id) is not None:
        await session.rollback()
        return _in_flight()
    slot = await repo.get_slot(slot.id, fresh=True)
    members = await repo.members_of(slot.id)
    slots = _Slots(session)
    view = await slots.view(slot, members, False)
    desired = desired_member(view, [release_facts(m) for m in members], _policy())
    target = next((m for m in members if m.id == desired and m.id != slot.active_member_id), None)
    unreachable = target is not None and target.file_gone
    block = await _switch_block(slots, slot, target) if target is not None and not unreachable else None
    swap_id = None
    if target is not None and not unreachable and block is None:
        swap = await repo.create_swap(
            slot.id, target.id, SwapTrigger.FOLLOW_LATEST, from_member_id=slot.active_member_id)
        if swap is None:
            await session.rollback()
            return _in_flight()
        await session.flush()
        swap_id = swap.id
    await session.commit()
    if swap_id is not None:
        _wake()
    if unreachable:
        return _reply(200, data={"swap_id": None, "slot_version": slot.version, "cannot_stage": True},
                      en="Following the latest version; the downloader cannot download the newest one again",
                      zh="已恢復自動追蹤最新；目前的下載器無法重新下載最新的版本，暫不切換")
    if block is not None:
        en, zh = _BLOCKED[block]
        return _reply(200, data={"swap_id": None, "slot_version": slot.version, "switch_block": block.value},
                      en=f"Following the latest version, but it is not switched to now. {en}",
                      zh=f"已恢復自動追蹤最新，但現在不會換上。{zh}")
    return _reply(200, data={"swap_id": swap_id, "slot_version": slot.version},
                  en="Following the latest version", zh="已恢復自動追蹤最新")


@_one_change
async def retry_swap(session: AsyncSession, swap_id: int) -> ResponseModel:
    refused = _ledger_owns_versions()
    if refused is not None:
        return refused
    repo = EpisodeVersionRepository(session)
    swap = await repo.get_swap(swap_id, fresh=True)
    if swap is None:
        return _not_found("swap")
    if swap.step != SwapStep.FAILED:
        return _reply(409, error_type="invalid_step",
                      en="Only a failed switch can be retried", zh="只有失敗的換版可以再試一次")
    slot = await repo.get_slot(swap.slot_id, fresh=True)
    target = await repo.get_member(swap.to_member_id, fresh=True)
    if target is not None and target.file_gone:
        return _reply(422, error_type="cannot_switch",
                      en="The file of this version is gone. Download it again first.",
                      zh="這個版本的檔案已經不在了，請先重新下載它")
    if target is not None and (block := await _switch_block(_Slots(session), slot, target)):
        return _blocked(block)
    # Whoever asked for it first, now the owner does.
    trigger = SwapTrigger(swap.trigger)
    retried = await repo.create_swap(
        swap.slot_id, swap.to_member_id,
        SwapTrigger.MANUAL_SWITCH if trigger is SwapTrigger.AUTO_UPGRADE else trigger,
        from_member_id=slot.active_member_id,
    )
    if retried is None:
        await session.rollback()
        return _in_flight()
    await session.flush()
    new_id = retried.id
    await session.commit()
    _wake()
    return _reply(202, data={"swap_id": new_id}, en="Retrying the switch", zh="已重新開始換版")


@_one_change
async def cancel_swap(session: AsyncSession, swap_id: int) -> ResponseModel:
    refused = _ledger_owns_versions()
    if refused is not None:
        return refused
    repo = EpisodeVersionRepository(session)
    swap = await repo.get_swap(swap_id, fresh=True)
    if swap is None:
        return _not_found("swap")
    step = SwapStep(swap.step)
    if step not in (SwapStep.REQUESTED, SwapStep.FETCHING) or not await repo.advance_swap(
        swap.id, step, SwapStep.CANCELLED
    ):
        await session.rollback()
        return _reply(409, error_type="invalid_step",
                      en="Only a switch still downloading can be cancelled", zh="只有還在下載的換版可以取消")
    await session.commit()
    _wake()
    return _reply(200, data={"swap_id": swap.id, "step": SwapStep.CANCELLED.value},
                  en="Switch cancelled", zh="已取消換版")


@dataclass(frozen=True)
class _Answered:
    """A choice for a held release, checked against the rows as they are."""

    slot: EpisodeSlot
    choice: ConflictAction
    target: SlotMember
    group: list[SlotMember]
    """Every release of the slot held for the same reason."""
    reason: HoldReason


async def resolve_conflict(
    session: AsyncSession,
    slot_id: int,
    action: str,
    member_id: Optional[int] = None,
    episode_key: Optional[str] = None,
) -> ResponseModel:
    """Answer a held release with one of the choices its reason allows, in
    one queue turn (``keep_current``: ``_keep_current``)."""
    if action == ConflictAction.KEEP_CURRENT.value:
        return await _keep_current(session, slot_id, member_id)
    async with serialized(session):
        answered = await _check_answer(session, slot_id, action, member_id)
        if isinstance(answered, ResponseModel):
            return answered
        handler = {
            ConflictAction.REPARSE: _reparse,
            ConflictAction.DISMISS: _dismiss,
            ConflictAction.ASSIGN_EPISODE: _assign_episode,
            ConflictAction.USE_THIS: _use_this,
            ConflictAction.KEEP_BOTH: _keep_both,
            ConflictAction.RECHECK: _recheck,
        }[answered.choice]
        return await handler(
            session, answered.slot, answered.target, answered.group, answered.reason, episode_key)


async def _check_answer(
    session: AsyncSession, slot_id: int, action: str, member_id: Optional[int]
) -> _Answered | ResponseModel:
    """Inside a turn: what the choice is for, or the answer that refuses it."""
    repo = EpisodeVersionRepository(session)
    slot = await repo.get_slot(slot_id, fresh=True)
    if slot is None:
        return _not_found("episode")
    try:
        choice = ConflictAction(action)
    except ValueError:
        return _reply(422, error_type="invalid_action", en=f"Unknown action {action}", zh=f"未知的動作 {action}")
    held = [m for m in await repo.members_of(slot.id) if m.hold_reason is not None]
    if member_id is not None:
        target = next((m for m in held if m.id == member_id), None)
        if target is None:
            return _reply(422, error_type="member_not_held",
                          en="That version is not waiting for a decision", zh="這個版本沒有在等你決定")
        reason = target.hold_reason
    else:
        reasons = {m.hold_reason for m in held}
        if len(reasons) != 1:
            return _reply(422, error_type="member_required",
                          en="Name the version to act on", zh="請指定要處理的版本")
        reason = reasons.pop()
        target = None
    if choice in (ConflictAction.KEEP_CURRENT, ConflictAction.USE_THIS, ConflictAction.ASSIGN_EPISODE):
        refused = _ledger_owns_versions()
        if refused is not None:
            return refused
    if choice not in allowed_actions_for_hold_reason(reason):
        return _reply(422, error_type="action_not_allowed",
                      en=f"{choice.value} is not offered for {reason.value}",
                      zh=f"{reason.value} 不提供 {choice.value}")
    group = [m for m in held if m.hold_reason == reason]
    if target is None:
        if len(group) != 1 and choice not in (ConflictAction.REPARSE, ConflictAction.DISMISS):
            return _reply(422, error_type="member_required",
                          en="Name the version to act on", zh="請指定要處理的版本")
        target = group[0]
    if block := await _switch_block(_Slots(session), slot, target, choice):
        return _blocked(block)
    return _Answered(slot, choice, target, group, reason)


async def _reparse(session, slot, target, group, reason, episode_key) -> ResponseModel:
    repo = EpisodeVersionRepository(session)
    torrents = await _Slots(session).torrents(group)
    await repo.delete_members([m.id for m in group])
    torrent_repo = TorrentRepository(session)
    for torrent in torrents.values():
        await torrent_repo.clear_rename_conflict(torrent.id)
    await session.commit()
    preview = [
        {"torrent_id": t.id, "torrent_name": t.name, "episode_key": await _key_of_name(session, t)}
        for t in torrents.values()
    ]
    return _reply(200, data={"action": "reparse", "torrents": preview},
                  en="The renamer reads these again on its next run", zh="下次改名時會重新解析這些檔案")


async def _key_of_name(session, torrent: Torrent) -> Optional[str]:
    ep = await _episode_of(session, torrent, with_offset=True)
    return slot_key_of(ep) if ep else None


async def _episode_of(session, torrent: Optional[Torrent], with_offset: bool) -> Optional[EpisodeFile]:
    """The episode the torrent's name reads as for its rule, as the renamer reads it."""
    if torrent is None or torrent.bangumi_id is None or not torrent.name:
        return None
    bangumi = await BangumiRepository(session).get_by_id(torrent.bangumi_id)
    if bangumi is None:
        return None
    offset = bangumi.offset or 0 if with_offset else 0
    return read_episode(f"{torrent.name}.mp4", (torrent.name,), bangumi.season, offset)


async def _dismiss(session, slot, target, group, reason, episode_key) -> ResponseModel:
    """Take the held releases out of the slot and record their torrents as
    settled, files left under the names they have."""
    await EpisodeVersionRepository(session).delete_members([m.id for m in group])
    torrent_repo = TorrentRepository(session)
    for torrent_id in {m.torrent_id for m in group}:
        await torrent_repo.mark_renamed(torrent_id, 0, keep_time=True)
    await session.commit()
    return _reply(200, data={"action": "dismiss", "member_ids": [m.id for m in group]},
                  en="Left as it is", zh="先不處理，檔案保持原樣")


async def _assign_episode(session, slot, target, group, reason, episode_key) -> ResponseModel:
    if not episode_key or not is_slot_key(episode_key):
        return _reply(422, error_type="invalid_episode_key",
                      en="episode_key must look like E04, SP01 or MOVIE", zh="episode_key 格式應為 E04、SP01 或 MOVIE")
    if episode_key == slot.episode_key:
        return _reply(422, error_type="same_episode", en="That is this episode", zh="就是這一集")
    repo = EpisodeVersionRepository(session)
    torrent = await session.get(Torrent, target.torrent_id)
    official = await _official_name_for(session, torrent, episode_key)
    if official is None:
        return _reply(422, error_type="cannot_name", en="Cannot name this release", zh="無法為這個檔案產生正式檔名")
    key = EpisodeKey(slot.series_id, slot.season, episode_key)
    existing = await repo.get_slot_by_key(key)
    if existing is not None and (existing.active_member_id or await repo.inflight_swap(existing.id)):
        return _reply(409, error_type="slot_taken",
                      en=f"{episode_key} already has a version", zh=f"{episode_label(episode_key)} 已經有版本了")
    dest, _ = await repo.get_or_create_slot(key, official)
    facts = release_facts(target)
    moved, _ = await repo.add_member(
        dest.id, target.torrent_id, target.file_path, replace(facts, hold_reason=None),
        MemberFileState(target.file_state),
    )
    await repo.delete_members([target.id])
    await TorrentRepository(session).stand_by([target.torrent_id])
    swap = await repo.create_swap(dest.id, moved.id, SwapTrigger.MANUAL_ASSIGN)
    if swap is None:
        await session.rollback()
        return _in_flight()
    await session.flush()
    swap_id, dest_id = swap.id, dest.id
    await session.commit()
    _wake()
    return _reply(202, data={"swap_id": swap_id, "slot_id": dest_id},
                  en=f"Moving it to {episode_key}", zh=f"正在把它放到{episode_label(episode_key)}")


async def _official_name_for(session, torrent: Optional[Torrent], episode_key: str) -> Optional[str]:
    from module.conf import settings

    ep = await _episode_of(session, torrent, with_offset=False)
    if ep is None:
        return None
    bangumi = await BangumiRepository(session).get_by_id(torrent.bangumi_id)
    return official_stem(with_slot_key(ep, episode_key), bangumi.title, settings.bangumi_manage.rename_method)


async def _pin_in_use(repo: EpisodeVersionRepository, slot_id: int) -> None:
    slot = await repo.get_slot(slot_id, fresh=True)
    if slot is not None and slot.pinned_member_id is None and slot.active_member_id is not None:
        await repo.set_pinned(slot.id, slot.active_member_id, slot.version)


@dataclass(frozen=True)
class _Pair:
    """The release to put away and the one in use, by info-hash, and the
    folder of the show."""

    away: Optional[str]
    in_use: Optional[str]
    folder: str


async def _pair(repo: EpisodeVersionRepository, answered: _Answered) -> _Pair:
    away = await repo.torrent_of_member(answered.target.id)
    active_id = answered.slot.active_member_id
    in_use = await repo.torrent_of_member(active_id) if active_id is not None else None
    card = await BangumiRepository(repo.session).get_by_id(away.bangumi_id, fresh=True) if away else None
    return _Pair(away.hash if away else None, in_use.hash if in_use else None, card.save_path if card else "")


async def _keep_current(session: AsyncSession, slot_id: int, member_id: Optional[int]) -> ResponseModel:
    """Keep the release in use and put the held one away. In the downloader
    lane: look at both in qBittorrent, then decide in one turn, which finds
    the rows as before the look. Without that look nothing is decided: the
    held torrent may be the one whose file is the episode in use."""
    downloader = _downloader()
    async with serialized(session):
        before = await _put_away_before(session, slot_id, member_id)
        await session.commit()
    if before is not None:
        name, owed = before
        left = await finish_removal(session, downloader, owed)
        return left.added_to(_kept(_removal_state(left), f"{name} was put away before.", f"{name} 之前就已弃用。"))
    async with downloader_lane():
        async with serialized(session):
            answered = await _check_answer(session, slot_id, ConflictAction.KEEP_CURRENT.value, member_id)
            if isinstance(answered, ResponseModel):
                return answered
            pair = await _pair(EpisodeVersionRepository(session), answered)
            put_in = await TorrentRepository(session).put_in(answered.slot.series_id)
            await session.commit()
        try:
            async with outside_queue(session, timeout=FINISH_NOW):
                season = (await downloader.whole_folders([pair.folder]))[pair.folder]
                held = await downloader.held([h for h in (pair.away, pair.in_use) if h], put_in)
        except LibraryAway as e:
            logger.warning("[VersionCenter] keep_current on slot %s: %s", slot_id, e)
            return _nothing_changed("qBittorrent sees no files in the show's folder right now (its disk may not be "
                                    "connected)", "qBittorrent 现在在这部番的文件夹里看不到任何文件（硬盘可能没有连接）")
        except Exception as e:
            logger.warning("[VersionCenter] keep_current on slot %s: no answer to the look: %r", slot_id, e)
            return _reply(502, error_type="downloader_error",
                          en="qBittorrent did not answer, so nothing was changed. Try again.",
                          zh="qBittorrent 没有回应，所以没有改动任何东西。请再试一次。")
        async with serialized(session):
            decided = await _put_away(session, slot_id, member_id, pair, season, held)
            if isinstance(decided, ResponseModel):
                return decided
            name, owed = decided
            await session.commit()
    if not owed.hashes:
        return _kept("shared", f"Another card has {name} too, so its torrent and files stay.",
                     f"另一张卡片也有 {name}，所以它的种子和文件都留着。")
    left = await finish_removal(session, downloader, owed)
    if left != Left():
        return left.added_to(_kept(_removal_state(left), f"{name} is put away.", f"{name} 已弃用。"))
    if pair.away not in held:
        return _kept("absent", f"qBittorrent does not have {name}, so no file was deleted.",
                     f"qBittorrent 里没有 {name}，所以没有删除文件。")
    return _kept("done", f"{name} and its files are deleted.", f"{name} 和它的文件已删除。")


def _removal_state(left: Left) -> str:
    """``pending`` while AutoBangumi still has to delete something of it,
    ``stays`` when something of it stays for good."""
    if left.goes_on:
        return "pending"
    return "stays" if left.data() else "done"


def _kept(removal: str, en: str, zh: str) -> ResponseModel:
    return _reply(200, data={"action": ConflictAction.KEEP_CURRENT.value, "removal": removal},
                  en=f"Kept the version in use. {en}", zh=f"已保留使用中的版本。{zh}")


async def _put_away_before(
    session: AsyncSession, slot_id: int, member_id: Optional[int]
) -> Optional[tuple[str, Owed]]:
    """The name of a release that was put away already, with what may still
    be owed for it: the owner pressed again."""
    if member_id is None or _ledger_owns_versions() is not None:
        return None
    repo = EpisodeVersionRepository(session)
    member = await repo.get_member(member_id, fresh=True)
    if member is None or member.slot_id != slot_id or member.file_state is not MemberFileState.TRASHED:
        return None
    torrent = await repo.torrent_of_member(member_id)
    return (torrent.name, Owed(hashes=(torrent.hash,))) if torrent is not None and torrent.hash else None


async def _put_away(
    session: AsyncSession, slot_id: int, member_id: Optional[int], seen: _Pair, season: str,
    held: dict[str, HeldTorrent],
) -> tuple[str, Owed] | ResponseModel:
    """The turn of ``_keep_current``; the caller commits. ``season``: the
    folder of the show as the downloader names it."""
    answered = await _check_answer(session, slot_id, ConflictAction.KEEP_CURRENT.value, member_id)
    if isinstance(answered, ResponseModel):
        return answered
    repo = EpisodeVersionRepository(session)
    if await repo.inflight_swap(slot_id) is not None:
        return _in_flight()
    if await _pair(repo, answered) != seen:
        return _stale()
    target, slot = answered.target, answered.slot
    torrent = await repo.torrent_of_member(target.id)
    if refused := _in_use_is_not_there(slot, seen, held):
        return refused
    if refused := await _not_its_own(repo, torrent, slot, season, seen, held):
        return refused
    owed = await remove_put_away(session, torrent)
    await repo.clear_hold(target.id, (await repo.get_member(target.id, fresh=True)).version)
    if hold_kind(answered.reason) is HoldKind.SAME_LINE:
        await _pin_in_use(repo, slot_id)
    return torrent.name, owed


def _nothing_changed(en: str, zh: str) -> ResponseModel:
    return _reply(409, error_type="retire_refused", en=f"{en}, so nothing was changed.",
                  zh=f"{zh}，所以没有改动任何东西。")


def _in_use_is_not_there(
    slot: EpisodeSlot, seen: _Pair, held: dict[str, HeldTorrent]
) -> Optional[ResponseModel]:
    """The refusal unless the look saw the file in use whole on the disk:
    without it, the release put away may be the only one the episode has."""
    if slot.active_member_id is None:
        return _nothing_changed("This episode has no version in use to keep", "这一集没有使用中的版本可以保留")
    in_use = held.get(seen.in_use) if seen.in_use else None
    if in_use is None:
        return _nothing_changed("qBittorrent does not have the version in use", "qBittorrent 里没有使用中的版本")
    if not in_use.ours:
        return _nothing_changed("The version in use is a torrent of your own in qBittorrent",
                                "使用中的版本在 qBittorrent 里是你自己的种子")
    there = {file.presence for file in in_use.videos_of(slot.official_name)} or {Presence.GONE}
    if Presence.GONE in there:
        return _nothing_changed("The file of the version in use is no longer on the disk",
                                "使用中的版本，文件已经不在硬盘上")
    if Presence.COMING in there:
        return _nothing_changed("The version in use is not completely downloaded", "使用中的版本还没有下载完整")
    if Presence.UNSEEN in there:
        return _nothing_changed(
            "This qBittorrent cannot show whether the file of the version in use is still on the disk "
            "(version 5.0 and later can)",
            "这个版本的 qBittorrent 看不到使用中的版本是否还在硬盘上（5.0 以上才可以）")
    return None


async def _not_its_own(
    repo: EpisodeVersionRepository, torrent: Torrent, slot: EpisodeSlot, season_folder: str,
    seen: _Pair, held: dict[str, HeldTorrent],
) -> Optional[ResponseModel]:
    """The refusal when deleting ``torrent`` with its files takes more than
    the one release: a file an episode uses, or other episodes."""
    if not torrent.hash:
        return _nothing_changed(f"AutoBangumi does not know which torrent {torrent.name} is",
                      f"AutoBangumi 不知道 {torrent.name} 是哪个种子")
    release, in_use = held.get(seen.away), held.get(seen.in_use)
    names = {f.name for f in release.files} if release is not None else set()
    videos = [file.name for file in release.videos] if release is not None else []
    official = release is not None and same_folder(release.folder, season_folder) and any(
        posixpath.splitext(name)[0] == slot.official_name for name in videos)
    one_file = release is not None and in_use is not None and same_folder(release.folder, in_use.folder) and (
        not names.isdisjoint(f.name for f in in_use.files))
    if official or one_file or await repo.official_names([torrent.id]):
        return _nothing_changed(f"The file of {torrent.name} in qBittorrent is the one an episode uses",
                      f"{torrent.name} 在 qBittorrent 里的文件正是某一集在用的文件")
    if len(videos) > 1:
        return _nothing_changed(f"{torrent.name} has the videos of other episodes too",
                      f"{torrent.name} 里还有其他集的视频")
    return None


async def _use_this(session, slot, target, group, reason, episode_key) -> ResponseModel:
    return await switch(session, slot.id, target.id, slot.version, SwapTrigger.CONFLICT_RESOLVE)


async def _keep_both(session, slot, target, group, reason, episode_key) -> ResponseModel:
    repo = EpisodeVersionRepository(session)
    await repo.clear_hold(target.id, target.version)
    await TorrentRepository(session).stand_by([target.torrent_id])
    # The one in use stays, whatever line the episode followed: the kept one
    # may be the next version of a release that is gone, or of the one in use.
    in_use = await repo.get_member(slot.active_member_id) if slot.active_member_id is not None else None
    if in_use is not None and (
            hold_kind(reason) is HoldKind.SAME_LINE or same_line(release_facts(target), release_facts(in_use))):
        await _pin_in_use(repo, slot.id)
    else:
        await repo.follow_in_use(slot.id)
    await session.commit()
    return _reply(200, data={"action": "keep_both", "member_id": target.id},
                  en="Kept both", zh="兩份都保留")


async def _recheck(session, slot, target, group, reason, episode_key) -> ResponseModel:
    repo = EpisodeVersionRepository(session)
    await repo.clear_hold(target.id, target.version)
    await TorrentRepository(session).clear_rename_conflict(target.torrent_id)
    await session.commit()
    return _reply(200, data={"action": "recheck", "member_id": target.id},
                  en="Will check again on the next run", zh="下次改名時會重新檢查")


async def not_renamed(session: AsyncSession, bangumi_id: Optional[int] = None) -> list[Torrent]:
    """The files the settle could not put in place, for "Files not renamed":
    all but those ``list_conflicts`` asks the owner about. With PikPak the
    file ledger's page has every release of an episode, so these are the ones
    of no episode, from before the ledger."""
    rows = await TorrentRepository(session).get_rename_conflicts(bangumi_id)
    listed: set[int] = set()
    for chunk in in_chunks(row.id for row in rows):
        members = select(SlotMember.torrent_id).where(SlotMember.torrent_id.in_(chunk))
        if _ledger_owns_versions() is None:
            members = members.where(SlotMember.hold_reason.is_not(None))
        listed.update((await session.execute(members)).scalars())
    return [row for row in rows if row.id not in listed]


#: What nothing puts in place any more by itself.
_LOST_TO_THE_EPISODE = (RenameError.NOT_HELD.value, RenameError.OWNERS.value, RenameError.FILE_GONE.value,
                        RenameError.SHARED.value)


@_one_change
async def let_go(session: AsyncSession, torrent_id: int) -> ResponseModel:
    """The owner gives up a file qBittorrent no longer has or has as the
    owner's own, one that is gone from the disk, or one another show's card
    names: the episode takes the next complete release. No file is touched,
    and the torrent can still be downloaded again."""
    refused = _ledger_owns_versions()
    if refused is not None:
        return refused
    torrents, repo = TorrentRepository(session), EpisodeVersionRepository(session)
    torrent = await torrents.get_by_id(torrent_id, fresh=True)
    if torrent is None:
        return _reply(404, error_type="not_found", en="Torrent not found", zh="找不到这个种子")
    if torrent.rename_status != RenameStatus.CONFLICT or torrent.rename_error not in _LOST_TO_THE_EPISODE:
        return _reply(409, error_type="version_conflict",
                      en=f"{torrent.name} does not wait for this any more, so nothing was changed. Reload the page.",
                      zh=f"{torrent.name} 已经不需要这样处理，所以没有改动任何东西。请刷新页面。")
    name, members = torrent.name, await repo.members_of_torrent(torrent_id)
    slots = await repo.get_slots([member.slot_id for member in members])
    if members and await repo.swap_changed_files({slot.series_id for slot in slots.values()}):
        return _in_flight()
    for member in members:
        await lose_release(session, member.id)
    if torrent.rename_error != RenameError.FILE_GONE:
        # Of a collection some of whose videos are gone the others are there.
        await torrents.nothing_there([torrent_id])
    await torrents.nothing_to_settle([torrent_id])
    await session.commit()
    _wake()
    return _reply(200, en=f"AutoBangumi let go of {name}. No file was touched. The next complete release of this "
                          "episode takes its place.",
                  zh=f"AutoBangumi 不再管 {name}，没有动任何文件。这一集的下一个完整版本会接替它。")
