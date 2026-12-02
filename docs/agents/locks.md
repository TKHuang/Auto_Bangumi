# Submits, bangumi locks and feed locks

Read this before you change code that submits, deletes or moves downloader tasks, moves torrent rows between bangumi, or takes a bangumi or feed lock. Paths are under `backend/src/module/`. The `torrent-download-locks` and `rss-feed-recreate` skills model these rules.

The base rule is in `backend/AGENTS.md`: never await the downloader with a write pending.

## A loop of submits

A loop of submits does this per item: read the row again, submit, write the row and commit before the next submit (`_trigger_downloads` in `scheduler/jobs/rss_refresh.py`). Do not save the writes for the end. If you do, the rest of the loop never sees what the WebUI changed meanwhile (disable, re-download, move), one failed write loses every row, and a second submit of the same hash finds no saved path.

- The write marks a row only when it is still downloadable and is the same row: same id, hash and bangumi, because SQLite reuses a deleted row's id. So it cannot overwrite such a change.
- A rollback expires every ORM object in the session. Copy the values the loop reads, or read them again.
- A row whose `pikpak_cloud_path` names another folder than its bangumi's (a merge undo moved it back after a submit whose record write was lost) is not submitted blind. `_settle_other_folder` asks `held_hashes`. It records that folder when the hash is held, and otherwise clears the folder in its own commit before the submit.

## Bangumi locks

The refresh holds the bangumi's lock (`bangumi_locks` in `concurrency/bangumi_lock.py`) from that re-read through the commit. The lock is in-process: the app runs as one uvicorn worker.

Every path that deletes or moves a bangumi's downloader tasks takes the same locks before it reads the tasks it acts on. So it waits for at most one submit in flight, sees it recorded, and acts on its task. These paths are:

- `bangumi_rules` disable and delete with files;
- a bangumi update whose title, season or year value changes;
- an RSS delete with files in `rss_feeds`;
- the recreate in `collector.subscribe`.

The other paths that submit, delete or move a bangumi's tasks, or move its torrent rows, also hold the lock from a fresh read through the commit:

- `RSSEngine.download_bangumi` (backfill, activate pending, episode completion, add RSS, subscribe). It fetches the feed first, then locks, and submits nothing for a bangumi disabled meanwhile.
- `redownload_torrent`: the torrent's bangumi and the one it is added for, in one call.
- The merge (`bangumi_merge.merge_and_commit`): winner and loser, only when the loser has torrent rows.
- Its undo (`bangumi_merge.undo_and_commit`): winner and loser, only when the merge moved or dropped torrent rows.
- A `PATCH /series` title change: every bangumi of the series without `path_override`, read again under the locks. Only those are renamed.

Rules for every path that locks:

- A read before the lock only picks the ids. Read the rows again inside the lock with `fresh=True` (`populate_existing`), because the session keeps the rows it loaded before the wait.
- `asyncio.Lock` is not re-entrant. Never call one of these paths while you hold a bangumi lock.
- Take several locks only through one `bangumi_locks(ids)` call, which sorts the ids. Never enter it with an SQLite write pending.

A path that touches no task takes no lock and never waits for the downloader: a disable or delete that keeps the files, an edit that leaves the folder as it is, a series edit that keeps the title, a merge whose loser has no rows, and an undo of such a merge. The refresh still records a submit that the downloader accepted after such a disable. Do not undo that submit afterwards: the downloader matches tasks by hash, so the undo also removes a task that the user or another subscription added for that hash meanwhile.

## Feed locks

One feed's work is serialized by its in-memory lock in `concurrency/rss_lock.py` (`shared_rss_locks()`).

- `collector.subscribe` (a re-subscribe) waits for it with `hold(rss_id)` and keeps it to the end.
- `RssPipeline.run_for_feed` and `drain_pending` (per row, through its commit) call `try_acquire` and skip the feed or row while the lock is held.
- Nothing about a recreate is stored in the database (`last_status` is never `"Recreating"`), so a restart cannot leave a feed skipped.
- Take the feed lock before any bangumi lock, never the other way round.
