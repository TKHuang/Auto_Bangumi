"""Tells the owner what a ledger tick left waiting for them.

The tick reads what waits before it starts and again when it is done, and
sends only what is new, one message per show. Nothing is remembered between
ticks: what waited before a restart, or was left waiting by the owner's own
answer on the page, is never sent. A message is sent once; one that is lost
(a crash, a channel that is down) is not sent again, and the version center
still lists the item.

Only what no later pass settles by itself counts:

* a release waiting beside an episode's official video that no op is
  changing (an upgrade still running is not waiting);
* an op stopped ``needs_owner``;
* an attempt that failed, that the tidy cannot place (``TIDY_PROBLEMS``),
  whose files wait to be confirmed, or whose checks have stopped;
* a download nobody wants any more that does not end by itself
  (``unwanted_needs_owner``).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import serialized
from module.conf.models import Config
from module.domain.ledger_states import (
    AttemptProblem,
    AttemptState,
    MemberDisposition,
    OpState,
    Placement,
)
from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import EpisodeSlot, SlotMember
from module.domain.models.ledger import CloudFile, DownloadAttempt, LedgerOp, LedgerStep
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent
from module.services.attempt_note import confirm_offer, unwanted_needs_owner
from module.services.tidy import TIDY_PROBLEMS
from module.services.version_swap import notify_version_hold, wants_hold_notices

MAX_LINES = 10
"""Lines of one message; the rest is only counted."""

_PROBLEMS = {
    AttemptProblem.AMBIGUOUS_EPISODE: "看不出是第幾集",
    AttemptProblem.NO_MEDIA: "裡面沒有影片",
    AttemptProblem.NO_EXTENSION: "有檔案看不出類型",
    AttemptProblem.MANIFEST_MISSING: "沒有檔案清單，請確認檔案是否齊全",
    AttemptProblem.UNMATCHED_FILES: "檔案和種子內容對不上",
}

_Key = tuple[str, int]


def _stuck(attempt: DownloadAttempt) -> bool:
    if attempt.unwanted:
        return unwanted_needs_owner(attempt, datetime.now(timezone.utc))
    state, problem = AttemptState(attempt.state), AttemptProblem(attempt.problem)
    if state is AttemptState.INVENTORYING:
        return attempt.next_check_at is None or confirm_offer(attempt) is not None
    return state is AttemptState.FAILED or problem in TIDY_PROBLEMS


class HoldNotices:
    """One tick's notices: ``remember`` first, ``send_new`` last."""

    def __init__(self, session: AsyncSession, config: Config, account_key: str):
        self.session = session
        self.config = config
        self.account_key = account_key
        self._before: Optional[frozenset[_Key]] = None

    async def remember(self) -> None:
        if wants_hold_notices(self.config):
            async with serialized(self.session):
                self._before = frozenset(await self._waiting())
                await self.session.commit()

    async def send_new(self) -> None:
        if self._before is None:
            return
        async with serialized(self.session):
            shows: dict[str, list[str]] = defaultdict(list)
            releases: dict[tuple[str, str], list[str]] = defaultdict(list)
            for key, (show, release, reason) in (await self._waiting()).items():
                if key in self._before:
                    continue
                if key[0] == "member":
                    releases[show, release].append(reason)
                else:
                    shows[show].append(f"{release}：{reason}" if release else reason)
            await self.session.commit()
        for (show, release), episodes in releases.items():
            shows[show].append(f"{release}：{'、'.join(episodes)} 已經有影片，等你決定要不要換")
        for show, lines in shows.items():
            if len(lines) > MAX_LINES:
                lines = [*lines[:MAX_LINES], f"…另外還有 {len(lines) - MAX_LINES} 項，請到版本中心查看"]
            await notify_version_hold(self.config, show or "版本中心", "\n".join(lines))

    async def _waiting(self) -> dict[_Key, tuple[str, str, str]]:
        """What waits for the owner now: show, release and reason (for a
        member, its episode)."""
        found: dict[_Key, tuple[str, str, str]] = {}
        members = await self.session.execute(
            select(SlotMember.id, Series.canonical_title, Torrent.name, EpisodeSlot.episode_key)
            .join(CloudFile, CloudFile.id == SlotMember.file_ref)
            .join(EpisodeSlot, EpisodeSlot.id == SlotMember.slot_id)
            .join(Series, Series.id == EpisodeSlot.series_id)
            .outerjoin(Torrent, Torrent.id == SlotMember.torrent_id)
            .where(SlotMember.disposition == MemberDisposition.AWAITING_OWNER, SlotMember.kept_current_at.is_(None),
                   CloudFile.account_key == self.account_key, CloudFile.placement == Placement.INBOX,
                   CloudFile.op_id.is_(None), EpisodeSlot.op_id.is_(None))
            .order_by(SlotMember.id))
        for member_id, show, release, episode in members:
            found["member", member_id] = show or "", release or "", episode

        ops = await self.session.execute(
            select(LedgerOp.id, LedgerOp.error_code, func.min(Series.canonical_title))
            .join(LedgerStep, LedgerStep.op_id == LedgerOp.id)
            .join(CloudFile, CloudFile.id == LedgerStep.file_ref)
            .outerjoin(EpisodeSlot, EpisodeSlot.id == func.coalesce(LedgerStep.target_slot_id, CloudFile.slot_id))
            .outerjoin(Series, Series.id == EpisodeSlot.series_id)
            .where(LedgerOp.state == OpState.NEEDS_OWNER, LedgerOp.account_key == self.account_key)
            .group_by(LedgerOp.id).order_by(LedgerOp.id))
        for op_id, code, show in ops:
            found["op", op_id] = show or "", "", f"搬移檔案時停下（{code}），等你處理"

        attempts = await self.session.execute(
            select(DownloadAttempt, Torrent.name, Series.canonical_title)
            .outerjoin(Torrent, Torrent.id == DownloadAttempt.torrent_id)
            .outerjoin(Bangumi, Bangumi.id == Torrent.bangumi_id)
            .outerjoin(Series, Series.id == Bangumi.series_id)
            .where(DownloadAttempt.account_key == self.account_key, or_(
                DownloadAttempt.unwanted.is_(True),
                DownloadAttempt.problem.is_not(None) & DownloadAttempt.state.in_(
                    [AttemptState.INVENTORYING, AttemptState.COMPLETE, AttemptState.FAILED])))
            .order_by(DownloadAttempt.id).execution_options(populate_existing=True))
        for attempt, release, show in attempts:
            if _stuck(attempt):
                if attempt.unwanted:
                    reason = "卡片已經刪除或停用，但它的下載沒有自己結束，請決定要不要放棄"
                else:
                    reason = "下載失敗" if AttemptState(attempt.state) is AttemptState.FAILED else _PROBLEMS.get(
                        AttemptProblem(attempt.problem), "檔案一直讀不完整")
                found["attempt", attempt.id] = show or "", release or "", reason
        return found
