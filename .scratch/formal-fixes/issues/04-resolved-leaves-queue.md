# A resolved torrent that its filter rejects stays queued forever

Status: resolved
Blocked by: none

Rule: `ResolvedLeavesQueue` (mikan-resolution).

Path (replayed): Mikan is unreachable, the pipeline queues the torrent. Later `drain_pending` resolves it. `finalize_resolved_item` returns early (existing bangumi whose filter excludes it, `services/pipeline/rss_pipeline.py:234`; new bangumi created as pending review, :215) before `PendingEnrichmentService.remove` at :248. Every tick resolves it again.

Cause: the queue row is removed only on the success path. `domain/models/pending_enrichment.py` says a resolved row is deleted.

## Change

- [x] Remove the queue row on every outcome `finalize_resolved_item` decides (created, matched, excluded, pending review), in one place, so a new branch cannot skip it. A failure (exception) still keeps the row for retry.

## Observable result

The pending-resolution list empties once Mikan answers, and the retry job stops re-resolving filtered torrents.

## Verify

- [x] Regression test (fails before): queue a torrent, make the bangumi filter exclude it, run `drain_pending` with a resolver that answers; assert the queue is empty. Second case: new bangumi + global filter.
- [x] Model: make every decided branch of the finalize action remove the row; `ResolvedLeavesQueue` -> `pass`.
- [x] `scripts/formal/check.sh` exit 0; full backend suite green.
- [x] Live: the pending-resolution page (`api/v1/pending_resolution.py`) shows the count; check it once with the `verify` skill if a dev feed can produce the case, else rely on the test.

## Answer

Two paths. (1) `finalize_resolved_item` now calls `_persist_resolved_item` and then removes the queue row for every decided outcome. (2) After (1) the checker found a second path: the refresh pipeline's fetch failed while `drain_pending` resolved and removed the row, then the pipeline queued it again. `drain_pending` now `try_acquire`s the feed's lock per row (the pipeline holds it) and commits each row before releasing; a held feed leaves the row for the next tick. Tests: `test_drain_removes_a_resolved_row_that_the_bangumi_filter_excludes`, `test_a_resolved_globally_filtered_item_leaves_the_queue`, `test_drain_skips_a_row_whose_feed_the_refresh_is_processing`, each failed before. Model: `Finalize` clears `queued` on every branch; pipe and drain exclude each other; `ResolvedLeavesQueue` pass, and putting the early return back fails it.
