"""The home page reads: same answers as one query per bangumi or feed, in a
fixed number of SQL statements however many rows there are."""
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event, select

from module.domain.models.bangumi import Bangumi
from module.domain.models.episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
)
from module.domain.models.merge_history import BangumiMergeHistory
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.repositories.bangumi import BangumiRepository
from module.repositories.episode_version import EpisodeVersionRepository
from module.repositories.rss import RSSRepository
from module.repositories.torrent import TorrentRepository
from module.services.torrent_status import NOT_DOWNLOADED_STATES

pytestmark = pytest.mark.asyncio

BANGUMI = 40


@contextmanager
def count_sql(session):
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _patch_downloader(stack: ExitStack, downloader) -> None:
    for name, mod in list(sys.modules.items()):
        if name.startswith(("module.api.", "module.services.")) and hasattr(
            mod, "create_downloader"
        ):
            stack.enter_context(patch.object(mod, "create_downloader", return_value=downloader))


def _member(slot_id: int, torrent_id: int, file_state: MemberFileState) -> SlotMember:
    return SlotMember(
        slot_id=slot_id, torrent_id=torrent_id, title_key="t", group_key="g",
        shape="single", file_state=file_state, first_seen_at=datetime(2026, 1, 1),
    )


async def _episodes_row_by_row(session, bangumi_id: int) -> list:
    """Each episode of the bangumi as the torrent that decides it, read one
    row at a time: the slot's active release, or the torrent itself when it
    is in no slot."""
    versions = EpisodeVersionRepository(session)
    episodes: dict = {}
    for torrent in await TorrentRepository(session).get_visible_by_bangumi(bangumi_id):
        members = await versions.members_of_torrent(torrent.id)
        if not members:
            episodes[("torrent", torrent.id)] = torrent
        for member in members:
            slot = await versions.get_slot(member.slot_id)
            active = (
                await versions.get_member(slot.active_member_id)
                if slot.active_member_id else None
            )
            episodes[("slot", slot.id)] = (
                await session.get(Torrent, active.torrent_id) if active else None
            )
    return list(episodes.values())


async def _seed(session, bangumi: int = BANGUMI) -> None:
    """Feeds of every shape: aggregate or not, with active, pending, disabled
    or no bangumi; bangumi with visible, excluded, unhashed or no torrents;
    episodes with two releases (one of them active, or none), with one, or
    in no slot."""
    for rss_id in range(1, 9):
        session.add(RSSItem(
            id=rss_id, name=f"feed {rss_id}", url=f"https://example.com/{rss_id}",
            aggregate=rss_id % 2 == 0,
        ))
    torrent_id = 0
    two_releases: list[tuple[int, int, int]] = []
    one_release: list[tuple[int, int]] = []
    for i in range(1, bangumi + 1):
        session.add(Series(
            id=i, canonical_title=f"Show {i}", normalized_title=f"show {i}",
            season=1, root_path=f"/dl/Show {i}",
        ))
        rss_id = None if i % 9 == 0 else (i % 6) + 1
        session.add(Bangumi(
            id=i, series_id=i, rss_id=rss_id, filter="",
            pending_review=i % 5 == 0, deleted=i % 7 == 0,
        ))
        for n in range(i % 4):
            torrent_id += 1
            state = TorrentState.EXCLUDED if n == 2 else TorrentState.PENDING
            session.add(Torrent(
                id=torrent_id, bangumi_id=i, rss_id=rss_id,
                hash=None if (i + n) % 11 == 0 else f"{i:04x}{n:02x}".upper(),
                name=f"[G] Show {i} - {n:02d}.mkv", url=f"https://example.com/{torrent_id}",
                downloaded=n != 1 or i % 3 == 0, state=state,
                renamed_at=datetime(2026, 1, 1) if (i + n) % 2 else None,
                pikpak_cloud_path=f"/dl/Show {i}/Season 1",
            ))
        if i % 4 == 3:
            two_releases.append((i, torrent_id - 2, torrent_id - 1))
        elif i % 4 == 2:
            one_release.append((i, torrent_id - 1))
    await session.flush()
    for i, old, new in two_releases:
        slot = EpisodeSlot(series_id=i, season=1, episode_key="E01", official_name=f"Show {i} S01E01")
        session.add(slot)
        await session.flush()
        old_member = _member(slot.id, old, MemberFileState.TRASHED)
        new_member = _member(slot.id, new, MemberFileState.READY)
        session.add_all([old_member, new_member])
        await session.flush()
        slot.active_member_id = new_member.id if i % 8 == 3 else None
    for i, only in one_release:
        slot = EpisodeSlot(series_id=i, season=1, episode_key="E01", official_name=f"Show {i} S01E01")
        session.add(slot)
        await session.flush()
        member = _member(slot.id, only, MemberFileState.READY)
        session.add(member)
        await session.flush()
        slot.active_member_id = member.id
    torrent_id += 1
    session.add(Torrent(
        id=torrent_id, bangumi_id=None, rss_id=1, hash="ffff00", name="unbound",
        url="https://example.com/unbound",
    ))
    session.add(BangumiMergeHistory(
        merged_at=datetime(2026, 1, 1), merged_by="test", merge_reason="test",
        winner_bangumi_id=1, loser_bangumi_id=2, loser_snapshot="{}",
        moved_torrent_ids="[]", dropped_torrents="[]",
    ))
    await session.commit()


class TestGetAll:
    async def test_counts_match_one_query_per_bangumi(self, db_session):
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session)
        with count_sql(db_session) as statements:
            result = await bangumi_api.get_all_data(session=db_session)
        assert len(statements) <= 3, statements

        repo = TorrentRepository(db_session)
        expected = []
        for row in await BangumiRepository(db_session).get_listed():
            expected.append((
                row.id,
                len(await repo.get_visible_by_bangumi(row.id)),
                len(await _episodes_row_by_row(db_session, row.id)),
                None,
            ))
        assert [
            (b.id, b.torrent_count, b.episode_count, b.completed_count) for b in result
        ] == expected
        assert {torrents for _, torrents, _, _ in expected} >= {0, 1, 2}
        assert any(torrents > episodes for _, torrents, episodes, _ in expected)

    async def test_sql_count_does_not_grow_with_bangumi(self, db_session):
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session, bangumi=120)
        with count_sql(db_session) as statements:
            result = await bangumi_api.get_all_data(session=db_session)
        assert len(result) > 90
        assert len(statements) <= 3


async def _episodes_by_bangumi(session) -> dict[int, list]:
    return {
        row.id: await _episodes_row_by_row(session, row.id)
        for row in await BangumiRepository(session).get_listed()
        if row.id and not row.deleted
    }


async def _row_by_row_completion_counts(session, hash_status_map) -> dict[int, int]:
    """completion_counts read one bangumi and one row at a time."""
    episodes_by_bangumi = await _episodes_by_bangumi(session)

    def completed(t) -> bool:
        if t is None or not t.downloaded:
            return False
        if t.hash and t.hash.lower() in hash_status_map:
            return hash_status_map[t.hash.lower()] not in NOT_DOWNLOADED_STATES
        return bool(t.renamed_at)

    return {
        bangumi_id: sum(1 for t in episodes if completed(t))
        for bangumi_id, episodes in episodes_by_bangumi.items()
    }


class TestCompletionStatus:
    async def test_counts_match_one_query_per_bangumi(self, db_session):
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session)
        states = ["completed", "error", "missing", "downloading", "stalledUP"]
        hash_status_map = {
            f"{i:04x}{n:02x}": states[(i + n) % 4]
            for i in range(1, BANGUMI + 1)
            for n in range(3)
            if i % 3
        }
        downloader = AsyncMock()
        downloader.get_hash_status_map.return_value = hash_status_map
        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            with count_sql(db_session) as statements:
                result = await bangumi_api.get_completion_status(session=db_session)
        assert len(statements) <= 3, statements

        expected = await _row_by_row_completion_counts(db_session, hash_status_map)
        assert result == expected
        assert list(result) == list(expected)
        assert set(result.values()) >= {0, 1}
        tracked = downloader.get_hash_status_map.await_args.args[0]
        deciding = {
            t.hash.lower()
            for episodes in (await _episodes_by_bangumi(db_session)).values()
            for t in episodes
            if t and t.hash
        }
        assert {t.hash for t in tracked} == deciding
        retired = {
            t.hash.lower()
            for t in (await db_session.execute(
                select(Torrent).join(SlotMember, SlotMember.torrent_id == Torrent.id)
                .where(SlotMember.file_state == MemberFileState.TRASHED)
            )).scalars()
            if t.hash
        }
        assert retired and not retired & deciding

    async def test_downloader_failure_is_503(self, db_session):
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session)
        downloader = AsyncMock()
        downloader.get_hash_status_map.side_effect = RuntimeError("down")
        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            response = await bangumi_api.get_completion_status(session=db_session)
        assert response.status_code == 503


class TestPendingCounts:
    async def test_matches_the_per_feed_endpoint(self, db_session):
        from module.api.v1 import rss as rss_api

        await _seed(db_session)
        db_session.add(RSSItem(id=9, name="empty", url="https://example.com/9", aggregate=False))
        db_session.add(RSSItem(id=10, name="empty agg", url="https://example.com/10", aggregate=True))
        await db_session.commit()

        with count_sql(db_session) as statements:
            result = await rss_api.get_pending_counts(session=db_session)
        assert len(statements) <= 3, statements

        expected = {}
        for rss in await RSSRepository(db_session).get_all():
            single = await rss_api.get_pending_count(rss_id=rss.id, session=db_session)
            expected[str(rss.id)] = single["pending_count"]
        assert result == {"counts": expected}
        assert expected["9"] == 1 and expected["10"] == 0
        assert any(v > 1 for v in expected.values())

    async def test_no_feeds(self, db_session):
        from module.api.v1 import rss as rss_api

        assert await rss_api.get_pending_counts(session=db_session) == {"counts": {}}
