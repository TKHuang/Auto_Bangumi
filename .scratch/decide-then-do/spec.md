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

**The edit**

- The rule is what is wanted. Title, `normalized_title`, year, season, `series.root_path` and the card's offset are written by the edit in one queue turn, with no downloader call, lane or rename lock. An edit of title, year or season writes `series.root_path` (as RELOCATE does) and clears `path_override` of every card of the series. Nothing writes `path_override` any more. The pins earlier edits left are turned into `root_path`, with the episode names of the show as it is now, by the app at every start (`unpin_shows` in `services/show_edit.py`): the names depend on settings a migration must not read. A show it cannot do that for safely keeps its pin until the next such edit.
- With either downloader an edit of title, year, season or offset must send the versions the page showed (`version`, `series_version`), else 409 `stale_view`.
- Refused in that turn, as `relocate_blocks` refuses today and with the same words: another show has that folder or that identity, two cards of the series share a slot and only one card's offset changes, a slot of another season is in the way, an episode would be 0 or below, two slots would get one key. Also 409 while a version swap of the series is past `requested`. A `requested` swap has touched nothing and just waits.
- The series is the unit: the edit sets `rename_status = pending` on every torrent of every card of the series and keeps `renamed_at` (the episode is still there to watch), and re-keys the episode slots, keeping active, pinned, held and lineage members.
- Merge and undo do the same for the rows they move between series: they are refused while a swap of either series is past `requested`, and a slot member leaves a slot whose series is no longer its torrent's.

**The settle**

- One settle step per show, in the lane, owns every move and rename: read what is wanted, observe the torrents and their files, move those in another folder, wait while `moving`, name those in place, observe again.
- It writes `done` in a turn that reads the series and card versions again and finds them as they were when it read what is wanted. Otherwise the row stays `pending` and the next step settles it. So an edit in the middle of a move is never covered by the older one.
- What is still to settle is told by `rename_status` (`pending`, `error`), never by `renamed_at`.
- One plan of names for the whole folder, with subtitles and packs in it. A name is freed before it is taken (an offset shift); a circle goes through a name of its own (hash and file index). A name held by a file that is not moving, of any torrent whatever its category, is a `conflict`.
- A torrent still downloading is moved, and named once it is complete. A move that was refused for a taken name is a `conflict`. A torrent that does not move and is not where it was sent is an `error`, tried again.
- One hash held by cards of two series is settled by one of them, always the same; the other row says so (`conflict`) and moves nothing.
- A torrent the downloader no longer holds cannot be moved by it. When the wanted name is on disk (5.0 and later list folders) the row is `done`. Otherwise the page says that qBittorrent no longer has the torrent and that its file stays where it was. It is not asked again every tick.
- Episode numbers come from the torrent's own file names (`torrents_export`, by index), in the renamer, the slot plan and the swap's check alike. A name that is not UTF-8 is read with its unreadable bytes replaced. Only a torrent without metadata has to wait.

**Version swaps**

- A swap waits while the torrent of its slot's active file is not `done`, and while the release it switches to is held in another folder or moving. It checks this again in the turn that leaves `requested`.
- One verdict says whether a rule's versions are managed (no own folder, a series, a naming method) and whether a switch can run (both rules enabled, and the downloader can retire a file the way the setting says when there is one to retire). `can_switch`, the slot plan, the backfill, the conflict actions and the swap all ask it. qBittorrent has no recycle bin, so the version pages never speak of one; only the history of swaps made with PikPak does.

### B. Removing downloads (C1-C4, P3-P5, P13)

- Deleting a card or feed, disabling with files, burying and re-creating write the card change and the removal in one turn, then run the removal. A removal that is not finished finishes on a tick. The answer says what that turn did: the card is gone (or off), and how many files are still on their way out. It never says files were kept because the outside was slow.
- Every change that takes rows or files away is refused 409 `op_in_flight` in that turn while an unfinished op holds a slot or a file of the cards, as `relocating` is today. Disabling a card without its files takes neither, so the op goes on and finds its rows.
- **PikPak.** The removal is a PURGE opened in that turn by the cards' torrent ids, never by hash, before the rows go.
  - What the op may touch is frozen when it opens: `ledger_step.scope` keeps, for a file the owner once confirmed, the season scope it was confirmed in and the paths of its rules (`approved_scope` reads rows the delete takes away). For any other file the frozen `from_parent_id` is the place, and its folder must be under the library or the inbox. The executor reads neither the file's placement now nor the slot to decide this.
  - A claimed file leaves its slot when the slot goes (`cloud_file` allows no official video without one), so the op reads the placement frozen in `ledger_step.scope`, never the file's own. When the op commits, a file it skipped and that no downloaded torrent has is released (`gone`, no slot), so no episode stays occupied by a file nobody owns.
  - An attempt that is still live is taken off its torrent in the same turn: `torrent_id = NULL`, `unwanted = true`. So a row that is wanted again gets an attempt of its own, and the old one can neither answer for it nor block it. An unwanted attempt that was surely never sent is `abandoned` at once. Any other goes on as usual until its task has stopped writing (PikPak shows it ended, or has not listed it for 30 minutes; a complete set of files is no proof); the turn that ends it (`complete`, `failed`, `abandoned`) opens a PURGE for the files it recorded. An unwanted attempt that never ends is listed under Needs you.
- **qBittorrent.** The removal is a `downloader_removal` row per hash no other card holds. The finisher deletes the torrent with its files, reads back that both are gone, then drops the row. It runs before the same hash is looked up or submitted again. "Keep the current file" in the version center (P17) is such a removal: one turn clears the hold and writes the row, so a lost answer never wedges it.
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
- "Download again" of a collection is the owner's pick like that of one episode (section F): a filter neither refuses it nor drops it later.

### E. Ledger (C5, C6, C12, C14, C15, items 2 and 3)

- An op has one purpose, told by `op_kinds` from what the op stores (a RESTORE with an attempt is a take-back, one with `legacy_swap_id` is the old swap's) and given to the page. No page or service guesses it from the steps. No migration.
- RELOCATE's move-back has its own words.
- A stopped deletion can always be given up (`discard`), also while its request may still run: what is left stays where it is, is the owner's from then on, and the answer names each file and its folder.
- A stopped take-back or old-swap restore can always be given up (`discard`) unless its request may still run: nothing moves, what came back stays, the rest stays in the trash and may be asked for again. Otherwise it would hold its files for good, and B refuses to change or delete a card whose files an op holds.
- A subtitle that was not placed says the reason the ledger recorded.
- While a RELOCATE is unfinished its new identity (`normalized_title`, season, cour of a series without a Mikan id) is taken: the lookup that would create another series with it finds the moving series, and an edit to it is refused. `normalized_title` is written with the title.
- The tidy reads the card, series and offset again in the turn that creates or changes a slot, not only in the one that opens the PLACE. A PLACE reads its Season folder's path again before a file enters it, and before it commits a move that may have landed after the folder moved.
- The inbox cleanup leaves the folder of a rejection that can still be taken back.
- A cleanup is recorded only after it was read back.

### F. Pending torrents and submits (P5, P12, P14, P16, items 4 and 8)

- Storing a resolved torrent answers which of these happened: stored, held for review, excluded by the filter, rule disabled (deleted or not active), deselected by the owner. Retry says so.
- One builder makes a feed item from a torrent name; a queued torrent keeps its subtitle group.
- A card saved before its feed was read owes that read (`bangumi.read_owed`, written with the card, cleared in the turn that stores what the feed listed). Every refresh pays it. A feed without an answer is not an empty feed.
- "Download again" is decided only after it is known that a send would take the row; otherwise it is refused and nothing changes.
- Rows first, then submits, for every way to download (subscribe, activate, collect, re-download). An owner's pick is on the row (`torrent.picked`, its own column: `queued` already means "a refused collection waits for the owner"), so no filter drops it later. It is written before the feed is fetched, on rows already stored, and cleared when the owner removes the card's files or deselects it. A torrent is downloaded once the downloader holds it, not once it took the URL. An answer never counts a card whose torrents were not accepted as done.

### G. Mikan (C7, C8)

- A subscribe or unsubscribe first writes a `mikan_command`: the login it was made under (a random `login_id` kept in the session file, new with every login the owner makes), the show, the subgroup (none: the whole show), what is wanted, and the local half with the identity and version of each card the owner saw. A newer command ends the older ones it overlaps (same subgroup, or either is for the whole show) in that same turn, so an older decision never runs here after a newer one, also after a restart. Commands of different subgroups live side by side.
- A request nobody saw answered may still arrive at Mikan until 6 minutes after its send (5 after the last moment it can have left), also under a login that is gone. The command says so (`sent_at`, cleared by Mikan's answer), and its row stays that long when the command itself is over.
- The turn that does the local half ends the command. It runs only while the command is still there, its login is the saved one, and every card is still what the owner saw; else the command goes and nothing local changes. While an older opposite request may still arrive after this one was done, the command stays instead, in force here, until Mikan was read after that; the page says so.
- A login the owner makes and a logout are saved in a queue turn of their own, so the login a turn checked is the saved one until it commits.
- A command left by a crash or an unknown answer is finished on a tick by reading that subgroup's state on Mikan, fresh and logged in:
  - wanted state seen: the local half, or the end of a command that is in force here and has nothing older to wait for;
  - the other state seen, while its own request or an older one may still arrive: wait;
  - the other state seen after that: with an older opposite request Mikan may have done that one last, so the command is sent again; without one Mikan never did it, the command goes;
  - a whole show with only some subgroups subscribed is neither state: it counts as the other one;
  - no control for the subgroup, a cached page or an error: nothing is known, wait.
- A command of another login is never finished under this one. The page lists it, and the owner ends it: with a new choice for the show, or by taking it off the list, which changes nothing else.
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

- The Mikan gaps the owner accepted (`docs/agents/mikan.md`). I3 and I5 were closed by section G.
- The PikPak drive's own accepted gap: a task PikPak resumes after it read as stopped.
- qBittorrent 4.x cannot list a folder, so a file the owner put there by hand under an official name is not seen; a rename onto it overwrites it. For the same reason a switch that would delete the old file is refused there (`cannot_see_disk`), automatic ones too: nothing shows that the new file is still on the disk. 5.0 and later are safe.
- What needs two independent events within the same few seconds. Each is named where the rule it is an exception to stands: `docs/agents/downloader.md`, `docs/agents/episode-versions.md`, `docs/agents/card-status.md`.
- A release the owner removed from qBittorrent by hand and then collects without a card still has two rows.
- A switch that retires a release within five minutes of two adds of it does not know of the late one.
- After the naming method is changed from `advance` to `pn`, an episode that was switched to keeps its old title in the name.
- A row an older program marked downloaded without ever learning its info-hash: AutoBangumi cannot tell which torrent it is, so deleting its card with the files leaves that torrent in qBittorrent.
- An undo of a merge downloads nothing again. A card whose release was replaced since counts the episode as missing, and the owner downloads it.
- With qBittorrent nothing says that a file went from the disk. The homepage counts it until something looks: another release of the episode, an edit, "rename again".
