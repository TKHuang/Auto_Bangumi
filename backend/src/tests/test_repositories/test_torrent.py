import pytest
from sqlalchemy import select, text

from module.domain.models import Torrent, TorrentState
from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series
from module.domain.value_objects import TrackedTorrent
from module.repositories.torrent import TorrentRepository


async def _create_series_and_bangumi(session) -> int:
    """Create a minimal Series + Bangumi row and return bangumi.id."""
    s = Series(
        canonical_title="Test", normalized_title="test", season=1,
        root_path="/test", pending_review=False,
    )
    session.add(s)
    await session.flush()
    b = Bangumi(group_name="G", rss_link="", series_id=s.id, active=True)
    session.add(b)
    await session.flush()
    return b.id


async def _torrent_seq(session) -> int:
    seq = (await session.execute(text(
        "SELECT seq FROM sqlite_sequence WHERE name = 'torrent'"
    ))).scalar()
    return seq or 0


@pytest.mark.anyio
class TestTorrentRepository:
    async def test_create_torrent_success(self, async_session):
        repo = TorrentRepository(async_session)
        
        data = {
            "name": "Test Torrent",
            "url": "https://example.com/torrent",
            "hash": "abc123",
            "bangumi_id": 1,
            "state": TorrentState.PENDING,
        }
        
        async with async_session.begin():
            torrent = await repo.create(data)
        
        assert torrent.id is not None
        assert torrent.name == "Test Torrent"
        assert torrent.hash == "abc123"
        assert torrent.bangumi_id == 1

    async def test_create_torrent_composite_unique_hash_bangumi(self, async_session):
        repo = TorrentRepository(async_session)
        
        data1 = {
            "name": "Torrent 1",
            "url": "https://example.com/torrent1",
            "hash": "abc123",
            "bangumi_id": 1,
        }
        data2 = {
            "name": "Torrent 2",
            "url": "https://example.com/torrent2",
            "hash": "abc123",
            "bangumi_id": 1,
        }
        
        async with async_session.begin():
            await repo.create(data1)
        
        async with async_session.begin():
            with pytest.raises(Exception):
                await repo.create(data2)

    async def test_create_torrent_same_hash_different_bangumi_allowed(self, async_session):
        repo = TorrentRepository(async_session)
        
        data1 = {
            "name": "Torrent 1",
            "url": "https://example.com/torrent1",
            "hash": "abc123",
            "bangumi_id": 1,
        }
        data2 = {
            "name": "Torrent 2",
            "url": "https://example.com/torrent2",
            "hash": "abc123",
            "bangumi_id": 2,
        }
        
        async with async_session.begin():
            t1 = await repo.create(data1)
            t2 = await repo.create(data2)
        
        assert t1.id != t2.id
        assert t1.hash == t2.hash
        assert t1.bangumi_id != t2.bangumi_id

    async def test_get_by_hash_prefers_row_with_cloud_path_when_hash_reused(
        self, async_session
    ):
        repo = TorrentRepository(async_session)

        async with async_session.begin():
            await repo.create({
                "name": "Torrent without path",
                "url": "https://example.com/torrent1",
                "hash": "shared_hash",
                "bangumi_id": 1,
                "downloaded": True,
            })
            await repo.create({
                "name": "Torrent with path",
                "url": "https://example.com/torrent2",
                "hash": "shared_hash",
                "bangumi_id": 2,
                "downloaded": True,
                "pikpak_cloud_path": "Bangumi/Test/Season 1",
            })

        async with async_session.begin():
            found = await repo.get_by_hash("shared_hash")

        assert found is not None
        assert found.name == "Torrent with path"
        assert found.pikpak_cloud_path == "Bangumi/Test/Season 1"

    async def test_create_torrent_null_hash_always_new(self, async_session):
        repo = TorrentRepository(async_session)
        
        data1 = {
            "name": "Torrent 1",
            "url": "https://example.com/torrent1",
            "hash": None,
            "bangumi_id": 1,
        }
        data2 = {
            "name": "Torrent 2",
            "url": "https://example.com/torrent2",
            "hash": None,
            "bangumi_id": 1,
        }
        
        async with async_session.begin():
            t1 = await repo.create(data1)
            t2 = await repo.create(data2)
        
        assert t1.id != t2.id
        assert t1.hash is None
        assert t2.hash is None
        assert t1.bangumi_id == t2.bangumi_id

    async def test_create_or_ignore_skips_duplicate_unbound_hash(self, async_session):
        repo = TorrentRepository(async_session)

        async with async_session.begin():
            first_inserted = await repo.create_or_ignore({
                "name": "Unbound Torrent 1",
                "url": "https://example.com/torrent1",
                "hash": "ABC123",
                "bangumi_id": None,
                "rss_id": 1,
            })
            second_inserted = await repo.create_or_ignore({
                "name": "Unbound Torrent 2",
                "url": "https://example.com/torrent2",
                "hash": "abc123",
                "bangumi_id": None,
                "rss_id": 1,
            })

        async with async_session.begin():
            result = await async_session.execute(
                select(Torrent).where(
                    Torrent.hash == "abc123",
                    Torrent.bangumi_id.is_(None),
                )
            )
            rows = result.scalars().all()

        assert first_inserted is True
        assert second_inserted is False
        assert len(rows) == 1
        assert rows[0].name == "Unbound Torrent 1"

    async def test_add_all_or_ignore_skips_duplicate_unbound_hash(
        self, async_session
    ):
        repo = TorrentRepository(async_session)

        async with async_session.begin():
            inserted = await repo.add_all_or_ignore([
                Torrent(
                    name="Unbound Torrent 1",
                    url="https://example.com/torrent1",
                    hash="DEF456",
                    bangumi_id=None,
                    rss_id=1,
                ),
                Torrent(
                    name="Unbound Torrent 2",
                    url="https://example.com/torrent2",
                    hash="def456",
                    bangumi_id=None,
                    rss_id=1,
                ),
            ])

        async with async_session.begin():
            result = await async_session.execute(
                select(Torrent).where(
                    Torrent.hash == "def456",
                    Torrent.bangumi_id.is_(None),
                )
            )
            rows = result.scalars().all()

        assert inserted == 1
        assert len(rows) == 1
        assert rows[0].name == "Unbound Torrent 1"

    async def test_create_or_ignore_of_known_torrent_uses_no_id(
        self, async_session
    ):
        """SQLite spends an AUTOINCREMENT id on an ignored INSERT; a row that
        already exists must not reach the INSERT at all."""
        repo = TorrentRepository(async_session)
        bound = {"name": "B", "url": "u", "hash": "AAA111", "bangumi_id": 1, "rss_id": 1}
        unbound = {"name": "U", "url": "u", "hash": "bbb222", "bangumi_id": None, "rss_id": 1}

        async with async_session.begin():
            assert await repo.create_or_ignore(bound) is True
            assert await repo.create_or_ignore(unbound) is True

        async with async_session.begin():
            seq = await _torrent_seq(async_session)
            changes = (await async_session.execute(text("SELECT total_changes()"))).scalar()
            assert await repo.create_or_ignore({**bound, "hash": "aaa111"}) is False
            assert await repo.create_or_ignore({**unbound, "hash": "BBB222"}) is False
            assert await _torrent_seq(async_session) == seq
            assert (
                await async_session.execute(text("SELECT total_changes()"))
            ).scalar() == changes

    async def test_add_all_or_ignore_spends_ids_only_on_new_rows(
        self, async_session
    ):
        repo = TorrentRepository(async_session)

        def torrent(hash_: str | None, bangumi_id: int | None) -> Torrent:
            return Torrent(
                name=f"{hash_}-{bangumi_id}", url="u", hash=hash_,
                bangumi_id=bangumi_id, rss_id=1,
            )

        async with async_session.begin():
            assert await repo.add_all_or_ignore([
                torrent("known", 1), torrent("known-unbound", None),
            ]) == 2

        async with async_session.begin():
            seq = await _torrent_seq(async_session)
            inserted = await repo.add_all_or_ignore([
                torrent("KNOWN", 1),
                torrent("known-unbound", None),
                torrent("known", 2),
                torrent("new", 1),
                torrent("NEW", 1),
                torrent("new-unbound", None),
                torrent("new-unbound", None),
                torrent(None, 1),
                torrent(None, 1),
            ])
            assert inserted == 5
            assert await _torrent_seq(async_session) == seq + 5

        async with async_session.begin():
            seq = await _torrent_seq(async_session)
            assert await repo.add_all_or_ignore([
                torrent("known", 1), torrent("new", 1), torrent("new-unbound", None),
            ]) == 0
            assert await _torrent_seq(async_session) == seq

    async def test_get_by_bangumi_returns_torrents(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "Torrent 1",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "bangumi_id": 1,
            })
            await repo.create({
                "name": "Torrent 2",
                "url": "https://example.com/t2",
                "hash": "hash2",
                "bangumi_id": 1,
            })
            await repo.create({
                "name": "Torrent 3",
                "url": "https://example.com/t3",
                "hash": "hash3",
                "bangumi_id": 2,
            })
        
        async with async_session.begin():
            torrents = await repo.get_by_bangumi(1)
        
        assert len(torrents) == 2

    async def test_get_by_hash_returns_torrent(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "Torrent 1",
                "url": "https://example.com/t1",
                "hash": "abc123",
                "bangumi_id": 1,
            })
        
        async with async_session.begin():
            found = await repo.get_by_hash("abc123")
        
        assert found is not None
        assert found.hash == "abc123"

    async def test_get_by_rss_returns_torrents(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "Torrent 1",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "rss_id": 1,
            })
            await repo.create({
                "name": "Torrent 2",
                "url": "https://example.com/t2",
                "hash": "hash2",
                "rss_id": 2,
            })
        
        async with async_session.begin():
            torrents = await repo.get_by_rss(1)
        
        assert len(torrents) == 1
        assert torrents[0].name == "Torrent 1"

    async def test_get_unrenamed_returns_completed_without_renamed_at(self, async_session):
        repo = TorrentRepository(async_session)

        async with async_session.begin():
            bangumi_id = await _create_series_and_bangumi(async_session)
            await repo.create({
                "name": "Unrenamed",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "bangumi_id": bangumi_id,
                "state": TorrentState.COMPLETED,
                "downloaded": True,
                "renamed_at": None,
            })
            t2 = await repo.create({
                "name": "Renamed",
                "url": "https://example.com/t2",
                "hash": "hash2",
                "bangumi_id": bangumi_id,
                "state": TorrentState.COMPLETED,
                "downloaded": True,
            })
            await repo.mark_renamed(t2.id, 1)

        async with async_session.begin():
            unrenamed = await repo.get_unrenamed()

        assert len(unrenamed) == 1
        assert unrenamed[0].name == "Unrenamed"

    async def test_mark_renamed_sets_fields(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            torrent = await repo.create({
                "name": "Test",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "state": TorrentState.COMPLETED,
            })
            await repo.mark_renamed(torrent.id, 3, "/cloud/path")
        
        async with async_session.begin():
            updated = await repo.get_by_hash("hash1")
        
        assert updated.renamed_at is not None
        assert updated.renamed_file_count == 3
        assert updated.pikpak_cloud_path == "/cloud/path"

    async def test_check_new_by_hash_returns_new_torrents(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "Existing",
                "url": "https://example.com/t1",
                "hash": "existing_hash",
                "bangumi_id": 1,
            })
        
        hashes = ["existing_hash", "new_hash1", "new_hash2"]
        
        async with async_session.begin():
            new_hashes = await repo.check_new_by_hash(hashes, bangumi_id=1)
        
        assert "existing_hash" not in new_hashes
        assert "new_hash1" in new_hashes
        assert "new_hash2" in new_hashes

    async def test_check_new_by_hash_same_hash_different_bangumi_is_new(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "Bangumi 1",
                "url": "https://example.com/t1",
                "hash": "shared_hash",
                "bangumi_id": 1,
            })
        
        hashes = ["shared_hash"]
        
        async with async_session.begin():
            new_for_bangumi2 = await repo.check_new_by_hash(hashes, bangumi_id=2)
        
        assert "shared_hash" in new_for_bangumi2

    async def test_check_new_by_hash_null_hash_always_new(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "Existing NULL",
                "url": "https://example.com/t1",
                "hash": None,
                "bangumi_id": 1,
            })
        
        hashes = [None, "hash1"]
        
        async with async_session.begin():
            new_hashes = await repo.check_new_by_hash(hashes, bangumi_id=1)
        
        assert None in new_hashes
        assert "hash1" in new_hashes

    async def test_clear_rename_status_clears_fields(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            t1 = await repo.create({
                "name": "Bangumi 1 Torrent",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "bangumi_id": 1,
            })
            t2 = await repo.create({
                "name": "Bangumi 2 Torrent",
                "url": "https://example.com/t2",
                "hash": "hash2",
                "bangumi_id": 2,
            })
            await repo.mark_renamed(t1.id, 2, "/path1")
            await repo.mark_renamed(t2.id, 3, "/path2")
            
            await repo.clear_rename_status(bangumi_id=1)
        
        async with async_session.begin():
            t1_cleared = await repo.get_by_hash("hash1")
            t2_unchanged = await repo.get_by_hash("hash2")
        
        assert t1_cleared.renamed_at is None
        assert t1_cleared.renamed_file_count is None
        assert t1_cleared.pikpak_cloud_path == "/path1"
        
        assert t2_unchanged.renamed_at is not None
        assert t2_unchanged.renamed_file_count == 3

    async def test_get_by_id_returns_torrent(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            torrent = await repo.create({
                "name": "Test Torrent",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "bangumi_id": 1,
            })
            torrent_id = torrent.id
        
        async with async_session.begin():
            found = await repo.get_by_id(torrent_id)
        
        assert found is not None
        assert found.id == torrent_id
        assert found.name == "Test Torrent"

    async def test_get_by_id_returns_none_for_nonexistent(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            found = await repo.get_by_id(99999)
        
        assert found is None

    async def test_get_all_returns_all_torrents(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "Torrent 1",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "bangumi_id": 1,
            })
            await repo.create({
                "name": "Torrent 2",
                "url": "https://example.com/t2",
                "hash": "hash2",
                "bangumi_id": 2,
            })
            await repo.create({
                "name": "Torrent 3",
                "url": "https://example.com/t3",
                "hash": "hash3",
                "bangumi_id": 1,
            })
        
        async with async_session.begin():
            all_torrents = await repo.get_all()
        
        assert len(all_torrents) == 3

    async def test_get_by_bangumi_with_homepage_returns_torrent_with_homepage(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "No Homepage",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "bangumi_id": 1,
                "homepage": None,
            })
            await repo.create({
                "name": "Empty Homepage",
                "url": "https://example.com/t2",
                "hash": "hash2",
                "bangumi_id": 1,
                "homepage": "",
            })
            await repo.create({
                "name": "With Homepage",
                "url": "https://example.com/t3",
                "hash": "hash3",
                "bangumi_id": 1,
                "homepage": "https://mikan.me/Home/Episode/123",
            })
        
        async with async_session.begin():
            found = await repo.get_by_bangumi_with_homepage(1)
        
        assert found is not None
        assert found.name == "With Homepage"
        assert found.homepage == "https://mikan.me/Home/Episode/123"

    async def test_get_by_bangumi_with_homepage_returns_none_if_no_homepage(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "No Homepage",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "bangumi_id": 1,
                "homepage": None,
            })
        
        async with async_session.begin():
            found = await repo.get_by_bangumi_with_homepage(1)
        
        assert found is None

    async def test_get_unrenamed_hashes_returns_set_of_hashes(self, async_session):
        repo = TorrentRepository(async_session)

        async with async_session.begin():
            bangumi_id = await _create_series_and_bangumi(async_session)
            await repo.create({
                "name": "Unrenamed 1",
                "url": "https://example.com/t1",
                "hash": "HASH1",
                "bangumi_id": bangumi_id,
                "renamed_at": None,
            })
            await repo.create({
                "name": "Unrenamed 2",
                "url": "https://example.com/t2",
                "hash": "HASH2",
                "bangumi_id": bangumi_id,
                "renamed_at": None,
            })
            t3 = await repo.create({
                "name": "Renamed",
                "url": "https://example.com/t3",
                "hash": "HASH3",
                "bangumi_id": bangumi_id,
            })
            await repo.mark_renamed(t3.id, 1)

        async with async_session.begin():
            hashes = await repo.get_unrenamed_hashes()

        assert len(hashes) == 2
        assert "hash1" in hashes
        assert "hash2" in hashes
        assert "hash3" not in hashes

    async def test_get_unrenamed_hashes_excludes_null_hashes(self, async_session):
        repo = TorrentRepository(async_session)

        async with async_session.begin():
            bangumi_id = await _create_series_and_bangumi(async_session)
            await repo.create({
                "name": "No Hash",
                "url": "https://example.com/t1",
                "hash": None,
                "bangumi_id": bangumi_id,
            })
            await repo.create({
                "name": "Has Hash",
                "url": "https://example.com/t2",
                "hash": "hash1",
                "bangumi_id": bangumi_id,
            })
        
        async with async_session.begin():
            hashes = await repo.get_unrenamed_hashes()
        
        assert len(hashes) == 1
        assert "hash1" in hashes

    async def test_mark_downloaded_by_hash_marks_torrent_downloaded(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "Test Torrent",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "bangumi_id": 1,
                "downloaded": False,
            })
            rowcount = await repo.mark_downloaded_by_hash("hash1", 1)
        
        async with async_session.begin():
            torrent = await repo.get_by_hash("hash1")
        
        assert rowcount == 1
        assert torrent.downloaded is True

    async def test_mark_downloaded_by_hash_with_save_path(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "Test Torrent",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "bangumi_id": 1,
                "downloaded": False,
            })
            rowcount = await repo.mark_downloaded_by_hash("hash1", 1, "/cloud/path")
        
        async with async_session.begin():
            torrent = await repo.get_by_hash("hash1")
        
        assert rowcount == 1
        assert torrent.downloaded is True
        assert torrent.pikpak_cloud_path == "/cloud/path"

    async def test_mark_downloaded_by_hash_respects_bangumi_id(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "Bangumi 1",
                "url": "https://example.com/t1",
                "hash": "shared_hash",
                "bangumi_id": 1,
                "downloaded": False,
            })
            await repo.create({
                "name": "Bangumi 2",
                "url": "https://example.com/t2",
                "hash": "shared_hash",
                "bangumi_id": 2,
                "downloaded": False,
            })
            rowcount = await repo.mark_downloaded_by_hash("shared_hash", 1)
        
        async with async_session.begin():
            t1 = await repo.get_by_bangumi(1)
            t2 = await repo.get_by_bangumi(2)
        
        assert rowcount == 1
        assert t1[0].downloaded is True
        assert t2[0].downloaded is False

    async def test_delete_by_bangumi_deletes_torrents(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "Bangumi 1 Torrent 1",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "bangumi_id": 1,
            })
            await repo.create({
                "name": "Bangumi 1 Torrent 2",
                "url": "https://example.com/t2",
                "hash": "hash2",
                "bangumi_id": 1,
            })
            await repo.create({
                "name": "Bangumi 2 Torrent",
                "url": "https://example.com/t3",
                "hash": "hash3",
                "bangumi_id": 2,
            })
            
            await repo.delete_by_bangumi(1)
        
        async with async_session.begin():
            bangumi1_torrents = await repo.get_by_bangumi(1)
            bangumi2_torrents = await repo.get_by_bangumi(2)
        
        assert len(bangumi1_torrents) == 0
        assert len(bangumi2_torrents) == 1

    async def test_delete_by_rss_deletes_torrents(self, async_session):
        repo = TorrentRepository(async_session)
        
        async with async_session.begin():
            await repo.create({
                "name": "RSS 1 Torrent 1",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "rss_id": 1,
            })
            await repo.create({
                "name": "RSS 1 Torrent 2",
                "url": "https://example.com/t2",
                "hash": "hash2",
                "rss_id": 1,
            })
            await repo.create({
                "name": "RSS 2 Torrent",
                "url": "https://example.com/t3",
                "hash": "hash3",
                "rss_id": 2,
            })
            
            await repo.delete_by_rss(1)
        
        async with async_session.begin():
            rss1_torrents = await repo.get_by_rss(1)
            rss2_torrents = await repo.get_by_rss(2)
        
        assert len(rss1_torrents) == 0
        assert len(rss2_torrents) == 1

    # --- EXCLUDED state tests ---

    async def test_get_visible_by_bangumi_filters_excluded(self, async_session):
        repo = TorrentRepository(async_session)

        async with async_session.begin():
            await repo.create({
                "name": "Normal Torrent",
                "url": "https://example.com/t1",
                "hash": "hash_normal",
                "bangumi_id": 1,
            })
            await repo.create({
                "name": "",
                "url": "",
                "hash": "hash_excluded",
                "bangumi_id": 1,
                "downloaded": True,
                "state": TorrentState.EXCLUDED,
            })

        async with async_session.begin():
            all_torrents = await repo.get_by_bangumi(1)
            visible_torrents = await repo.get_visible_by_bangumi(1)

        assert len(all_torrents) == 2
        assert len(visible_torrents) == 1
        assert visible_torrents[0].hash == "hash_normal"

    async def test_get_visible_by_rss_filters_excluded(self, async_session):
        repo = TorrentRepository(async_session)

        async with async_session.begin():
            await repo.create({
                "name": "Normal Torrent",
                "url": "https://example.com/t1",
                "hash": "hash_normal",
                "rss_id": 1,
                "bangumi_id": 1,
            })
            await repo.create({
                "name": "",
                "url": "",
                "hash": "hash_excluded",
                "rss_id": 1,
                "bangumi_id": 2,
                "downloaded": True,
                "state": TorrentState.EXCLUDED,
            })

        async with async_session.begin():
            all_torrents = await repo.get_by_rss(1)
            visible_torrents = await repo.get_visible_by_rss(1)

        assert len(all_torrents) == 2
        assert len(visible_torrents) == 1
        assert visible_torrents[0].hash == "hash_normal"

    async def test_add_all_or_ignore_writes_excluded_state(self, async_session):
        repo = TorrentRepository(async_session)

        excluded = Torrent(
            name="",
            url="",
            hash="hash_excl",
            bangumi_id=1,
            downloaded=True,
            state=TorrentState.EXCLUDED,
        )

        async with async_session.begin():
            await repo.add_all_or_ignore([excluded])

        async with async_session.begin():
            torrent = await repo.get_by_hash("hash_excl")

        assert torrent is not None
        assert torrent.state == TorrentState.EXCLUDED
        assert torrent.downloaded is True
        assert torrent.name == ""

    async def test_exclude_hashes_updates_existing_and_inserts_missing(self, async_session):
        repo = TorrentRepository(async_session)

        async with async_session.begin():
            await repo.create({
                "name": "Visible Torrent",
                "url": "https://example.com/visible.torrent",
                "hash": "hash_visible",
                "rss_id": 1,
                "bangumi_id": 1,
                "downloaded": False,
            })

        async with async_session.begin():
            affected = await repo.exclude_hashes(
                ["hash_visible", "hash_missing", "hash_visible"],
                bangumi_id=1,
                rss_id=1,
            )

        async with async_session.begin():
            all_torrents = await repo.get_by_bangumi(1)
            visible_torrents = await repo.get_visible_by_bangumi(1)

        assert affected == 2
        assert len(all_torrents) == 2
        assert visible_torrents == []

        by_hash = {torrent.hash: torrent for torrent in all_torrents}
        assert by_hash["hash_visible"].state == TorrentState.EXCLUDED
        assert by_hash["hash_visible"].downloaded is True
        assert by_hash["hash_visible"].name == "Visible Torrent"
        assert by_hash["hash_missing"].state == TorrentState.EXCLUDED
        assert by_hash["hash_missing"].downloaded is True
        assert by_hash["hash_missing"].name == ""

    async def test_get_unrenamed_excludes_excluded_state(self, async_session):
        repo = TorrentRepository(async_session)

        async with async_session.begin():
            bangumi_id = await _create_series_and_bangumi(async_session)
            await repo.create({
                "name": "Unrenamed Torrent",
                "url": "https://example.com/t1",
                "hash": "hash_unrenamed",
                "bangumi_id": bangumi_id,
                "downloaded": True,
            })
            await repo.create({
                "name": "",
                "url": "",
                "hash": "hash_excluded",
                "bangumi_id": bangumi_id,
                "downloaded": True,
                "state": TorrentState.EXCLUDED,
            })

        async with async_session.begin():
            unrenamed = await repo.get_unrenamed()
            unrenamed_hashes = await repo.get_unrenamed_hashes()

        assert len(unrenamed) == 1
        assert unrenamed[0].hash == "hash_unrenamed"
        assert "hash_excluded" not in unrenamed_hashes
        assert "hash_unrenamed" in unrenamed_hashes

    async def test_clear_rename_status_skips_excluded(self, async_session):
        repo = TorrentRepository(async_session)
        from datetime import datetime, timezone

        async with async_session.begin():
            await repo.create({
                "name": "Normal Torrent",
                "url": "https://example.com/t1",
                "hash": "hash_normal",
                "bangumi_id": 1,
                "renamed_at": datetime.now(timezone.utc),
                "renamed_file_count": 3,
            })
            await repo.create({
                "name": "",
                "url": "",
                "hash": "hash_excluded",
                "bangumi_id": 1,
                "downloaded": True,
                "state": TorrentState.EXCLUDED,
            })

        async with async_session.begin():
            await repo.clear_rename_status(1)

        async with async_session.begin():
            normal = await repo.get_by_hash("hash_normal")
            excluded = await repo.get_by_hash("hash_excluded")

        assert normal.renamed_at is None
        assert excluded.state == TorrentState.EXCLUDED

    async def test_dedup_still_works_with_excluded(self, async_session):
        repo = TorrentRepository(async_session)

        excluded = Torrent(
            name="", url="", hash="hash_dedup", bangumi_id=1,
            downloaded=True, state=TorrentState.EXCLUDED,
        )
        normal = Torrent(
            name="Normal", url="https://example.com", hash="hash_dedup", bangumi_id=1,
        )

        async with async_session.begin():
            count1 = await repo.add_all_or_ignore([excluded])

        async with async_session.begin():
            count2 = await repo.add_all_or_ignore([normal])

        assert count1 == 1
        assert count2 == 0  # conflict: same hash+bangumi_id, skipped

        async with async_session.begin():
            torrent = await repo.get_by_hash("hash_dedup")

        assert torrent.state == TorrentState.EXCLUDED  # original stays

    async def test_delete_all_removes_all_torrents(self, async_session):
        repo = TorrentRepository(async_session)

        async with async_session.begin():
            await repo.create({
                "name": "Torrent 1",
                "url": "https://example.com/t1",
                "hash": "hash1",
                "bangumi_id": 1,
            })
            await repo.create({
                "name": "Torrent 2",
                "url": "https://example.com/t2",
                "hash": "hash2",
                "bangumi_id": 2,
            })

            await repo.delete_all()

        async with async_session.begin():
            all_torrents = await repo.get_all()

        assert len(all_torrents) == 0


@pytest.mark.integration
async def test_backfill_mikan_ids_persists_both(db_session):
    from module.domain.models.torrent import Torrent
    from module.repositories.torrent import TorrentRepository

    repo = TorrentRepository(db_session)
    t = Torrent(name="x", url="https://e.com", hash="abc", bangumi_id=None, rss_id=None)
    db_session.add(t)
    await db_session.flush()

    await repo.backfill_mikan_ids(t.id, mikan_bangumi_id=3906, mikan_subgroup_id=370)
    await db_session.refresh(t)
    assert t.mikan_bangumi_id == 3906
    assert t.mikan_subgroup_id == 370


@pytest.mark.anyio
class TestGetDownloadable:
    async def test_excludes_excluded_state_torrent(self, db_session):
        bangumi_id = await _create_series_and_bangumi(db_session)
        db_session.add_all([
            Torrent(bangumi_id=bangumi_id, name="a", url="u-a", hash="a"),
            Torrent(
                bangumi_id=bangumi_id, name="", url="u-b", hash="b",
                state=TorrentState.EXCLUDED,
            ),
        ])
        await db_session.flush()

        rows = await TorrentRepository(db_session).get_downloadable()

        assert [t.hash for t in rows] == ["a"]


class TestIsExcluded:
    def test_true_for_excluded_false_for_pending(self):
        assert TorrentRepository.is_excluded(Torrent(state=TorrentState.EXCLUDED))
        assert not TorrentRepository.is_excluded(Torrent(state=TorrentState.PENDING))


async def _two_groups_one_series(session) -> tuple[int, int]:
    """Two subtitle groups (bangumi) of one series; they share one Season folder."""
    s = Series(
        canonical_title="Shared", normalized_title="shared", season=1,
        root_path="/shared", pending_review=False,
    )
    session.add(s)
    await session.flush()
    ids = []
    for subgroup in (1, 2):
        b = Bangumi(
            group_name=f"G{subgroup}", rss_link="", series_id=s.id,
            mikan_subgroup_id=subgroup, active=True,
        )
        session.add(b)
        await session.flush()
        ids.append(b.id)
    return ids[0], ids[1]


async def _ownership(tracked):
    """Each tracked torrent, and whether its folder is the delete's or move's alone now."""
    return [(t, await tracked.owns_folder(t)) for t in tracked.torrents]


@pytest.mark.anyio
class TestSharedOwnershipGuards:
    """Deleting one subtitle group must never touch the other group's files."""

    async def test_hash_owned_by_sibling_bangumi_is_reported(self, async_session):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, b = await _two_groups_one_series(async_session)
            await repo.create({"name": "x", "hash": "shared", "bangumi_id": a})
            await repo.create({"name": "x", "hash": "shared", "bangumi_id": b})
            await repo.create({"name": "y", "hash": "own_a", "bangumi_id": a})

            assert await repo.get_hashes_owned_elsewhere(["shared", "own_a"], {a}) == {"shared"}
            # Deleting both groups in one batch: no outside owner left.
            assert await repo.get_hashes_owned_elsewhere(["shared", "own_a"], {a, b}) == set()

    async def test_excluded_sibling_row_is_not_an_owner(self, async_session):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, b = await _two_groups_one_series(async_session)
            await repo.create({"name": "x", "hash": "h1", "bangumi_id": a})
            await repo.create({
                "name": "", "hash": "h1", "bangumi_id": b,
                "state": TorrentState.EXCLUDED,
            })

            assert await repo.get_hashes_owned_elsewhere(["h1"], {a}) == set()

    async def test_path_shared_with_sibling_group(self, async_session):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, b = await _two_groups_one_series(async_session)
            await repo.create({
                "name": "a", "hash": "ha", "bangumi_id": a,
                "pikpak_cloud_path": "/shared/Season 1",
            })
            await repo.create({
                "name": "b", "hash": "hb", "bangumi_id": b,
                "pikpak_cloud_path": "/shared/Season 1/",
            })

            assert await repo.path_shared_with_others("/shared/Season 1", ["ha"]) is True
            assert await repo.path_shared_with_others("/shared/Season 1", ["ha", "hb"]) is False

    async def test_sibling_without_cloud_path_or_hash_counts(self, async_session):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, b = await _two_groups_one_series(async_session)
            await repo.create({
                "name": "a", "hash": "ha", "bangumi_id": a,
                "pikpak_cloud_path": "/shared/Season 1",
            })
            await repo.create({"name": "b", "hash": None, "bangumi_id": b})

            assert await repo.path_shared_with_others("/shared/Season 1", ["ha"]) is True

    async def test_torrent_in_subfolder_counts(self, async_session):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, b = await _two_groups_one_series(async_session)
            await repo.create({
                "name": "a", "hash": "ha", "bangumi_id": a,
                "pikpak_cloud_path": "/shared/Season 1",
            })
            await repo.create({
                "name": "b", "hash": "hb", "bangumi_id": b,
                "pikpak_cloud_path": "/shared/Season 1/extra",
            })

            assert await repo.path_shared_with_others("/shared/Season 1", ["ha"]) is True

    async def test_path_not_shared_when_only_deleted_hashes_and_excluded_rows(
        self, async_session
    ):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, b = await _two_groups_one_series(async_session)
            for h in ("ha1", "ha2"):
                await repo.create({
                    "name": h, "hash": h, "bangumi_id": a,
                    "pikpak_cloud_path": "/shared/Season 1",
                })
            # A filtered-out row of the other group has no files.
            await repo.create({
                "name": "", "hash": "hc", "bangumi_id": b, "downloaded": True,
                "state": TorrentState.EXCLUDED,
            })

            # Deleting both of A's hashes together: no other owner is left.
            assert await repo.path_shared_with_others("/shared/Season 1", ["ha1", "ha2"]) is False
            # Deleting only one of them: the other one still owns the folder.
            assert await repo.path_shared_with_others("/shared/Season 1", ["ha1"]) is True

    @pytest.mark.parametrize(
        "other_path",
        [
            "/downloads/Frieren/Season 1",
            "/downloads/ Frieren/Season 1",
            "/downloads//Frieren /Season 1/",
            "downloads/Frieren/Season 1/extra",
            "/downloads/ /Frieren/Season 1",
        ],
    )
    @pytest.mark.parametrize(
        "own_path", ["/downloads/ Frieren/Season 1", "/downloads/ Frieren"]
    )
    async def test_paths_pikpak_reads_as_one_folder_count_as_shared(
        self, async_session, own_path, other_path
    ):
        """PikPak strips each part of a path and drops empty parts, so these
        spell the same cloud folder (or one inside it)."""
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, b = await _two_groups_one_series(async_session)
            await repo.create({
                "name": "a", "hash": "ha", "bangumi_id": a,
                "pikpak_cloud_path": own_path,
            })
            await repo.create({
                "name": "b", "hash": "hb", "bangumi_id": b,
                "pikpak_cloud_path": other_path,
            })

            assert await repo.path_shared_with_others(own_path, ["ha"]) is True

    async def test_path_override_pikpak_reads_as_the_folder_counts(self, async_session):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, _ = await _two_groups_one_series(async_session)
            other = Series(
                canonical_title="Other", normalized_title="other", season=1,
                root_path="/other", pending_review=False,
            )
            async_session.add(other)
            await async_session.flush()
            b = Bangumi(
                group_name="G3", rss_link="", series_id=other.id,
                mikan_subgroup_id=3, active=True,
                path_override="/downloads/Frieren/Season 1",
            )
            async_session.add(b)
            await async_session.flush()
            await repo.create({
                "name": "a", "hash": "ha", "bangumi_id": a,
                "pikpak_cloud_path": "/downloads/ Frieren/Season 1",
            })
            await repo.create({"name": "b", "hash": "hb", "bangumi_id": b.id})

            assert await repo.path_shared_with_others(
                "/downloads/ Frieren/Season 1", ["ha"]
            ) is True

    async def test_a_folder_holding_another_series_folder_is_shared(self, async_session):
        """A whole-folder trash of ``/downloads/Frieren`` would take the
        other series' Season folder along."""
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, _ = await _two_groups_one_series(async_session)
            other = Series(
                canonical_title="Other", normalized_title="other", season=1,
                root_path="/other", pending_review=False,
            )
            async_session.add(other)
            await async_session.flush()
            b = Bangumi(
                group_name="G3", rss_link="", series_id=other.id,
                mikan_subgroup_id=3, active=True,
            )
            async_session.add(b)
            await async_session.flush()
            await repo.create({
                "name": "a", "hash": "ha", "bangumi_id": a,
                "pikpak_cloud_path": "/downloads/Frieren",
            })
            await repo.create({
                "name": "b", "hash": "hb", "bangumi_id": b.id,
                "pikpak_cloud_path": "/downloads/ Frieren /Other/Season 1",
            })

            assert await repo.path_shared_with_others("/downloads/Frieren", ["ha"]) is True

    async def test_a_folder_with_a_similar_name_is_not_shared(self, async_session):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, b = await _two_groups_one_series(async_session)
            await repo.create({
                "name": "a", "hash": "ha", "bangumi_id": a,
                "pikpak_cloud_path": "/downloads/Frieren/Season 1",
            })
            await repo.create({
                "name": "b", "hash": "hb", "bangumi_id": b,
                "pikpak_cloud_path": "/downloads/Frieren/Season 10",
            })

            assert await repo.path_shared_with_others(
                "/downloads/Frieren/Season 1", ["ha"]
            ) is False


@pytest.mark.anyio
class TestTrackedTorrents:
    """What callers hand the downloader instead of letting it read the DB."""

    async def test_tracked_keeps_rows_with_a_hash_and_a_save_path(self, async_session):
        rows = [
            Torrent(name="a", hash="AA", pikpak_cloud_path="/s/Season 1"),
            Torrent(name="b", hash="bb", pikpak_cloud_path=None),
            Torrent(name="c", hash=None, pikpak_cloud_path="/s/Season 1"),
        ]

        assert TorrentRepository.tracked(rows) == [
            TrackedTorrent(hash="aa", save_path="/s/Season 1"),
        ]

    async def test_tracked_by_hashes_reads_the_row_get_by_hash_picks(self, async_session):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, b = await _two_groups_one_series(async_session)
            await repo.create({"name": "x", "hash": "h1", "bangumi_id": a})
            await repo.create({
                "name": "x", "hash": "h1", "bangumi_id": b,
                "pikpak_cloud_path": "/shared/Season 1",
            })

            picked = await repo.get_by_hash("h1")
            assert await repo.tracked_by_hashes(["h1", "missing"]) == [
                TrackedTorrent(hash="h1", save_path=picked.pikpak_cloud_path),
            ]

    async def test_tracked_with_ownership_owns_only_an_unshared_folder(self, async_session):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, b = await _two_groups_one_series(async_session)
            await repo.create({
                "name": "a", "hash": "ha", "bangumi_id": a,
                "pikpak_cloud_path": "/shared/Season 1",
            })
            await repo.create({
                "name": "b", "hash": "hb", "bangumi_id": b,
                "pikpak_cloud_path": "/shared/Season 1",
            })

            alone = await _ownership(await repo.tracked_with_ownership(["ha"]))
            together = await _ownership(await repo.tracked_with_ownership(["ha", "hb"]))

        assert alone == [(TrackedTorrent("ha", "/shared/Season 1"), False)]
        assert together == [
            (TrackedTorrent("ha", "/shared/Season 1"), True),
            (TrackedTorrent("hb", "/shared/Season 1"), True),
        ]

    async def test_ownership_sees_a_torrent_saved_into_the_folder_after_it_was_built(
        self, async_session
    ):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            a, b = await _two_groups_one_series(async_session)
            await repo.create({
                "name": "a", "hash": "ha", "bangumi_id": a,
                "pikpak_cloud_path": "/shared/Season 1",
            })
            tracked = await repo.tracked_with_ownership(["ha"])
            before = await _ownership(tracked)
            await repo.create({
                "name": "b", "hash": "hb", "bangumi_id": b,
                "pikpak_cloud_path": "/shared/Season 1",
            })
            after = await _ownership(tracked)

        assert before == [(TrackedTorrent("ha", "/shared/Season 1"), True)]
        assert after == [(TrackedTorrent("ha", "/shared/Season 1"), False)]

    async def test_row_without_bangumi_never_owns_its_folder(self, async_session):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            await repo.create({
                "name": "a", "hash": "ha", "bangumi_id": None,
                "pikpak_cloud_path": "/loose/Season 1",
            })

            assert await _ownership(await repo.tracked_with_ownership(["ha"])) == [
                (TrackedTorrent("ha", "/loose/Season 1"), False),
            ]

    async def test_record_moved_points_the_row_at_the_new_folder(self, async_session):
        repo = TorrentRepository(async_session)
        async with async_session.begin():
            bangumi_id = await _create_series_and_bangumi(async_session)
            torrent = await repo.create({
                "name": "a", "hash": "ha", "bangumi_id": bangumi_id,
                "pikpak_cloud_path": "/old/Season 1",
            })

            await repo.record_moved(["ha", "unknown"], "/new/Season 2")

            assert torrent.pikpak_cloud_path == "/new/Season 2"
