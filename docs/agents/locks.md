# The change queue, the downloader lane and feed reservations

Paths are under `backend/src/module/`. The rules, the lock order and the guard are in the docstring of `concurrency/mutation.py`; a change that reads the network before it writes follows `concurrency/seen.py`.

- The queue and the lane replaced the per-bangumi, per-hash, per-series and activation locks. Do not add a lock per row again.
- Do not undo a submit after the fact instead of waiting for the lane: the downloader matches tasks by hash, so the undo also removes a task the user or another subscription added for that hash meanwhile.

## A show being relocated

- An open RELOCATE op holds its series, not a lock: read `relocating_series(session)` in the same queue turn as the write it guards.
- Any new change that deletes a card or its files, merges it or undoes its merge asks `held_answer` or `refuse_held` (`services/download_removal.py`) in its queue turn, before any downloader or Mikan call: 409 `relocating` while a RELOCATE moves the show, 409 `op_in_flight` while another unfinished ledger op holds a file or an episode of it.

## Removing downloads

- Never delete a task or trash a file first and write the rows after. The turn that takes the card away or turns it off (`removing`) also writes what has to go outside (`decide_removal`); `finish_removal` and the ticks do it. The rules are in the docstring of `services/download_removal.py`.
- A new path that sends or looks up a hash in qBittorrent runs `finish_downloader_removals` for that hash first, or it takes over a torrent that is about to be deleted.

## A loop of submits

- Take one queue turn per item, so a WebUI change waits for one item at most, never for a whole refresh.
- Per item: read the row again, submit, write the row and commit before the next submit (`_trigger_downloads` in `scheduler/jobs/rss_refresh.py`). Do not save the writes for the end: the rest of the loop would miss what the WebUI changed meanwhile, and one failed write would lose every row.
- Store the torrent rows before anything is sent for them, and never undo a submit: what did not arrive waits and is sent again. With qBittorrent `send` (`services/download_submit.py`) commits the row as on its way before the add, and `confirm_sent` marks it downloaded only once the downloader holds the torrent.
- A write after an outside call changes a row only when it is still the row it was made for (id, hash and bangumi).
- A rollback expires every ORM object in the session. Copy the values the loop reads, or read them again.
