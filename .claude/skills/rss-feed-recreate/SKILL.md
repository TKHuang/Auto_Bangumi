---
name: rss-feed-recreate
description: Model-check (TLA+) an RSS feed's last_status and its in-memory feed lock while the user re-subscribes it (recreate) and the scheduled refresh runs, including an app restart at any step. Use before and after changing services/collector.py SeasonCollectorService.subscribe / _mark_rss_error, scheduler/jobs/rss_refresh.py run_refresh_once, services/pipeline/rss_pipeline.py run_for_feed, concurrency/rss_lock.py, repositories/rss.py update_status / set_status, or how the WebUI shows last_status.
---

# RSS feed recreate status (TLA+)

`rssitem.last_status` is a free string: `None`, `"Success"` or `"Error"` (older versions also stored `"Recreating"`; migration 0013 clears it). A re-subscribe holds the feed's in-memory lock from `concurrency/rss_lock.py` (`shared_rss_locks().hold`), and the refresh pipeline skips a feed whose lock is held (`try_acquire`). This model checks the status and the lock through every order of re-subscribe, refresh, and restart.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `FeedNotStuck` | When no re-subscribe is running, the feed is not marked as being recreated. | The refresh skips the feed forever; the WebUI shows nothing, because it shows only `Success` and `Error`. |
| `RefreshWaitsForRecreate` | The refresh adds no torrents to a feed while it is being recreated. | The refresh and the recreate work on the same feed at once. Bangumi locks still stop duplicate submits. |
| `FailedRecreateShowsError` | After a re-subscribe fails, the feed shows Error until a later refresh. | A failed re-subscribe looks fine. |

## Run

```sh
scripts/formal/check.sh rss-feed-recreate
```

About 3 seconds. Exit 0 means every rule ended as `model/RssFeedRecreate.expected` says. Read every result with the `/statechart` skill: give it `model/RssFeedRecreate.tla`, `model/chart/RssFeedRecreate.cfg` and `model/view.mjs`. The chart config sets `RefreshRacesSubscribe = FALSE`, so a refresh starts only while no re-subscribe runs, and checks only `FeedNotStuck` and `FailedRecreateShowsError`. The view hides restarts outside a re-subscribe. For the `RefreshWaitsForRecreate` path, run `/statechart` with `model/RssFeedRecreate.cfg` plus its INVARIANT lines.

## Known findings (current code)

None. Both earlier findings came from storing `"Recreating"` in the database and were fixed by the feed lock:

- `FeedNotStuck`: a restart or a cancelled task during a re-subscribe used to leave `"Recreating"` committed, and every later refresh skipped the feed. The lock lives in memory, so a restart frees it; migration 0013 clears rows an older version left stuck.
- `RefreshWaitsForRecreate`: the refresh read a copy of `last_status` taken when it listed the feeds, and the recreate committed `"Recreating"` late, so a refresh could process the feed during a recreate (replayed: `run_for_feed` ran while `subscribe` was downloading). `run_for_feed` now finds the feed's lock held and skips it. `backend/docs/dataflow-sync-issues.md` ISSUE 12.

## What the model covers

| Model action | Code |
|---|---|
| `SubStart` | `services/collector.py` `subscribe`: `async with shared_rss_locks().hold(rss_id)` |
| `SubCommitRows` | `subscribe` commit of the new bangumi rows (no status write) |
| `SubFinish` | `set_status("Success")`, commit, lock released |
| `SubFail` | `except` -> `undo_submitted`, `_mark_rss_error` (`"Error"`, commit), lock released |
| `RefreshListsFeeds` | `scheduler/jobs/rss_refresh.py` `run_refresh_once`: `get_enabled()`, `_Feed.of` |
| `RefreshLocks` / `RefreshPipelineDone` | `RssPipeline.run_for_feed`: `try_acquire(rss_id)`, `skipped_locked` when held (no status write); else process the items, commit, release |
| `RefreshFetchFails` / `RefreshDone` | `update_status("Error", ...)` before the pipeline / `update_status("Success", None)` after it |
| `Restart` | process stop; uncommitted work rolls back; the in-memory lock is gone |

Sync commit: `51503c70719256dc3625bb997609326f8b3ca03c` (2026-11-27).

## Does my change touch this?

```sh
git diff --stat 51503c70719256dc3625bb997609326f8b3ca03c -- \
  backend/src/module/services/collector.py backend/src/module/scheduler/jobs/rss_refresh.py \
  backend/src/module/services/pipeline/rss_pipeline.py backend/src/module/concurrency/rss_lock.py \
  backend/src/module/repositories/rss.py webui/src/pages/index/rss.vue
```

Search the diff for `last_status`, `set_status`, `update_status`, `try_acquire`, `hold(` and `"Recreating"`, and for any new commit inside `subscribe`.

## Keeping the model true

- Each action is one commit, one read or one lock step. If `subscribe` gains or loses a commit, or the refresh takes or releases the feed lock elsewhere, add or remove a step.
- Never store a "being recreated" mark in the database again: a restart leaves it behind (`FeedNotStuck`).
- A rule that newly fails is a bug until shown otherwise: read the path with `/statechart`, then replay it (a test that stops `subscribe` by raising `CancelledError` from a patched step works for the restart). Never weaken a rule.
- After you confirm the model describes the code at a new commit, write that commit as the sync commit above.

## Not covered

One feed, one re-subscribe at a time, at most one restart. Not modeled: what the recreate does to bangumi and tasks (see `torrent-download-locks`), the eps completion and downloads the refresh runs after the pipeline (bangumi locks guard them), and the WebUI's `autoDeleteOnCancel`.
