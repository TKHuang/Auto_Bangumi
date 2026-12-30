---
name: mikan-resolution
description: "Model-check (TLA+) how one RSS torrent goes through the Mikan episode-page cache, the pending-resolution queue and bangumi and torrent creation, with the RSS refresh, the enrichment retry job, the page's Retry and the manual resolve interleaving. Use before and after changing a file in its model/covers.txt."
---

# Mikan resolution and the pending queue (TLA+)

## Keeping the model true

- `Finalize` clears `queued` on every branch, as `finalize_resolved_item` does. Model any new way out that skips the removal; `ResolvedLeavesQueue` will break.
- `drain` stands for the retry job and the page's Retry: both go through `resolve_pending_row`, one at a time per feed. Model a caller that skips the feed's lock as a process of its own.
- Check every enqueue and remove of the queue, and every write of `parse_status`.
- A rule that newly fails is a bug until shown otherwise: replay the path with `drain_pending` and a fake resolver on a test database.

## Not covered

- More than one info_hash.
- The bangumi's pending-review torrent rows.
- Identity resolution (`resolve_series_for_rss`).
- Poster caching and the rate limiter.
