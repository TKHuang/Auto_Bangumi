"""enrichment_retry scheduled job tests."""
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select

from module.mikan.parser import MikanRef
from module.scheduler.jobs.enrichment_retry import drain_pending


async def _seed_rss(db_session):
    from module.domain.models.rss import RSSItem
    # URL encodes Mikan identity so resolve_series_for_rss can derive ids.
    db_session.add(
        RSSItem(
            id=1,
            name="X",
            url="https://mikanani.me/RSS/Bangumi?bangumiId=99&subgroupid=7",
            aggregate=False,
            parser="mikan",
        )
    )
    await db_session.flush()


@pytest.mark.integration
async def test_drain_with_empty_queue_is_noop(db_session):
    resolver = MagicMock()
    resolver.resolve = AsyncMock()

    summary = await drain_pending(db_session, mikan_resolver=resolver)

    assert summary == {"attempted": 0, "resolved": 0, "still_pending": 0}
    resolver.resolve.assert_not_called()


@pytest.mark.integration
async def test_drain_calls_resolver_per_pending_item(db_session):
    await _seed_rss(db_session)
    from module.services.pending_enrichment import PendingEnrichmentService
    svc = PendingEnrichmentService(db_session)
    await svc.enqueue(info_hash="h1", raw_name="x", homepage="u1",
                      url="m1", rss_id=1, published_at=None)
    await svc.enqueue(info_hash="h2", raw_name="y", homepage="u2",
                      url="m2", rss_id=1, published_at=None)
    await db_session.commit()

    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=None)

    summary = await drain_pending(db_session, mikan_resolver=resolver)

    assert summary["attempted"] == 2
    assert summary["resolved"] == 0
    assert summary["still_pending"] == 2
    assert resolver.resolve.await_count == 2


@pytest.mark.integration
async def test_drain_records_error_on_resolver_exception(db_session):
    await _seed_rss(db_session)
    from module.services.pending_enrichment import PendingEnrichmentService
    svc = PendingEnrichmentService(db_session)
    await svc.enqueue(info_hash="h1", raw_name="x", homepage="u",
                      url="m", rss_id=1, published_at=None)
    await db_session.commit()

    resolver = MagicMock()
    resolver.resolve = AsyncMock(side_effect=ConnectionError("503"))

    summary = await drain_pending(db_session, mikan_resolver=resolver)
    assert summary["still_pending"] == 1
    pending = await svc.list_pending()
    assert pending[0].attempt_count == 1
    assert "ConnectionError" in pending[0].last_error or "503" in pending[0].last_error


@pytest.mark.integration
async def test_drain_resolved_creates_bangumi_and_removes_row(db_session):
    """Resolved items create Series + Bangumi + Torrent and drop the pending row."""
    await _seed_rss(db_session)
    from module.services.pending_enrichment import PendingEnrichmentService

    svc = PendingEnrichmentService(db_session)
    await svc.enqueue(
        info_hash="h", raw_name="[G] Show 01", homepage="https://mikanani.me/Home/Episode/h",
        url="magnet:?xt=urn:btih:h", rss_id=1, published_at=None,
    )
    await db_session.commit()

    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=MikanRef(
        mikan_bangumi_id=99, mikan_subgroup_id=7,
        canonical_title="Show", poster_url=None,
    ))

    summary = await drain_pending(db_session, mikan_resolver=resolver)

    assert summary["resolved"] == 1
    assert summary["still_pending"] == 0
    # Pending row was deleted on success.
    assert await svc.list_pending() == []

    # Exactly one Bangumi + one Torrent were created.
    from module.domain.models.bangumi import Bangumi
    from module.domain.models.torrent import Torrent
    bangumi_count = (await db_session.execute(select(func.count(Bangumi.id)))).scalar()
    torrent_count = (await db_session.execute(select(func.count(Torrent.id)))).scalar()
    assert bangumi_count == 1
    assert torrent_count == 1


@pytest.mark.integration
async def test_drain_resolved_reuses_existing_bangumi(db_session):
    """Two pending rows for same (series, subgroup) share one Bangumi row."""
    await _seed_rss(db_session)
    from module.services.pending_enrichment import PendingEnrichmentService

    svc = PendingEnrichmentService(db_session)
    await svc.enqueue(
        info_hash="hA", raw_name="[G] Show 01", homepage="https://mikanani.me/Home/Episode/hA",
        url="magnet:?xt=urn:btih:hA", rss_id=1, published_at=None,
    )
    await svc.enqueue(
        info_hash="hB", raw_name="[G] Show 02", homepage="https://mikanani.me/Home/Episode/hB",
        url="magnet:?xt=urn:btih:hB", rss_id=1, published_at=None,
    )
    await db_session.commit()

    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=MikanRef(
        mikan_bangumi_id=99, mikan_subgroup_id=7,
        canonical_title="Show", poster_url=None,
    ))

    summary = await drain_pending(db_session, mikan_resolver=resolver)

    assert summary["resolved"] == 2
    assert await svc.list_pending() == []

    from module.domain.models.bangumi import Bangumi
    from module.domain.models.torrent import Torrent
    assert (await db_session.execute(select(func.count(Bangumi.id)))).scalar() == 1
    assert (await db_session.execute(select(func.count(Torrent.id)))).scalar() == 2


@pytest.mark.integration
async def test_drain_removes_a_resolved_row_that_the_bangumi_filter_excludes(db_session):
    """A resolved item is decided even when its bangumi's filter rejects it,
    so it leaves the queue instead of being resolved again every tick."""
    await _seed_rss(db_session)
    from module.domain.models.bangumi import Bangumi
    from module.domain.models.torrent import Torrent
    from module.services.pending_enrichment import PendingEnrichmentService

    svc = PendingEnrichmentService(db_session)
    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=MikanRef(
        mikan_bangumi_id=99, mikan_subgroup_id=7,
        canonical_title="Show", poster_url=None,
    ))
    await svc.enqueue(
        info_hash="hA", raw_name="[G] Show 01", homepage=None,
        url="magnet:?xt=urn:btih:hA", rss_id=1, published_at=None,
    )
    await db_session.commit()
    await drain_pending(db_session, mikan_resolver=resolver)
    bangumi = (await db_session.execute(select(Bangumi))).scalar_one()
    bangumi.filter = "02"
    await svc.enqueue(
        info_hash="hB", raw_name="[G] Show 02", homepage=None,
        url="magnet:?xt=urn:btih:hB", rss_id=1, published_at=None,
    )
    await db_session.commit()

    await drain_pending(db_session, mikan_resolver=resolver)

    hashes = (await db_session.execute(select(Torrent.hash))).scalars().all()
    assert ([r.info_hash for r in await svc.list_pending()], hashes) == ([], ["ha"])


@pytest.mark.integration
async def test_a_resolved_globally_filtered_item_leaves_the_queue(db_session):
    """A new bangumi created for review from a globally filtered item is a
    decided outcome too; a queued row for that hash goes."""
    await _seed_rss(db_session)
    from module.services.pending_enrichment import PendingEnrichmentService
    from module.services.pipeline.rss_pipeline import FeedItem, finalize_resolved_item

    svc = PendingEnrichmentService(db_session)
    await svc.enqueue(
        info_hash="hC", raw_name="[G] Show 01-12 合集", homepage=None,
        url="magnet:?xt=urn:btih:hC", rss_id=1, published_at=None,
    )
    await db_session.commit()
    item = FeedItem(
        info_hash="hC", raw_name="[G] Show 01-12 合集", homepage=None,
        url="magnet:?xt=urn:btih:hC", rss_id=1, published_at=None,
        rss_link="https://mikanani.me/RSS/Bangumi?bangumiId=99&subgroupid=7",
        parsed_title="Show", parsed_season=1, parsed_poster=None,
        globally_filtered=True, global_filter_matches=("合集",),
    )

    await finalize_resolved_item(
        db_session, item=item, mikan_ref=MikanRef(
            mikan_bangumi_id=99, mikan_subgroup_id=7,
            canonical_title="Show", poster_url=None,
        ),
    )
    await db_session.commit()

    assert await svc.list_pending() == []


@pytest.mark.integration
async def test_drain_skips_a_row_whose_feed_the_refresh_is_processing(db_session):
    """The refresh pipeline holds the feed's lock while it resolves the same
    torrent. A drain that resolved and removed the row meanwhile would see
    the pipeline queue it again; the drain leaves the row to the next tick."""
    await _seed_rss(db_session)
    from module.concurrency.rss_lock import shared_rss_locks
    from module.services.pending_enrichment import PendingEnrichmentService

    svc = PendingEnrichmentService(db_session)
    await svc.enqueue(
        info_hash="h", raw_name="[G] Show 01", homepage=None,
        url="magnet:?xt=urn:btih:h", rss_id=1, published_at=None,
    )
    await db_session.commit()
    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=MikanRef(
        mikan_bangumi_id=99, mikan_subgroup_id=7,
        canonical_title="Show", poster_url=None,
    ))

    refreshing = await shared_rss_locks().try_acquire(1)
    try:
        during = await drain_pending(db_session, mikan_resolver=resolver)
    finally:
        refreshing.release()
    after = await drain_pending(db_session, mikan_resolver=resolver)

    assert (during["resolved"], resolver.resolve.await_count, after["resolved"]) == (0, 1, 1)
    assert await svc.list_pending() == []


@pytest.mark.integration
async def test_drain_goes_on_after_a_row_that_cannot_be_stored(db_session, monkeypatch):
    """The failed row is rolled back and stays queued; the rows after it are
    resolved in the same run."""
    await _seed_rss(db_session)
    from module.repositories.torrent import TorrentRepository
    from module.services.pending_enrichment import PendingEnrichmentService

    svc = PendingEnrichmentService(db_session)
    for info_hash in ("h1", "h2"):
        await svc.enqueue(
            info_hash=info_hash, raw_name="[G] Show 01", homepage=None,
            url=f"magnet:?xt=urn:btih:{info_hash}", rss_id=1, published_at=None,
        )
    await db_session.commit()
    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=MikanRef(
        mikan_bangumi_id=99, mikan_subgroup_id=7,
        canonical_title="Show", poster_url=None,
    ))
    store = TorrentRepository.create_or_ignore

    async def refuse_h1(self, data):
        if data["hash"] == "h1":
            raise RuntimeError("disk full")
        return await store(self, data)

    monkeypatch.setattr(TorrentRepository, "create_or_ignore", refuse_h1)

    summary = await drain_pending(db_session, mikan_resolver=resolver)

    assert summary == {"attempted": 2, "resolved": 1, "still_pending": 1}
    (left,) = await svc.list_pending()
    await db_session.refresh(left)
    assert (left.info_hash, left.attempt_count, left.last_error) == (
        "h1", 1, "finalize_failed: RuntimeError: disk full",
    )


@pytest.mark.integration
async def test_drain_counts_a_row_that_went_meanwhile_as_attempted_only(db_session):
    await _seed_rss(db_session)
    from module.services.pending_enrichment import PendingEnrichmentService

    svc = PendingEnrichmentService(db_session)
    await svc.enqueue(
        info_hash="h", raw_name="[G] Show 01", homepage=None,
        url="magnet:?xt=urn:btih:h", rss_id=1, published_at=None,
    )
    await db_session.commit()

    async def removed(info_hash):
        await svc.remove(info_hash)
        await db_session.commit()

    resolver = MagicMock()
    resolver.resolve = AsyncMock(side_effect=removed)

    summary = await drain_pending(db_session, mikan_resolver=resolver)

    assert summary == {"attempted": 1, "resolved": 0, "still_pending": 0}
