import pytest
from sqlalchemy import select, text

from module.domain.models import Torrent, TorrentState
from module.domain.models.bangumi import Bangumi
from module.domain.models.series import Series
from module.domain.value_objects import TrackedTorrent
from module.repositories.torrent import TorrentRepository
from tests.feed_rows import save_feeds


async def _torrent_seq(session) -> int:
    seq = (await session.execute(text(
        "SELECT seq FROM sqlite_sequence WHERE name = 'torrent'"
    ))).scalar()
    return seq or 0


@pytest.mark.anyio
class TestTorrentRepository:
    @pytest.fixture(autouse=True)
    async def owners(self, async_session):
        """Feeds and cards 1 and 2."""
        async with async_session.begin():
            await save_feeds(async_session, 1, 2)
            async_session.add(Series(
                id=1, canonical_title="Test", normalized_title="test", season=1,
                root_path="/test", pending_review=False,
            ))
            await async_session.flush()
            async_session.add_all(
                Bangumi(id=card, group_name=f"G{card}", rss_link="", series_id=1, active=True)
                for card in (1, 2))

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
                name=f"{hash_}-{bangumi_id}", url=f"https://x.test/{hash_}".lower(), hash=hash_,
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
            assert inserted == 4, "a link with no hash is one release too"
            assert await _torrent_seq(async_session) == seq + 4

        async with async_session.begin():
            seq = await _torrent_seq(async_session)
            assert await repo.add_all_or_ignore([
                torrent("known", 1), torrent("new", 1), torrent("new-unbound", None), torrent(None, 1),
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
