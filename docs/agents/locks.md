# The change queue, the downloader lane and feed reservations

Paths are under `backend/src/module/`. The rules, the lock order and the guard are in the docstring of `concurrency/mutation.py`; a change that reads the network before it writes follows `concurrency/seen.py`.

- The queue and the lane replaced the per-bangumi, per-hash, per-series and activation locks. Do not add a lock per row again.
- Do not undo a submit after the fact instead of waiting for the lane: the downloader matches tasks by hash, so the undo also removes a task the user or another subscription added for that hash meanwhile.

## A show being relocated

- An open RELOCATE op holds its series, not a lock: read `relocating_series(session)` in the same queue turn as the write it guards.
- Any new change that deletes a card or its files, merges it or undoes its merge asks `held_answer` or `refuse_held` (`services/download_removal.py`) in its queue turn, before any downloader or Mikan call, whether the files stay or go: 409 `relocating` while a RELOCATE moves the show, 409 `op_in_flight` while another unfinished ledger op holds a file or an episode of it, and with qBittorrent 409 `swap_in_flight` while a version swap of the show is past `requested`.

## Removing downloads

- Never delete a task or trash a file first and write the rows after. The turn that takes the card away or turns it off (`removing`) also writes what has to go outside (`decide_removal`); `finish_removal` and the ticks do it. The rules are in the docstring of `services/download_removal.py`.
- A new path that sends or looks up a hash in qBittorrent runs `finish_downloader_removals` for that hash first, or it takes over a torrent that is about to be deleted. A torrent that has to go stays in `downloader_removal` until no add can bring it any more, or until it is there for a row that wants it (`DownloaderRemovalRepository.wanted`); while such a row is on its way it is only suspended (`_sent_again`), so a refused or lost send owes it again by itself. A turn that decides a removal must therefore take its rows out of `DOWNLOADING` (`put_away`, `queue_again`, leave out or delete them), or the removal never runs.
- Whether an add may still bring a torrent is in `downloader_add` and nowhere else (`DownloaderAddRepository`): never read it from the state or the age of a torrent row. `mark_sending` writes it before the add. That the torrent is there ends the wait only when it was the only add; of several one may still land, so those end by `FETCH_GRACE` alone.
- Another card has a torrent too when it downloaded or sent it, or when its next send takes it (`get_hashes_owned_elsewhere`, the one rule for a removal, a new download and a switch). One that only lists it, because its filter rejects it or it is off, does not hold it, and neither does one that put the release away. The turn that keeps a torrent for another card also makes it that card's (`hand_over`): a card that only waited to send it would otherwise leave it to nobody when it goes too.
- A removal takes only a torrent that is AutoBangumi's (`HeldTorrent.ours`, by the folders its row names; `docs/agents/downloader.md`), and the answer says what stayed. One on a disk that is away stays owed until the disk is seen, and keeps back no removal on another disk (`_reachable`): which disk is read from qBittorrent and the files written down, never from the folders the row names.
- With qBittorrent a turn that takes files, torrents, episode slots or swaps away holds the lane (`removing(takes=True)`), also when it keeps the files.
- A time limit ends the wait for a qBittorrent call, not the call. Every call that changes something goes through `_change` (`services/downloader/qbittorrent.py`), which keeps the lane until the call has ended; without it a late delete takes the download sent after it.
- A turn that owes the removal of a torrent to download it again also checks that a send would take its row (`queue_for_owner`), and rolls back when none would: "download again" never deletes what nothing replaces. Owe it before the row is queued: until then the row names the folder its torrent is in.
- A card deleted or a release left out with its files kept still owes the removal of a torrent on its way (`files=False`, `leave_out`): no card would have it when it arrives. A disabled card keeps its download.

## After the turn that decides

- What a committed change still needs from outside is on a row, never only in the request: torrents that wait or were sent, `downloader_add`, `downloader_removal`, `mikan_command`, and `Bangumi.read_owed` for the first read of a subscribed or activated card's own feed. The refresh or a tick finishes it from there, whatever stopped the request.
- Once the change is committed, a later failure is part of the answer, not an error: say what is saved and what is still open (`RSSEngine.first_read`).
- The turn that finishes such work clears its row. A feed that gave no answer, or a page that is no feed (`FeedUnread`), is not an empty feed and clears nothing.

## A loop of submits

- Take one queue turn per item, so a WebUI change waits for one item at most, never for a whole refresh.
- The turn that marks a row as sent reads it again, after the downloader said what it holds: a disable that keeps the files, a deselect and an edit of the folder do not wait for the lane.
- Per item: read the row again, submit, write the row and commit before the next submit (`_trigger_downloads` in `scheduler/jobs/rss_refresh.py`, `_send` in `services/download_submit.py`). Do not save the writes for the end: the rest of the loop would miss what the WebUI changed meanwhile, and one failed write would lose every row.
- Store the torrent rows before anything is sent for them, and never undo a submit: what did not arrive waits and is sent again. With qBittorrent `send` (`services/download_submit.py`) commits the row as on its way before the add, and `confirm_sent` marks it downloaded only once the downloader holds the torrent.
- A write after an outside call changes a row only when it is still the row it was made for (id, hash and bangumi).
- A rollback expires every ORM object in the session. Copy the values the loop reads, or read them again.
