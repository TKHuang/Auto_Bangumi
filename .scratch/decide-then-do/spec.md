# Decide, then do

Status: in-progress
Source: the owner's request of 2026-12-30 to repair every core data-flow and control-flow hole from first principles, and the two audits of `e80e798c` (`audit-path-downloader.md`, `audit-cloud-and-mikan.md` beside this file; findings are cited as P1-P18 and C1-C15).

## Root cause

What the owner decided lives only inside one HTTP request. The request changes the outside first (a downloader, PikPak, Mikan) and writes the database afterwards. A timeout, a crash or another write in between leaves the two apart, the answer says something untrue, and nothing finishes the job. The same habit put two facts into one column (`path_override`: "the owner's choice" and "where the last move went"; `downloaded`: "was sent" and "is there") and let things that only look alike speak for each other (a hash, a file name).

## Principles

1. **Decide, then do.** One queue turn writes what is wanted and what is still owed outside, and commits. The answer describes that turn, so it is always true.
2. **One finisher per outside system.** It compares what is wanted with what it observes and does the difference. It runs right after the turn and on every tick, and may die anywhere. It records only what it read back: an answered call is not a done effect.
3. **Identity, not resemblance.** A PikPak task speaks only for the attempt that holds its task id. A file is its file id. A hash says nothing about who owns a file. An episode number is read from the torrent's own file names, never from a name AutoBangumi gave.
4. **One fact per field.**

## Measured on real qBittorrent 4.6.7, 5.1.4 and 5.3.2 (2026-12-30)

| Call | What happens |
|---|---|
| `torrents_info` | has no `files` key, on any version. Files come from `torrents_files(hash)`: `index`, `name`, `size`, `progress` |
| `torrents_add` | 4.6 and 5.1: `"Ok."`, or `"Fails."` for a duplicate or a bad URL. 5.3: a `TorrentsAddedMetadata` with `added_torrent_ids`, `success_count`, `pending_count`, `failure_count`; a duplicate raises `Conflict409Error` |
| `torrents_rename_file` onto a name another torrent holds in the same folder | answers None on every version. **4.6 and 5.1 overwrite the other torrent's file on disk (data loss).** 5.3 leaves both files and does not rename |
| `torrents_rename_file` with an old path that is gone | `Conflict409Error: No such file` (not a name conflict) |
| `torrents_set_location` | answers None at once; state `moving` with the old `save_path`, then the new `save_path`. An unwritable path raises `Conflict409Error: Cannot make save path` |
| `torrents_export` | the `.torrent` with its original file names, also after a rename |
| `torrents_delete` of an unknown hash | answers None |
| `content_layout="NoSubFolder"` | not a value qBittorrent knows (`NoSubfolder` is): a pack keeps its root folder |

## The design

### A. The show's folder and names with qBittorrent (P6-P11, P15, P18, items 5 and 6)

- The rule is what is wanted. `series.root_path`, title and season, and the card's offset are written by the edit in one queue turn, with no downloader call, lane or rename lock. A title or year edit writes `series.root_path` (as RELOCATE does) and clears `path_override`. Nothing writes `path_override` any more. A stored pin that equals the derived folder of its card is turned into `root_path`; any other stays as it is.
- The series is the unit: the edit marks every torrent of every card of the series `rename_status = stale` when it was named (`renamed_at` stays: the episode is still there to watch) and `pending` when it was not. Merge and undo do the same for the rows they move between series.
- The edit re-keys the episode slots in the same turn (season, offset), keeping active, pinned, held and lineage members. It is refused 409 while a version swap of the series is past `requested`; a `requested` one is cancelled (reconcile starts it again).
- One settle step per show, in the lane, owns every move and rename: observe the torrents and their files, move those in another folder, wait while `moving`, rename those in place, observe again, and record `done` only for what reads as wanted. A torrent the downloader does not hold has nothing to settle and is recorded `done` when it was named before.
- Never rename onto a name any other torrent holds in that folder, whatever its category: the settle orders the renames so a name is free before it is taken (an offset shift), and what stays taken by a file that is not moving is a `conflict`.
- Episode numbers come from the torrent's own file names (`torrents_export`, by index).
- A version swap waits while its slot's active file is `stale`, and while the release it switches to is held in another folder.
- One verdict says whether a rule's versions are managed; `can_switch` and the swap both ask it.

### B. Removing downloads (C1-C4, P3-P5, P13)

- Deleting a card or feed, disabling with files, burying and re-creating write the card change and the removal in one turn, then run the removal. A removal that is not finished finishes on a tick. The answer says what that turn did: the card is gone (or off), and how many files are still on their way out. It never says files were kept because the outside was slow.
- Every such change, with or without files, is refused 409 `op_in_flight` in that turn while an unfinished op holds a slot or a file of the cards, as `relocating` is today.
- **PikPak.** The removal is a PURGE opened in that turn by the cards' torrent ids, never by hash, before the rows go.
  - What the op may touch is frozen when it opens: `ledger_step.scope` keeps, for a file the owner once confirmed, the season scope it was confirmed in and the paths of its rules (`approved_scope` reads rows the delete takes away). For any other file the frozen `from_parent_id` is the place, and its folder must be under the library or the inbox. The executor reads neither the file's placement now nor the slot to decide this.
  - A claimed file keeps its placement when its slot or member goes (`ledger_slot_release` as `ledger_member_release` does). When the op commits, a file it skipped and whose member is gone is released (`gone`, no slot), so no episode stays occupied by a file nobody owns.
  - An attempt that is still live is taken off its torrent in the same turn: `torrent_id = NULL`, `unwanted = true`. So a row that is wanted again gets an attempt of its own, and the old one can neither answer for it nor block it. An unwanted attempt that was surely never sent is `abandoned` at once. Any other goes on as usual until its task has stopped writing; the turn that ends it (`complete`, `failed`, `abandoned`) opens a PURGE for the files it recorded. An unwanted attempt that never ends is listed under Needs you.
- **qBittorrent.** The removal is a `downloader_removal` row per hash no other card holds. The finisher deletes the torrent with its files, reads back that both are gone, then drops the row. It runs before the same hash is looked up or submitted again.
- Disabling with files queues again (`downloaded`, `renamed_at` and the rename status reset) only the rows whose files this removal takes. A release the owner rejected, deselected or held, a refused collection and a release another one replaced stay as they are.

### C. A download speaks only for itself (C10, C11, item 7)

- With PikPak a row's status is its newest attempt's: its state, refined only by the task with that attempt's `pikpak_task_id`. The hash match stays only for rows from before the ledger (no attempt and a file or task of their own).
- Queueing a row again starts a new download from that turn on: no older attempt writes `renamed_at`, `downloaded` or a rename status on a row that waits (`downloaded = false`) or has a newer attempt. One function decides it for every writer.
- What is playable is read from the official file, not from the newest attempt: a failed re-download never hides the episode that is there.
- The homepage scan and the season collector use the same identities.

### D. Collections (C9, C13, item 1)

- One turn writes the whole decision about a stopped collection: it checks the pack against what the owner saw, abandons its attempts, then opens the PURGE of the files to trash. The episodes of the pack that keep REJECT semantics get their op in that turn too.
- Files the ledger had not recorded are recorded first, and only those proven to be the download's own (`Pack.holds`). Any other file is shown as the owner's and no later PURGE takes it.
- What stays is `inbox` under an `abandoned` attempt. The version center lists every such file (last known name, size, folder, show, episode) and offers to trash it. No new table.

### E. Ledger (C5, C6, C12, C14, C15, items 2 and 3)

- An op has one purpose, told by `op_kinds` from what the op stores (a RESTORE with an attempt is a take-back, one with `legacy_swap_id` is the old swap's) and given to the page. No page or service guesses it from the steps. No migration.
- RELOCATE's move-back has its own words.
- While a RELOCATE is unfinished its new identity (`normalized_title`, season, cour of a series without a Mikan id) is taken: the lookup that would create another series with it finds the moving series, and an edit to it is refused. `normalized_title` is written with the title.
- The tidy reads the card, series and offset again in the turn that creates or changes a slot, not only in the one that opens the PLACE. A PLACE reads its Season folder's path again before a file enters it, and before it commits a move that may have landed after the folder moved.
- The inbox cleanup leaves the folder of a rejection that can still be taken back.
- A cleanup is recorded only after it was read back.

### F. Pending torrents and submits (P5, P12, P14, P16, items 4 and 8)

- Storing a resolved torrent answers which of these happened: stored, held for review, excluded by the filter, rule disabled, deselected by the owner. Retry says so.
- One builder makes a feed item from a torrent name; a queued torrent keeps its subtitle group.
- Rows first, then submits, for every way to download (subscribe, activate, collect, re-download). An owner's pick is on the row (`queued`), so the filter does not drop it later. A torrent is downloaded once the downloader holds it, not once it took the URL. An answer never counts a card whose torrents were not accepted as done.

### G. Mikan (C7, C8)

- A subscribe or unsubscribe first writes a `mikan_command`: the login it was made under (a random `login_id` kept in the session file, new with every login the owner makes), the show, the subgroup (none: the whole show), what is wanted, and the local half with the identity and version of each card the owner saw. A newer command deletes the older ones it overlaps (same subgroup, or either is for the whole show) in that same turn, so an older decision never runs after a newer one, also after a restart. Commands of different subgroups live side by side.
- The turn that does the local half deletes the command. It runs only while the command is still there, its login is the saved one, and every card is still what the owner saw; else the command goes and nothing local changes.
- A command left by a crash or an unknown answer is finished on a tick by reading that subgroup's state on Mikan, fresh and logged in:
  - wanted state seen: the local half;
  - the other state seen, 5 minutes or more after the send: Mikan never did it, the command goes;
  - no control for the subgroup, a cached page, another login or an error: nothing is known, wait.
- A partly done unsubscribe says what was done. The page shows `remote_state: unknown` as unknown.

### H. A file never goes because of a late or blind call (found by measuring, 2026-12-30)

- The present version swap deletes the old file and renames the new one onto its name at once. qBittorrent 4.6 and 5.1 answer the delete about 0.2 s before the file goes, and the late delete takes the new file: lost in 4 of 6 tries on 5.1 and 1 of 6 on 4.6. The adapter now answers a delete once the disk lost the file, or (4.x) gives the old file a name of its own first.
- A rename or a move onto a name another file has is refused before it is sent.

## Done when

1. Each finding P1-P18 and C1-C15 and each of the owner's 12 items has a test that fails on `e80e798c` and passes, or a line here saying why it is not a defect.
2. For every change in A, B, D and G: after a crash after any outside call, a timeout of any outside call or another write between any two turns, the database and the outside agree within two ticks of the outside answering again, or the page says what is still open and why. No answer is untrue.
3. The adapter contract tests pass against real qBittorrent 4.6.7, 5.1.4 and 5.3.2, and no run loses a file it was not asked to delete.
4. The whole backend suite, the WebUI checks and every TLA+ model pass; the models describe the new flow.

## Not in scope

- The Mikan gaps I1-I10 the owner accepted.
- The PikPak drive's own accepted gap: a task PikPak resumes after it read as stopped.
- qBittorrent 4.x cannot list a folder, so a file the owner put there by hand under an official name is not seen; a rename onto it overwrites it. 5.0 and later are safe.
