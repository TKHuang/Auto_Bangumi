"""Pin what the heavy bangumi routes write to a real SQLite database.

The routes are called directly with a real session; only the downloader is
mocked. ``create_downloader`` is patched in every loaded module that imported
it, so these tests keep pinning behavior wherever the route body lives.
"""
import json
import sys
from contextlib import ExitStack
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, update

from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series
from module.domain.models.torrent import RenameStatus, Torrent
from tests.fake_qbittorrent import deleted_by, holds, holds_what_it_takes

pytestmark = pytest.mark.asyncio


def _patch_downloader(stack: ExitStack, downloader) -> None:
    for name, mod in list(sys.modules.items()):
        if name.startswith(("module.api.", "module.services.")) and hasattr(
            mod, "create_downloader"
        ):
            stack.enter_context(
                patch.object(mod, "create_downloader", return_value=downloader)
            )


async def _seed(session, *, bangumi_id_on_torrent=True):
    session.add(Series(
        id=1, canonical_title="Old Show", normalized_title="old show",
        season=1, root_path="/dl/Old Show",
    ))
    session.add(Bangumi(id=1, series_id=1, rss_id=None, filter=""))
    session.add(Torrent(
        id=1, bangumi_id=1 if bangumi_id_on_torrent else None, hash="aaa",
        name="[G] Old Show - 01.mkv", url="https://example.com/1.torrent",
        downloaded=False, renamed_at=datetime(2026, 1, 1), renamed_file_count=3,
        pikpak_cloud_path="/stale",
    ))
    await session.commit()


class TestRedownloadTorrent:
    async def test_success_resets_rename_state_and_records_path(self, db_session):
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session)
        downloader = AsyncMock()
        downloader.add_torrents.return_value = True
        holds(downloader)
        holds_what_it_takes(downloader)
        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            response = await bangumi_api.download_torrent(torrent_id=1, session=db_session)

        assert response.status_code == 200
        assert response.body.decode() == (
            '{"msg_en":"Successfully re-added [G] Old Show - 01.mkv to downloader.",'
            '"msg_zh":"成功将 [G] Old Show - 01.mkv 重新添加到下载器。"}'
        )
        # What the removal deletes, what is there before the add, and after.
        assert [c[0] for c in downloader.method_calls] == [
            "held", "torrents_delete", "held_hashes", "add_torrents", "held_hashes"]
        assert deleted_by(downloader) == [["aaa"]]
        assert downloader.add_torrents.await_args.kwargs["save_path"] == "/dl/Old Show/Season 1"
        db_session.expire_all()
        row = await db_session.get(Torrent, 1)
        assert (row.downloaded, row.renamed_at, row.renamed_file_count) == (True, None, None)
        assert row.pikpak_cloud_path == "/dl/Old Show/Season 1"
        assert row.bangumi_id == 1

    async def test_a_torrent_without_a_hash_is_added_and_nothing_deleted(self, db_session):
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session)
        (await db_session.get(Torrent, 1)).hash = None
        await db_session.commit()
        downloader = AsyncMock()
        downloader.add_torrents.return_value = True
        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            response = await bangumi_api.download_torrent(torrent_id=1, session=db_session)

        assert response.status_code == 200
        downloader.torrents_delete.assert_not_called()
        downloader.add_torrents.assert_awaited_once()

    async def test_matches_bangumi_by_title_when_unlinked(self, db_session):
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session, bangumi_id_on_torrent=False)
        downloader = AsyncMock()
        holds(downloader)
        downloader.add_torrents.return_value = True
        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            response = await bangumi_api.download_torrent(torrent_id=1, session=db_session)

        assert response.status_code == 200
        db_session.expire_all()
        assert (await db_session.get(Torrent, 1)).bangumi_id == 1

    async def test_a_rejected_submit_says_the_old_files_go_and_queues_the_row(self, db_session):
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session)
        downloader = AsyncMock()
        downloader.add_torrents.return_value = False
        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            response = await bangumi_api.download_torrent(torrent_id=1, session=db_session)

        assert response.status_code == 502
        assert response.body.decode() == (
            '{"msg_en":"The downloader did not take [G] Old Show - 01.mkv. Its old files go, and the next RSS '
            'refresh downloads it again.",'
            '"msg_zh":"下载器没有接受 [G] Old Show - 01.mkv。它的旧文件会被删除，下一次 RSS 刷新会重新下载它。"}'
        )
        await db_session.rollback()
        row = await db_session.get(Torrent, 1)
        assert (row.downloaded, row.renamed_at, row.renamed_file_count) == (False, None, None)

    async def test_delete_failure_adds_nothing(self, db_session):
        """Round 4 (G7): the old task may still be there, so nothing is
        added beside it; the owner retries."""
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session)
        downloader = AsyncMock()
        holds(downloader)
        downloader.torrents_delete.side_effect = RuntimeError("gone")
        downloader.add_torrents.return_value = True
        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            response = await bangumi_api.download_torrent(torrent_id=1, session=db_session)

        assert response.status_code == 502
        downloader.add_torrents.assert_not_awaited()

    async def test_hash_the_matched_bangumi_already_has_leaves_downloader_alone(
        self, db_session
    ):
        """Issue 13 item 5."""
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session, bangumi_id_on_torrent=False)
        db_session.add(Torrent(
            id=2, bangumi_id=1, hash="aaa", name="[G] Old Show - 01.mkv",
            url="https://example.com/1.torrent", downloaded=True,
        ))
        await db_session.commit()
        downloader = AsyncMock()
        downloader.add_torrents.return_value = True
        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            response = await bangumi_api.download_torrent(torrent_id=1, session=db_session)

        assert response.status_code == 409
        assert response.body.decode() == (
            '{"msg_en":"Old Show already has this torrent. Re-download it from that bangumi.",'
            '"msg_zh":"Old Show 已有这个种子，请从该番剧重新下载。"}'
        )
        assert downloader.method_calls == []
        db_session.expire_all()
        assert (await db_session.get(Torrent, 1)).bangumi_id is None


class TestUpdateRule:
    async def test_title_change_says_where_the_files_go_and_moves_none(self, db_session):
        from module.api.v1 import bangumi as bangumi_api
        from module.conf import settings
        from module.models.bangumi import BangumiUpdate

        await _seed(db_session)
        await db_session.execute(update(Torrent).values(downloaded=True, rename_status=RenameStatus.DONE))
        await db_session.execute(update(Bangumi).values(path_override="/mine"))
        await db_session.commit()
        downloader = AsyncMock()
        data = BangumiUpdate(
            official_title="New Show", season=1, title_raw="Old Show",
            group_name="G", filter="", rss_link="", eps_collect=False, offset=0,
            added=False, deleted=False, version=await db_session.scalar(select(Bangumi.version)), series_version=1,
        )
        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            stack.enter_context(patch.object(settings.downloader, "path", "/dl"))
            wake = stack.enter_context(patch.object(bangumi_api, "wake_after_edit"))
            response = await bangumi_api.update_rule(1, data, session=db_session)

        assert response.status_code == 200
        body = json.loads(response.body)
        assert (body["msg_en"], body["msg_zh"]) == (
            "Update rule for New Show. 1 download(s) of the show are being moved and named.",
            "更新 New Show 规則，正在搬移并重命名这部番的 1 个下载。",
        )
        assert set(body) == {"msg_en", "msg_zh", "data"}
        assert (body["data"]["official_title"], body["data"]["save_path"]) == (
            "New Show", "/dl/New Show/Season 1",
        )
        assert downloader.method_calls == []
        wake.assert_called_once_with()
        db_session.expire_all()
        row = await db_session.get(Torrent, 1)
        assert (row.rename_status, row.renamed_at) == (RenameStatus.PENDING, datetime(2026, 1, 1))
        assert (await db_session.get(Bangumi, 1)).path_override is None
        series = await db_session.get(Series, 1)
        assert (series.canonical_title, series.root_path) == ("New Show", "/dl/New Show")

    async def test_offset_change_marks_the_files_and_keeps_the_folder(self, db_session):
        """The offset shifts the episode numbers in the names."""
        from module.api.v1 import bangumi as bangumi_api
        from module.conf import settings
        from module.models.bangumi import BangumiUpdate

        await _seed(db_session)
        await db_session.execute(update(Torrent).values(rename_status=RenameStatus.DONE))
        await db_session.commit()
        downloader = AsyncMock()
        data = BangumiUpdate(
            official_title="Old Show", season=1, title_raw="Old Show",
            group_name="G", filter="", rss_link="", eps_collect=False, offset=12,
            added=False, deleted=False, version=1, series_version=1,
        )
        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            stack.enter_context(patch.object(settings.downloader, "path", "/dl"))
            response = await bangumi_api.update_rule(1, data, session=db_session)

        db_session.expire_all()
        row = await db_session.get(Torrent, 1)
        bangumi = await db_session.get(Bangumi, 1)
        assert (response.status_code, bangumi.offset) == (200, 12)
        assert (row.rename_status, row.renamed_at) == (RenameStatus.PENDING, datetime(2026, 1, 1))
        assert downloader.method_calls == []

    async def test_a_re_download_starts_the_episode_over(self, db_session):
        """The row kept its old ``done`` or ``conflict``, so the new file was
        never named and the page went on telling the old story."""
        from module.api.v1 import bangumi as bangumi_api

        await _seed(db_session)
        await db_session.execute(update(Torrent).values(
            rename_status=RenameStatus.CONFLICT, rename_conflict_target="Old Show S01E01.mkv", rename_error="not_held"))
        await db_session.commit()
        downloader = AsyncMock()
        downloader.add_torrents.return_value = True
        holds(downloader)
        holds_what_it_takes(downloader)
        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            response = await bangumi_api.download_torrent(torrent_id=1, session=db_session)

        assert response.status_code == 200, response.body
        db_session.expire_all()
        row = await db_session.get(Torrent, 1)
        assert (row.downloaded, row.renamed_at, row.renamed_file_count) == (True, None, None)
        assert (row.rename_status, row.rename_conflict_target, row.rename_error) == (RenameStatus.PENDING, None, None)


class TestDisablePendingRule:
    """A rule waiting for review is activated or deleted, never disabled: a
    disabled pending rule is in no list (not the bangumi list, not the
    pending-review list)."""

    async def _seed_pending(self, session):
        await _seed(session)
        bangumi = await session.get(Bangumi, 1)
        bangumi.pending_review = True
        await session.commit()

    async def test_single_disable_refuses(self, db_session):
        from module.api.v1 import bangumi as bangumi_api
        from module.repositories.bangumi import BangumiRepository

        await self._seed_pending(db_session)
        response = await bangumi_api.disable_rule(1, file=False, session=db_session)

        pending = [b.id for b in await BangumiRepository(db_session).get_pending_review()]
        assert (response.status_code, pending) == (409, [1])

    async def test_batch_disable_skips_it(self, db_session):
        from module.api.v1 import bangumi as bangumi_api
        from module.repositories.bangumi import BangumiRepository

        await self._seed_pending(db_session)
        response = await bangumi_api.disable_many_rule([1], file=False, session=db_session)

        pending = [b.id for b in await BangumiRepository(db_session).get_pending_review()]
        assert (response.status_code, pending) == (200, [1])


class TestAddRss:
    def _candidate(self, filter_):
        from module.models import BangumiCandidate

        return BangumiCandidate(
            official_title="Feed Show", season=1, title_raw="Feed Show",
            group_name="G", filter=filter_, rss_link="https://example.com/feed",
            eps_collect=False, offset=0, added=False, deleted=False,
        )

    async def _add(self, session, candidate, downloader, feed, **kwargs):
        from module.api.v1 import rss as rss_api
        from module.domain.models.torrent import Torrent as FeedTorrent
        from module.models import RSSItem

        with ExitStack() as stack:
            _patch_downloader(stack, downloader)
            analyser = stack.enter_context(patch.object(rss_api, "analyser"))
            analyser.link_to_data = AsyncMock(return_value=candidate)
            request = stack.enter_context(patch("module.services.rss_engine.RequestContent"))
            request.return_value.__enter__.return_value.get_torrents.return_value = [
                FeedTorrent(**item) for item in feed
            ]
            return await rss_api.add_rss(
                RSSItem(name="Feed", url="https://example.com/feed", aggregate=False),
                official_title=None, season=None, group_name=None,
                session=session, **kwargs,
            )

    async def test_creates_bangumi_and_downloads(self, db_session):
        from sqlalchemy import select

        downloader = AsyncMock()
        downloader.add_torrents.return_value = True
        holds_what_it_takes(downloader)
        feed = [{"name": "Feed Show - 01 [1080p]", "url": "https://example.com/1", "hash": "h1"}]
        response = await self._add(db_session, self._candidate(""), downloader, feed)

        assert response.status_code == 200
        assert response.body.decode() == '{"msg_en":"RSS added successfully.","msg_zh":"RSS 添加成功。"}'
        db_session.expire_all()
        bangumi = (await db_session.execute(select(Bangumi))).scalar_one()
        assert (bangumi.pending_review, bangumi.active, bangumi.rss_id) == (False, True, 1)
        row = (await db_session.execute(select(Torrent))).scalar_one()
        assert (row.hash, row.downloaded, row.bangumi_id) == ("h1", True, bangumi.id)
        downloader.add_torrents.assert_awaited_once()

    async def test_all_filtered_sets_pending_review(self, db_session):
        from sqlalchemy import select

        downloader = AsyncMock()
        feed = [{"name": "Feed Show - 01 [720p]", "url": "https://example.com/1", "hash": "h1"}]
        response = await self._add(db_session, self._candidate("720"), downloader, feed)

        assert response.status_code == 200
        db_session.expire_all()
        bangumi = (await db_session.execute(select(Bangumi))).scalar_one()
        assert (bangumi.pending_review, bangumi.filter) == (True, "720")
        downloader.add_torrents.assert_not_awaited()

    async def test_skip_bangumi_returns_rss_id(self, db_session):
        from sqlalchemy import select

        response = await self._add(
            db_session, self._candidate(""), AsyncMock(), [], skip_bangumi=True
        )

        assert response.status_code == 200
        assert response.body.decode() == (
            '{"status":true,"msg_en":"RSS added successfully.","msg_zh":"RSS 添加成功。","rss_id":1,'
            '"shown":{"feeds":{"1":1},"cards":{}}}'
        )
        db_session.expire_all()
        assert (await db_session.execute(select(Bangumi))).scalars().all() == []
