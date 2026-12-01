"""The home page reads: same answers as one query per bangumi or feed, in a
fixed number of SQL statements however many rows there are."""
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event

from module.domain.models.bangumi import Bangumi
from module.domain.models.merge_history import BangumiMergeHistory
from module.domain.models.rss import RSSItem
from module.domain.models.series import Series
from module.domain.models.torrent import Torrent, TorrentState
from module.repositories.bangumi import BangumiRepository
from module.repositories.rss import RSSRepository
from module.repositories.torrent import TorrentRepository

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


async def _seed(session, bangumi: int = BANGUMI) -> None:
    """Feeds of every shape: aggregate or not, with active, pending, disabled
    or no bangumi; bangumi with visible, excluded, unhashed or no torrents."""
    for rss_id in range(1, 9):
        session.add(RSSItem(
            id=rss_id, name=f"feed {rss_id}", url=f"https://example.com/{rss_id}",
            aggregate=rss_id % 2 == 0,
        ))
    torrent_id = 0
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
            expected.append(
                (row.id, len(await repo.get_visible_by_bangumi(row.id)), None)
            )
        assert [(b.id, b.torrent_count, b.completed_count) for b in result] == expected
        assert {count for _, count, _ in expected} >= {0, 1, 2}

    async def test_sql_count_does_not_grow_with_bangumi(self, db_session):
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session, bangumi=120)
        with count_sql(db_session) as statements:
            result = await bangumi_api.get_all_data(session=db_session)
        assert len(result) > 90
        assert len(statements) <= 3


async def _legacy_completion_counts(session, hash_status_map) -> dict[int, int]:
    """completion_counts as it was: one query per listed bangumi."""
    torrents_by_bangumi = {}
    for row in await BangumiRepository(session).get_listed():
        if row.id and not row.deleted:
            torrents_by_bangumi[row.id] = await TorrentRepository(
                session
            ).get_visible_by_bangumi(row.id)

    def completed(t) -> bool:
        if not t.downloaded:
            return False
        if t.hash and t.hash.lower() in hash_status_map:
            return hash_status_map[t.hash.lower()] not in {"error", "missing"}
        return bool(t.renamed_at)

    return {
        bangumi_id: sum(1 for t in torrents if completed(t))
        for bangumi_id, torrents in torrents_by_bangumi.items()
    }


class TestCompletionStatus:
    async def test_counts_match_one_query_per_bangumi(self, db_session):
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session)
        states = ["completed", "error", "missing", "downloading"]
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

        expected = await _legacy_completion_counts(db_session, hash_status_map)
        assert result == expected
        assert list(result) == list(expected)
        assert set(result.values()) >= {0, 1}
        tracked = downloader.get_hash_status_map.await_args.args[0]
        assert {t.hash for t in tracked} == {
            t.hash.lower()
            for ts in (
                await TorrentRepository(db_session).get_visible_by_bangumi_ids(list(expected))
            ).values()
            for t in ts
            if t.hash
        }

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
