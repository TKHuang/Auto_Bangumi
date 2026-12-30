---
name: mikan-resolution
description: "Model-check (TLA+) how one RSS torrent goes through the Mikan episode-page cache, the pending-resolution queue and bangumi and torrent creation, with the RSS refresh, the enrichment retry job, the page's Retry and the manual resolve interleaving. Use before and after changing a file in its model/covers.txt."
---

# Mikan resolution and the pending queue (TLA+)

## Keeping the model true

- `Turn` and `ManualResolve` clear `queued` whenever the show is known. Model any new way out that skips the removal; `ResolvedLeavesQueue` will break.
- `Outcome` is `store_in_card` (`services/pipeline/rss_pipeline.py`) and `Sendable` is `get_sendable` (`repositories/torrent.py`), written apart on purpose: `AnswerIsTrue` compares what the owner is told with what the refresh sends. Change each only with its own code.
- `cache = "owner"` is the show the owner named. No later answer of Mikan replaces it.
- `drain` stands for the retry job and the page's Retry: both go through `resolve_pending_row`, one at a time per feed. Model a caller that skips the feed's lock as a process of its own.
- Check every enqueue and remove of the queue, and every write of `parse_status`.
- A rule that newly fails is a bug until shown otherwise: replay the path with `drain_pending` and a fake resolver on a test database.

## Not covered

- More than one info_hash.
- A row the downloader already has: `stored` then means it was sent before.
- Identity resolution (`resolve_series_for_rss`).
- Poster caching and the rate limiter.
