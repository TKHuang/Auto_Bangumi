# Re-subscribe keeps "Recreating" in the database

Status: resolved
Blocked by: none

Rules: `FeedNotStuck` (replayed) and `RefreshWaitsForRecreate` (not replayed; ISSUE 12 of the February dataflow audit, now under Known findings in `.claude/skills/rss-feed-recreate/SKILL.md`), rss-feed-recreate.

Paths:
1. `collector.subscribe` commits `"Recreating"` with the new bangumi (`services/collector.py:431`) and writes `"Success"` at :493. A restart or a cancelled task in between (`except Exception` does not catch `CancelledError`) leaves `"Recreating"`. Nothing clears it, and `rss_refresh.py:385` skips the feed forever.
2. `run_refresh_once` copies `last_status` once per run (`_Feed.of`, :380), and `"Recreating"` is invisible before the commit at :431. A refresh can process the feed during a recreate and write `"Success"` over it.

Cause (one for both): `"Recreating"` is an in-process "someone is working on this feed" flag stored in a durable, shared place. It outlives the process, and the refresh reads a stale copy.

## Change

- [x] New `concurrency/feed_lock.py`: one `asyncio.Lock` per rss id, the same shape as `bangumi_locks` (the app runs one uvicorn worker).
- [x] `subscribe` holds the feed lock for its whole run, outside the `bangumi_locks` it already takes. It no longer writes `"Recreating"`.
- [x] `run_refresh_once` checks the lock right before each feed: skip it when held (as today), otherwise hold it while processing that feed. Lock order everywhere: feed lock, then bangumi locks.
- [x] Alembic data migration: `last_status = 'Recreating'` -> `NULL` (unknown; the next refresh writes the real status), so a database stuck today recovers on upgrade.
- [x] `CLAUDE.md`: add the feed lock and the lock order. Close ISSUE 12.

Rejected: clearing `"Recreating"` at startup. It fixes path 1 only, and the next refresh still reads a stale copy (path 2).

## Observable result

A restart during a re-subscribe no longer stops the feed's updates; the next refresh processes it. A refresh never writes over a running re-subscribe.

## Verify

- [x] Regression tests (fail before): (1) a `"Recreating"` row and a fresh process: the refresh processes the feed. (2) the replay for path 2: refresh lists feeds, subscribe starts, refresh reaches the feed; assert it skips. If (2) does not fail before the fix, fix the model instead and say so.
- [x] Migration test: upgrade a DB with a `"Recreating"` row; downgrade is a no-op.
- [x] Model: replace the stored status with a lock that a restart clears; both rules -> `pass`.
- [x] `scripts/formal/check.sh` exit 0; full backend suite green.
- [x] Live (`verify` skill): re-subscribe a feed, restart the backend mid-way, confirm the feed refreshes again. One PikPak login per run.

## Answer

Changed from the plan: no new `feed_lock.py`. `concurrency/rss_lock.py` already had the per-feed `RssLockRegistry` that `RssPipeline.run_for_feed` takes; it gained `hold()` and one shared instance `shared_rss_locks()`. `collector.subscribe` holds the feed's lock for its whole run and no longer writes "Recreating"; the refresh dropped its stale `last_status` check, and `run_for_feed` skips a held feed (`skipped_locked`, no status write). Health reads the shared registry. Migration `0013_clear_recreating_status` sets stuck rows to NULL. Tests: `TestRecreateHoldsTheFeedLock` (both failed before: `('Recreating', True) != (None, True)`, and `skipped_locked` False — so `RefreshWaitsForRecreate` is now replayed, not only inferred), `test_0013_clears_only_recreating`. Model rewritten around `feedLock` (a restart frees it); all four rules pass; a restart that keeps the lock, or a refresh that ignores it, fails them. Live: dev DB at 0013; two subscribes ended `Success`; `/health/concurrency` shows `rss_id 1 held false`; a manual refresh processed the feed.
