# The change queue, the downloader lane and feed reservations

Paths are under `backend/src/module/`. The rules, the lock order and the guard are in the docstring of `concurrency/mutation.py`; a change that reads the network before it writes follows `concurrency/seen.py`.

- The queue and the lane replaced the per-bangumi, per-hash, per-series and activation locks. Do not add a lock per row again.
- Do not undo a submit after the fact instead of waiting for the lane: the downloader matches tasks by hash, so the undo also removes a task the user or another subscription added for that hash meanwhile.

## A show being relocated

- An open RELOCATE op holds its series, not a lock: read `relocating_series(session)` in the same queue turn as the write it guards.
- Any new change that deletes a card or its files, merges it or undoes its merge refuses a relocating card with 409 `relocating` (`relocating_cards_of`, `refuse_relocating` in `services/relocate.py`) in its queue turn, before any downloader or Mikan call.

## A loop of submits

- Take one queue turn per item, so a WebUI change waits for one item at most, never for a whole refresh.
- Per item: read the row again, submit, write the row and commit before the next submit (`_trigger_downloads` in `scheduler/jobs/rss_refresh.py`). Do not save the writes for the end: the rest of the loop would miss what the WebUI changed meanwhile, one failed write would lose every row, and a second submit of the same hash would find no saved path.
- The write marks a row only when it is still downloadable and still the same row (id, hash and bangumi).
- A rollback expires every ORM object in the session. Copy the values the loop reads, or read them again.
