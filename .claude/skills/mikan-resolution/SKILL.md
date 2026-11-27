---
name: mikan-resolution
description: Model-check (TLA+) how one RSS torrent goes through the Mikan episode-page cache (parse_status), the pending_torrent_enrichment queue, and bangumi/torrent creation, with the RSS pipeline and the enrichment retry job interleaving. Use before and after changing mikan/resolver.py, services/pipeline/rss_pipeline.py _process_item / finalize_resolved_item, scheduler/jobs/enrichment_retry.py, services/pending_enrichment.py, or api/v1/pending_resolution.py.
---

# Mikan resolution and the pending queue (TLA+)

A torrent the RSS refresh cannot bind to a Mikan show waits in `pending_torrent_enrichment`. That queue is the Dashboard's "pending" count and the pending-resolution page. This model checks the cache and the queue through every interleaving of the refresh pipeline, the retry job, and the manual resolve.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `ResolvedLeavesQueue` | A torrent Mikan has resolved leaves the pending queue once nothing is working on it. | The pending page and count show torrents that are done; the retry job resolves them again every tick. |
| `NonMikanNeverRefetched` | A page found not to be a Mikan episode page is never fetched again. | Wasted Mikan requests against the shared rate limiter. |

## Run

```sh
scripts/formal/check.sh mikan-resolution
```

About 3 seconds. Exit 0 means every rule ended as `model/MikanResolution.expected` says. Read every result with the `/statechart` skill: give it `model/MikanResolution.tla`, `model/chart/MikanResolution.cfg` and `model/view.mjs`.

## Known findings (current code)

None. `ResolvedLeavesQueue` had two paths, both fixed:

- `finalize_resolved_item` returned early for an item its bangumi's filter excludes (and for a new bangumi held for review) before removing the queue row. It now removes the row after every outcome `_persist_resolved_item` decides.
- The refresh pipeline and `drain_pending` could work on the same torrent at once: the pipeline's fetch failed, the drain resolved and removed the row, then the pipeline queued it again. Both now take the feed's lock (`shared_rss_locks().try_acquire`) and skip when it is held; the drain commits each row before it releases the lock.

## What the model covers

| Model action | Code |
|---|---|
| `RefreshSeesItem`, `Unresolved(pipe)` | `services/pipeline/rss_pipeline.py` `RssPipeline._process_item`: drop a globally filtered unresolved item, else `PendingEnrichmentService.enqueue` (insert or ignore) |
| `DrainPicksRow`, `Unresolved(drain)` | `scheduler/jobs/enrichment_retry.py` `drain_pending` -> `mark_attempted` |
| `Resolve` (`NonMikanAnswersFromCache`) | `mikan/resolver.py` `MikanResolver.resolve`: cached `ok` / `non_mikan` answer without a fetch; fetch error -> `failed`; no ref on the page -> `non_mikan` |
| `Finalize` | `rss_pipeline.py` `finalize_resolved_item` (new bangumi; existing bangumi whose filter excludes returns early; else torrent + remove) |
| `ManualResolve` | `api/v1/pending_resolution.py` `resolve_pending` |

Sync commit: `51503c70719256dc3625bb997609326f8b3ca03c` (2026-11-27).

## Does my change touch this?

```sh
git diff --stat 51503c70719256dc3625bb997609326f8b3ca03c -- \
  backend/src/module/mikan/resolver.py backend/src/module/services/pipeline/rss_pipeline.py \
  backend/src/module/scheduler/jobs/enrichment_retry.py backend/src/module/services/pending_enrichment.py \
  backend/src/module/api/v1/pending_resolution.py backend/src/module/repositories/mikan_ref.py
```

Look for each `return` in `finalize_resolved_item`, every enqueue and remove of the queue, and every write of `parse_status`.

## Keeping the model true

- The two processes hold different locks (the per-feed rss lock and `_enrichment_retry_lock`), so they interleave step by step. If they start sharing a lock, add it as a constant.
- `Finalize` clears `queued` on every branch, as `finalize_resolved_item` does. A new early return that skips the removal must be modeled, and `ResolvedLeavesQueue` will break.
- A rule that newly fails is a bug until shown otherwise: read the path with `/statechart`, then replay it with `drain_pending` and a fake resolver on a test database. Never weaken a rule.
- After you confirm the model describes the code at a new commit, write that commit as the sync commit above.

## Not covered

One info_hash. The manual retry endpoint (`retry_pending`) is left out: it leaves a resolved row queued on purpose ("awaiting pipeline integration"), and the retry job then picks it up. Not modeled: the bangumi's pending-review torrent rows, identity resolution (`resolve_series_for_rss`), poster caching, and the rate limiter.
