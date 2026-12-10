# The change queue, the downloader lane and feed reservations

Read this before you change code that writes a bangumi rule, a series, a feed or its binding, a torrent row, a pending item, the merge history, a version slot (`episode_slot`, `slot_member`, `version_swap`) or the file ledger (`torrent_manifest`, `manifest_entry`, `download_attempt`, `cloud_file`, `official_target`, `ledger_op`, `ledger_step`, `legacy_bind_candidate`), or that adds, deletes, moves or renames a downloader task or file. Paths are under `backend/src/module/`. The design is in the docstring of `concurrency/mutation.py`; the `torrent-download-locks`, `rss-feed-recreate`, `bangumi-lifecycle` and `stale-view` skills model it.

AutoBangumi has one owner and one process: one uvicorn worker runs the app and the scheduler on one event loop. The per-bangumi, per-hash, per-series and activation locks of earlier versions are gone; the queue and the lane below replace them. Do not add a lock per row again.

## The change queue: `mutation()`

Every change waits in one queue, one `asyncio.Lock` per event loop. A change is any write of the tables above or any downloader call that changes tasks or files: every HTTP route that writes, the scheduled refresh, the collector, merge and undo, enable and disable, subscribe and revive, unsubscribe and bury, the feed edit and the pending resolve.

- The reads that decide, the write and its commit run in one queue turn. Never check, leave the queue, and write later.
- Enter it through `serialized(session)`. It commits what the session read before it waits (no SQLite write may be pending while another change needs the write lock). Inside it every ORM SELECT refreshes the rows it returns (`populate_existing`, while nothing is pending), so a row loaded before the wait shows what is committed now.
- Turns are short and never hold a network call. A loop takes one turn per item (`_trigger_downloads` in `scheduler/jobs/rss_refresh.py`, the pipeline's `finalize`, the renamer per bangumi), so a WebUI change waits for one item at most, never for a whole refresh (`tests/test_concurrency/test_queue_latency.py`).
- `mutation()` is re-entrant within one asyncio task, so a service that holds it can call another that takes it; a task it spawns waits.
- A task cancelled while it waits to take the queue (back) never releases a turn another task holds: only the holder releases (`_Queue.release`).

## The downloader lane: `downloader_lane()`

Every change that adds, deletes, moves or renames a downloader task or file holds the lane from the read that decides the call through the write that records it.

- Inside the lane the change takes short queue turns and hands the queue back for each downloader call (`outside_queue(session)`, with `DOWNLOADER_TIMEOUT`; a timeout counts as "not confirmed"). The WebUI's database-only changes (an edit, an enable, a resolve, a poster) go on while PikPak answers (`tests/test_concurrency/test_slow_downloader_latency.py`: a 10 s PikPak call, the WebUI waited 25 ms at most). Another downloader change waits for the lane.
- `yielding(downloader, session)` wraps a downloader so that every call hands the queue back (renamer, version swaps).
- Recording that a task is downloaded or moved, and moving or deleting torrent rows that stand for tasks (merge, undo, recreate, delete, re-download), happens only in the lane. So a delete that reads in the lane which hashes it owns sees every task another path could add meanwhile.
- A lane change names the cards it works on (`downloader_lane(cards=)`, or `changing(session, cards=, downloader=)`). Another change of those cards (`serialized(session, cards=)`, `cards_free`) waits until it is done, so an edit never lands between a save's file move and its write. Changes of other cards do not wait.
- Never await the downloader with a write pending: read, commit, call the downloader, then make a short write and commit. SQLite has one write lock, and a WebUI write that waits for it past `busy_timeout` fails with `database is locked`. A downloader that answers a delete with False raises `DownloaderRefused`: keep the rows and the card, answer 502, and let the owner retry.
- Do not undo a submit after the fact instead of waiting: the downloader matches tasks by hash, so the undo also removes a task the user or another subscription added for that hash meanwhile.

## A show being relocated

With the file ledger a card edit of title, season, year or offset opens one RELOCATE op of the series (`services/relocate.py`, `docs/agents/series-and-season.md`). It holds the lane only while it opens the op: the op then runs in the ledger tick, and the series is held by the op itself, not by a lock. `relocating_series(session)` (the series of every unfinished RELOCATE) is that hold; read it in the same queue turn as the write it guards.

- The tidy leaves a relocating series alone (`TidyService.tidy`, `_read`): its new downloads wait in the inbox until the op commits or rolls back.
- A change that deletes the card or its files, merges it or undoes its merge refuses a relocating card with 409 `relocating` in its queue turn, before any downloader call: `delete_rule(s)`, `disable_rule(s)` with files, `bury_rule` (and `unsubscribe_card` before it calls Mikan), an unsubscribe that deletes a feed with its cards' files (`subscription._stop_feed`), `merge` and `undo`, `delete_feed(s)` with or without files (`refuse_relocating`, also in `delete_feed_of`'s own turn: the delete takes the card's episode slots either way) and a recreate (`collector._read_old_cards`). A disable that keeps the files and a database-only edit go on. Add the same check to any new change of that kind (`bangumi-lifecycle` `MovingCardKept`).
- A second location edit of the show answers 409 `relocating` (`stale-view` `OneMoveAtATime`).

## Lock order

A feed's reservation (`rss_lock`), then a Mikan show (`subscription._one_show`), then the lane, then the queue. Taking the lane while holding the queue raises: it would wait for a lane holder that waits for the queue.

## Network results: `look` and `still`

A change that reads the network before it writes (the refresh and the pipeline, a backfill, a season collect, a poster, `add_feed`'s download) uses `concurrency/seen.py`: `look(session, feeds=, cards=, series=)` before the call, the call outside both locks with `NETWORK_TIMEOUT`, then `still(session, seen)` in the queue turn that acts on it. When a row moved, drop the result (answer 409 or report it) and change nothing local. Ids are never handed out twice (`sqlite_autoincrement`, migration `0017_ids_never_reused`), so a row that went and came back cannot pass for the one that was read.

## A loop of submits

A loop of submits does this per item: read the row again, submit, write the row and commit before the next submit (`_trigger_downloads`). Do not save the writes for the end. If you do, the rest of the loop never sees what the WebUI changed meanwhile (disable, re-download, move), one failed write loses every row, and a second submit of the same hash finds no saved path.

- The write marks a row only when it is still downloadable and is the same row (id, hash and bangumi), so it cannot overwrite such a change.
- A rollback expires every ORM object in the session. Copy the values the loop reads, or read them again.
- A row whose `pikpak_cloud_path` names another folder than its bangumi's (a merge undo moved it back after a submit whose record write was lost) is not submitted blind. `_settle_other_folder` asks `held_hashes`. It records that folder when the hash is held, and otherwise clears the folder in its own commit before the submit.

## Feed reservations

A feed's in-memory lock in `concurrency/rss_lock.py` (`shared_rss_locks()`) is a reservation, not a guard for writes.

- `collector.subscribe` (a re-subscribe, which deletes and re-creates the feed's cards) holds it with `hold(rss_id)` to the end.
- `RssPipeline.run_for_feed` and `drain_pending` (per row) call `try_acquire` and skip the feed or row while it is held, so a refresh never runs half of a recreate.
- Take it before the lane and the queue. Never wait for it inside the queue; `try_acquire` is fine.
- The registry keeps a lock only while someone holds or waits for it (`KeyedLocks`, `concurrency/keyed_locks.py`), so no lock outlives its event loop.
- Nothing about a recreate is stored in the database (`last_status` is never `"Recreating"`), so a restart cannot leave a feed skipped.

The other locks left are job dedupe (`rename_lock`, the refresh and enrichment locks, all `try_acquire`) and the Mikan poster's per-file lock.

## The guard

`install_mutation_guard()` (installed by `database/engine.py`) checks the rules inside an HTTP request (`CheckedRequests` middleware in `main.py`) or a scheduled job (`checked_entry` in `scheduler/engine.py`): a flush or ORM write of the tables above outside the queue, and a downloader method marked `@downloader_change` outside the lane, or `@downloader_read` / `@downloader_change` inside the queue (qBittorrent, PikPak, the test cloud). With `AB_STRICT_MUTATIONS` set (the tests set it) it raises `MutationOutsideLock`. In production it logs a warning and keeps it for the WebUI (`queue_warnings()`, returned by `GET /api/v1/status` and listed on the log page), and the owner's action goes on. Startup work before the scheduler (`episode_backfill`) runs outside it.
