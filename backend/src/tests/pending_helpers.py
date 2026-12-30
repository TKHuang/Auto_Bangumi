"""Resolve a queued torrent the way the WebUI does: naming the queued row
it showed (``rss_id`` and ``first_seen_at``)."""
from module.services.pending_enrichment import PendingEnrichmentService
from module.services.pending_resolve import resolve_with_mikan_url, seen_pending


async def resolve_as_seen(session, info_hash, mikan_bangumi_url, title, season=1):
    """``resolve_with_mikan_url`` for the row queued under ``info_hash`` now
    (a row that is gone names nothing, so the resolve finds nothing)."""
    row = await PendingEnrichmentService(session).get(info_hash)
    seen = seen_pending(row) if row is not None else {"expect_rss_id": -1, "expect_first_seen_at": ""}
    return await resolve_with_mikan_url(session, info_hash, mikan_bangumi_url, title, season, **seen)
