# Episode versions

Paths are under `backend/src/module/`. How a bangumi card counts its episodes is in `docs/agents/card-status.md`.

With qBittorrent, `services/renamer.py`, `services/episode_slots.py` and `services/version_swap.py` name and replace files (skills `torrent-rename` and `version-swap`). With PikPak only the file ledger does (skill `file-ledger`). The rules are in the docstrings of those files, `services/ledger_executor.py`, `services/ledger_ops.py`, `services/legacy_binding.py`, `domain/op_kinds.py` (what each kind of op does differently) and `domain/stop_record.py` (why an op stopped, as stored and as read back).

## Versions with qBittorrent

- `SwitchRules` in `domain/episode_versions.py` is the one place that says whether a version can be switched to, and what stops it (`SwitchBlock`). The slot plan, the backfill, `can_switch`, the conflict actions and the swap all ask it; do not check a setting or a flag beside it. The WebUI shows the reason (`versions.blocked.*`).
- qBittorrent has no recycle bin. `replaced_file_action` is `trash` by default, so no switch that must remove a file is offered until the owner chooses `delete`. Only the history of swaps PikPak made speaks of a recycle bin.
- A `requested` swap has touched nothing: it waits, with no time limit, while the show settles, and fails when the settle gave up on the file in use (`in_use_not_held`, `in_use_not_in_place`). Past `requested` it works by the names it read, so an edit of title, season, year or offset, a merge, an undo and taking the card away, files kept or not, are refused (409). A `requested` one ends in the turn that takes its card away.
- An automatic swap is only a plan until it writes the file it deletes. The turn that writes a hold (`hold_members`, `reseat`) ends the `requested` ones the hold keeps from starting, and the swap asks the planner again (`_planned` in `services/version_swap.py`) before it begins and in the turn that writes that file, with the settings as they are then (`_stopped`). A swap AutoBangumi takes back has the `error_code` `WITHDRAWN`, and the planner may ask for it again. One the owner asked for goes on beside a hold; a retry counts as asked for.
- So every swap past `requested` must end. Each step reads whether its files are still there; what qBittorrent answers and does not do has a time limit; what the downloader cannot do at all (`DownloaderUnsupported`) ends it at once. Only a qBittorrent that does not answer, or whose disk is away, is waited for without end.
- A release is one torrent: its video and that torrent's subtitles. They are retired together. A swap names the video alone; the turn that ends it makes the torrent `pending`, and the settle names the rest and says what is in the way. The official name is the episode's: with `pn`, which takes the title of the release group, a release that was switched to keeps the title the name had (`names_taken_over`, `title_in`). A subtitle of no torrent, or of another one, is never touched, whatever it is called. `retire_file` refuses a torrent with more than one video.
- A subtitle never holds its video back: with the video in place the episode is, versions switch, and `rename_error` `subtitle` only says what is left beside it.
- `not_renamed` in `services/version_center.py` is the one place that says what "Files not renamed" lists: every `conflict` and `error` but the held releases `list_conflicts` asks about. A new reason to stop a file needs a text there and a way out after which the episode takes its next release. `let_go` is the one for a file qBittorrent no longer has or has as the owner's own, one that is gone from the disk, or one that another show's card names.
- A release whose episode another one has is written down as `standby`. `to_settle` takes it up again once the episode has no file in use; anything else that should bring it back must ask (`ask_to_settle`). Leave nothing `pending` that a tick cannot finish: every tick asks qBittorrent about each `pending` show.
- A swap that fails after the old file went clears `active_member_id` in the same turn (`VersionSwapService._end`). An episode with no file in use takes the next complete release the settle finds, also the pinned one.
- A release already in an episode slot is of that episode: the settle names it by the slot, and reads its names only while it is in none.
- In use and done are written only from a look at the disk that shows the file under its final name after the last change. A release that look finds gone is lost in the same turn (`lose_release` in `services/episode_slots.py`): it is marked missing, not in use and not pinned, nothing is asked about it, and what the owner was asked about another release because of it is decided again. Its row says why (`not_held`, `owners`, `file_gone`).
- Nothing tells AutoBangumi that a file went, and the row of a release in use asks for nothing. So whoever decides about an episode looks for its release in use first: the settle (`_in_use_gone` in `services/renamer.py`), the switch and "keep the current one". One that is gone keeps no new release waiting: a newer version switches from it, which takes away what is left of its torrent, and any other release takes the episode, and the torrent stays.
- The old file of a switch goes only while the new one is seen on the disk, looked at as the last thing before the delete (`retire_file`). "Keep the current one" deletes the other release only when its look saw the file in use there.
- Accepted gap: between the check of the new file and its placing, the owner takes it away and moves another video of the same torrent to its place. The switch puts that one under the name.
- Accepted gap: "keep the current one" looks at the file in use when the owner decides. If the delete of the other one then waits for a tick (a crash, an outage) and the file in use is lost in that minute, the delete still runs.
- An episode follows one line: the versions of the release first placed in it (`lineage_member_id`). One placed where none is in use starts the line anew (`line_with` in `repositories/episode_version.py`, asked by whoever writes `active_member_id`), and "keep both" lets the episode follow the one in use. Otherwise the next version of a release that is gone, or that release put back, replaces and deletes what took its place.
- A step that finds a release gone writes that first, and nothing about a release whose question ended with it (`_record` in `services/renamer.py`): what it found of that one was read while the question stood.
- That a torrent went by a decision (another release replaced it, or was kept over it) is written on the torrent itself, `held` false. Nothing settles, counts or hands over such a row until it is downloaded again. Write it only when the torrent went or is another card's now: a switch that finds the old video gone and its torrent still there hands it to the card that has it too or waits for it, and otherwise leaves `held` as it is. Else what the torrent still has stays behind when the cards go. `missing` on its version says something else: it was looked for and not found, so it may come back.
- A merge or an undo takes the releases that have a file out of their episodes, and the settle gives them those of the other show. It never puts one without a file in an episode, so the version of such a one goes along in the same turn (`move_releases` in `services/episode_slots.py`), and where both cards have the torrent each has it (`copy_gone_versions`). Out of its episode it would count as one of its own, and nothing would say any more that another release has its place. It keeps the number it is known by: its own name may tell none.
- A program from before `held` wrote only `trashed`, and left it there when the torrent was downloaded again. The migration makes such a row `pending`, and the settle, which knows whose a torrent is, says whether it is there or put away (`deleted_before`). Never answer that with a look of its own beside the settle. Accepted gap: one that was downloaded again in the seconds before the upgrade and is not in qBittorrent yet counts as put away.
- An undo of a merge downloads nothing that is not on its way. A release both cards had may have been replaced since by one that only one of them gets: the other's episode says that its release is gone, so the card counts it as missing, and the owner downloads it again. Do not guess which card should: it depends on what each show got since.
- An edit and "rename again" (`ask_to_settle`) look for every file of the show again, also for one that was not found and one the owner let go of, unless another release has the episode by now. A merge or an undo does not: it changes nothing about a file that is not there. Accepted gap: one let go of that is still gone is listed again then, also when a collection has the episode, for a collection is in none.
- What says that the downloader had a torrent is `held` (`_was_there` in `services/renamer.py`): neither that its files were named, nor `downloaded`, which an older program wrote for a torrent it only sent. One that is gone before it was named is listed as `not_held` too, or its row waits for ever on no page.
- The turn that decides that files go also marks their versions gone and leaves none of them in use (`files_go` in `repositories/episode_version.py`, PikPak too). With qBittorrent the questions asked because of them end there too, so another group's release that waited takes the episode of a card disabled with its files. The pin stays, so a card enabled again gets its pinned release back; `slot_view` passes over a pin whose file is gone, and another release that takes the episode clears it.
- A file still on the disk after qBittorrent let its torrent go is listed in the version center (`left_files`) until it is gone or the owner takes it off the list. Its row holds back no new download and no settle; the file itself still has its name.
- "Keep the current one" deletes the other release's whole torrent. `_not_its_own` in `services/version_center.py` refuses first when that takes more than the one release: the file of the episode in use (up to 5.1 a rename onto a taken name left two torrents with one file), or other episodes.
- An edit, a merge or an undo that changes which episode a release is of moves or takes its slot member in the same turn. Never leave that to the settle.

## The WebUI's stopped ops

- The WebUI never tells the owner to move or delete a file to unstick an op. Two exceptions: remove or rename the old subtitle of `old_subtitle_present`, and put back a Season folder, file or rule they changed.

## PikPak and Jellyfin facts

Seen on the real PikPak:

- `batchMove`, `batchTrash` and `batchCopy` answer a `task_id` and take effect 1-2 seconds later.
- A move onto a taken name succeeds as `name(1).ext`. A rename onto a taken name is refused (400 `file_duplicated_name`).
- Listing a folder that does not exist answers 404 `file_not_found`.
- A new offline task names its file at once, but that file reads 404 for about a second.
- The task list gives 500 rows a page and can show a finished task as running for 1-2 minutes.

Production:

- rclone mounts only `pikpak:Bangumi` for Jellyfin, so Jellyfin never sees the inbox.
- Jellyfin's built-in ignore list has `**/.*`, so it should skip `.versions/`. This was read in its DLL; confirm it once production has a file there.

## Videos from before the ledger

- Known gap: a replace does not tell the owner which old subtitles it leaves beside the new video. The page shows only those the confirmed audit read; showing the folder as it is now needs the replace itself to list them.
- To roll back a release, stop the service and restore the pre-upgrade binary with its cold database backup. Never downgrade a live database, and never strip `season_scope` from a live op.

## The download inbox

Rules: the module docstring of `backend/src/module/services/inbox.py`. Model: `file-ledger` (`LedgerInventory`).

- A folder holds what `take_back` returns: the cleanup keeps it while `LedgerRepository.keeps_a_rejection`, and a take-back is neither offered nor run once `InventoryNote.folder_gone`. One that stopped holds its files, which blocks a change or delete of the card, so the owner can always end it (`discard`) unless its request may still run.
- Read an attempt's manifest with `InboxService.manifest_for_attempt`, never with `LedgerRepository.manifest(info_hash)` alone: a manifest the owner confirmed may number the same files differently.
- Whose a file in a download's folder is has one rule, `own_files` in `backend/src/module/domain/file_classify.py`, asked through `unrecorded_own` in `backend/src/module/services/attempt_note.py`: the download's own is under the task's root and is the one file of an entry of the torrent that the ledger never recorded a file of. Every other file is the owner's: never recorded, counted or trashed. Add no second check to a page or an answer.
- Accepted gap: a note from before `5948cf33` cannot say which files were in the task's root, so a file the owner had put there under the download's own info-hash name and size makes the download's file the owner's: it stays and is listed.
- Whether a finished download's folder is still the download's has one answer too, `folder_place` with the attempt's ID, asked before anything in it is recorded or trashed. One the owner renamed or moved out of the inbox is theirs for good (`InventoryNote.folder_is_owners`): the ledger lets go of its files, no page lists them and nothing reads it again. Only a release that still waits under its episode can be taken from it.
- Before anything is trashed or ended because a task stopped, ask `InventoryNote.task_stopped` (`InboxService.task_writes` reads the task for it). A task missing from one read of the list may still write.
- Before a folder is trashed because it is empty, ask `look` in `backend/src/module/services/empty_folder.py`. One listing PikPak calls complete may leave a file out.

## The first tidy and the ledger executor

Rules: the module docstrings of `backend/src/module/services/tidy.py` and `backend/src/module/services/ledger_executor.py`. Models: `file-ledger` (`LedgerPlace`, `LedgerDone`).

- The tidy makes episode slots and opens the PLACE in one turn, after it read the attempt and its rule again there. Never create or name a slot from values read in an earlier turn.
- While an op waits `write_unconfirmed`, never move its files in PikPak and never put the old video back by hand. The queued write may still run: it can take a file out of the Season folder later, or land a second video beside the one put back.
- Accepted gap: such an op stays stopped until its file reads gone for good. Closing it any other way needs proof that PikPak will never run the write: a terminal state of `batchMove`'s `task_id`, or that PikPak drops a move whose file left its source folder. Neither was probed.
- Accepted gap: before that stop, a file someone moves to exactly where its open write goes is taken for the landing.

## Owner decisions and the version center

Rules: the module docstrings of `backend/src/module/services/ledger_ops.py`, `backend/src/module/services/ledger_center.py`, `backend/src/module/services/legacy_swaps.py`, `backend/src/module/services/name_holder.py` and `backend/src/module/api/v1/ledger.py`. Models: `file-ledger` (`LedgerSwap`, `LedgerOrphan`).

- A stopped PURGE or REJECT holds its files and their episodes, which blocks a change of the card, so the owner can always end it (`discard`), also while its request may still run. The files it did not trash stay where they are, and AutoBangumi sends nothing for them again. A rejected version stays rejected.
- Accepted gap: deleting a card with its files leaves in PikPak a file the owner kept over a discarded download (no torrent of the card brought it). The ledger lets go of it with the slot.

## Collections (packs)

Rules: the module docstrings of `backend/src/module/services/pack_view.py`, `backend/src/module/services/pack_actions.py` and, for what a given-up download left in the inbox, `backend/src/module/services/inbox_leftovers.py`; and `webui/src/utils/ledger-pack.ts`. Model: `file-ledger` (`LedgerPack`). Offline drive: `.claude/skills/verify/features/collections.md`.

- The inbox leftovers come from the database alone. The tick looks at the folder of each download given up until one look read all of it after its task stopped, or found it gone or the owner's (`InboxLeftovers.look_over`).
- While an op holds a file or an episode of a pack (`Pack.ops`), a stopped deletion too, no answer about the whole pack is offered, and one sent all the same is `op_in_flight`.
- An answer that trashes files counts every fact (`Outcome.told`); its code names only the first. The WebUI words the counts (`trashFacts` in `webui/src/utils/ledger.ts`), never the code alone.
- Accepted gap: what comes after that look is on no page: a task PikPak resumes after it was read as stopped can still write into its folder. Nor is a file that a listing PikPak calls complete leaves out, when no earlier look saw it.

## Moving a show's files: RELOCATE

Rules: the docstrings of `backend/src/module/services/relocate.py` and `backend/src/module/domain/relocate.py`. Models: `file-ledger` (`LedgerRelocate`), `stale-view` (`EditLocation`), `bangumi-lifecycle` (`MovingCardKept`).

- A show with videos from before the ledger is refused `legacy_unbound` until each is bound. `backend/scripts/ledger/bind_legacy_show.py` (`--dry-run`, then `--confirm`) binds them all through the running app's API.
