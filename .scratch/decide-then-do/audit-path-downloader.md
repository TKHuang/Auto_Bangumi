# Audit: effects outside the database on the qBittorrent paths (HEAD e80e798c)

**How it was proved**
- **[run]**: executed in a throwaway copy, now deleted; the repo is unchanged. Service runs used my own fake qBittorrent: one save path per task, file id = hash. F1 and F2 used the real adapter and the real library against a stub HTTP server.
- **[source]**: read in qBittorrent's own code.
- **[trace]**: read in our code only.

**F1 decides what is reachable today.** With a real qBittorrent, nothing is ever renamed at HEAD. Findings marked † need a rename or a slot, so they bite only once F1 is fixed, or on rows and slots that already exist. The move, delete and submit findings are live now.

## Findings, by harm

### 1. F1: qBittorrent files are never renamed [run]
- **Where:** `downloader/qbittorrent.py:157-173`
- **Sequence:** `/torrents/info` sends no `files`, and `dict(t)` succeeds, so `files=[]`. The renamer finds no media.
- **Database:** `rename_status=error`, `rename_error=no_media`, `renamed_at` NULL. No slot is planned and the card never reaches done.
- **Outside:** the files keep their release names; 0 `renameFile` calls in 3 runs.
- **Owner is told:** the downloader lists no video file. Re-rename answers 200 "renamed 0 files" [trace].
- **Converges:** never.
- **Likelihood:** every torrent.

### 2. F2: on qBittorrent 5.2.0 and later, a successful add is read as a refusal [run + source]
- **Where:** `downloader/qbittorrent.py:135` (`resp == "Ok."`)
- **Sequence:** 5.1.4 (Web API 2.11.4) has no JSON add answer; 5.2.0 (2.15.1) does. The stub received the add, and the adapter returned False.
- **Effects [trace]:**
  - The refresh leaves the row undownloaded and sends it again every run.
  - `download_bangumi` stores no rows, so its tasks are orphans.
  - Re-download deletes the old files, re-adds, then answers 404.
  - Collect answers 409.
- **Converges:** never.
- **Likelihood:** every add on 5.2 or later. The documented compose file uses the untagged `linuxserver/qbittorrent` image.

### 3. Delete or disable with files: the files go first, and the answer says they were kept [run]
- **Where:** `bangumi_rules.py:594-604, 615-619, 645-649, 691-695`; `rss_feeds.py:270-275`

| Sequence | Outside | Database | Owner is told |
|---|---|---|---|
| Disable A and B with files; B's delete takes effect but times out | Both gone | Both enabled, 1/1 done | 502 "the card and its files are kept" |
| One card; the delete lands, then `APIConnectionError` | Gone | Enabled, 1/1 done | Bare 500 (only `DownloaderRefused` and `TimeoutError` are caught) |
| Process dies between the delete and the commit [trace] | Gone | Same as above | Nothing |

- **Converges:** only if the owner repeats the action.
- **Likelihood:** moderate. The HTTP read timeout is 10 s, and deleting large files can be slow.

### 4. Disable with files, then enable: the episodes count as done and never come back [run]
- **Where:** `bangumi_rules.py:670-673`; also `revive_for_subscribe` (`:584-591`)
- **Sequence:** disable with files, then enable, or subscribe again on Mikan.
- **Database:** `downloaded=1` and `renamed_at` set; the card shows 1/1.
- **Outside:** no task and no file.
- **Owner is told:** "Enable rule for Show". After a revive, the download says "No new torrents to download".
- **Converges:** no job does it (0 rows wait for the refresh). The owner must re-download each torrent.
- **Likelihood:** high; no crash or race is needed. I found no line in `card-status.md` that intends it.
- **Cause:** `downloaded` holds both "was sent once" and "is there".

### 5. Re-download deletes first, then may fail to add [run]
- **Where:** `bangumi_download.py:120-160`
- **Sequence:** the delete succeeds, then the add is refused, raises, or the process dies.
- **Database:** unchanged; downloaded, done, 1/1.
- **Outside:** nothing.
- **Owner is told:** 404 "Failed to add … It might already exist." It does not say that the old files are gone.
- **Converges:** only if the owner presses Download again.
- **Likelihood:** certain on 5.2 or later (F2), otherwise low.
- **On success † [trace]:** only `renamed_at` and `renamed_file_count` are reset. A row in `CONFLICT` stays outside the renamer, and a `TRASHED` slot member stays "gone" although the file is back.

### 6. `_update_rule` moves, then writes (the known example) [run]
- **Where:** `bangumi_rules.py:320-344`
- **What can land during the move:**
  - a feed delete without files, or `stop_kept` (unsubscribe, keep the card). Both gave 409 "nothing was saved" with the file already in `New/Season 1`.
  - `activate_pending`, `reset_all` and Mikan subscribe also skip the busy-card guard [trace].
- **A crash or lost answer after the move:** bare 500. The rule still says `Show/Season 1`, so episode 2 went there while episode 1 sat in `New/Season 1`. The card shows 2/2.
- **Converges:** only by the owner's next edit or a re-rename, and only for completed torrents (`renamer.py:172, 182-196`). `rename_all` never compares folders.
- **Other false answers [trace]:**
  - `_move_failed` says the files are still in the old folder after a `TimeoutError`, when the move may still happen.
  - An error in `rename_bangumi` after the commit (`:356`) answers 500 although the rule was saved.
- **Likelihood:** low for the race, moderate for a lost answer.
- **Disproved:** another card's edit cannot win this race. It got 409 from the rename lock [run].

### 7. A move is accepted, not done [source]
- **Where:** the `move_torrent` callers, `bangumi_rules.py:325` and `renamer.py:196`
- **Sequence:** `setLocation` queues a storage job and answers at once. If the job fails (disk full, permissions), qBittorrent only logs it and keeps the old location.
- **Database:** the new folder. **Outside:** the old folder. **Owner is told:** 200.
- **Converges:** only by a re-rename.
- **Likelihood:** low on one disk, moderate across mounts.

### 8. A title, season or year edit turns version management off for good [run]
- **Where:** `bangumi_rules.py:265-266`
- **Sequence:** edit the title, then a v2 arrives. No swap starts and v2 is a rename conflict †. Setting the title back leaves the column set.
- **Owner is told:** "This rule saves to a custom path, so versions are not managed." They never chose one.
- **Converges:** never with qBittorrent.
- **Likelihood:** high; any edit that names another folder does it.

### 9. An offset edit deletes a pinned file, or jams the season † [run]
- **Where:** `renamer.py:376-412` with the slot planner; answered from `bangumi_rules.py:346-362`
- **Pinned release:** E01 is pinned to v1 and v2 stands by. Set offset 12. The new E13 slot has no pin, so v2 replaces v1 and **the pinned v1 file is deleted**. This run had `replaced_file_action=delete`.
- **Several episodes:** E02–E05 with offset +1. Only E05 becomes E06. The other three become `CONFLICT` (`token_mismatch`) and keep their old names; the card goes from 4/4 to 2/5.
- **Owner is told:** 200 "renamed 1 files".
- **Converges:** ticks do not help [run]. A re-rename plans against the same slots [trace].
- **Likelihood:** high whenever an offset is corrected after files were renamed.

### 10. Pack episode numbers drift on every rename † [run]
- **Where:** `renamer.py:224-374`. The file's current name is both the input episode and the output.
- **Re-rename:** files 13–15 with offset 12 became E25–27, then E37–39, then E49–51. Each answer was "renamed 3 files".
- **Crash after the first of three renames:** the next tick gave E14, E15 and E25 instead of E13–E15, recorded as done.
- **Converges:** never; each retry moves further away.
- **Likelihood:** certain for a pack with a non-zero offset when re-renamed.

### 11. An edit leaves the series' other cards behind [run]
- **Where:** `bangumi_rules.py:320-333`; `_series_changes` writes the shared `Series`
- **Sequence:** cards A and B share a series. Edit A to "New", season 2.
- **Outside:** A is in `New/Season 2`. B's file stays `Show/Season 1/Show S01E02`.
- **Database:** B now says `Show/Season 2`, so its new episodes go there.
- **Owner is told:** 200. **Converges:** only by a re-rename of B.
- **Likelihood:** certain with two cards per series. The docs say production has one.

### 12. Subscribe reports success although nothing was added [run]
- **Batch:** `collector.py:666-691, 826-837` counts a card as subscribed even when `download.ok` is False. It answered 200 "Successfully subscribed 1 bangumi." with 0 rows and `eps_collect=1`. The next refresh repairs only what the feed still lists.
- **Lost picks:** `bangumi_download.py:296-314`. The torrents the owner picked against the filter live only in the request. After a refused add, the refresh sent nothing and the row stayed pending. A second activate answers 409 "already active" [trace].
- **`eps_collect`:** `collector.py:339, 374` sets it before any download, so the backfill (`rss_refresh.py:464`) skips a card that got nothing [trace]. `eps_complete` is off by default.
- **Likelihood:** certain on 5.2 or later, otherwise low.

### 13. Re-create stops after the old tasks were deleted [run]
- **Where:** `collector.py:657-664`. The lane is taken without `cards=`, so another change to those cards can land.
- **Database:** the old cards stay, 1/1. **Outside:** all their tasks are gone.
- **Owner is told:** 409 "the bangumi were kept. Reload and try again." **Converges:** if they do.
- **Likelihood:** low.

### 14. `.torrent` URLs up to qBittorrent 5.1: "Ok." comes before the fetch [source + trace]
- **Sequence:** a later fetch failure is only logged. The row is `downloaded=1` with no task and is never sent again.
- **Delete during the fetch:** a delete or undo in that window removes nothing and reports success; the task then appears as an orphan.
- **Owner sees:** `missing` in the Torrents list, and can press Download.
- **Likelihood:** moderate when the source site is flaky.

### 15. A hash two cards own is pulled out of the other card's folder [run]
- **Where:** `renamer.py:167-196`. The edit's own move skips shared hashes, but this one does not.
- **Outside:** a re-rename of B moved and renamed A's file into `Other/Season 1`.
- **Database:** A still says `Show/Season 1`, 1/1.
- **Converges:** a re-rename of A pulls the file back and breaks B [trace].
- **Version swaps † [trace]:** `version_swap.py:658, 747, 913` retire by hash without checking other owners.
- **Likelihood:** low.

### 16. `download_bangumi` submits before its rows exist [trace]
- **Where:** `rss_engine.py:340-362`
- **Sequence:** a crash or a raised error after the add leaves tasks with no row. The `submit` call is outside the `try`, so nothing is undone, and a later delete with files cannot find the tasks.
- **Converges:** only if the feed still lists them or the owner backfills.
- **Likelihood:** low. `collector._collect` stores its rows first.

### 17. `keep_current` with a lost answer can never be finished † [run]
- **Where:** `version_center.py:779-790`; `version_swap.py:907-909`
- **Sequence:** the file is deleted and the answer is lost.
- **Owner is told:** 502 "nothing was removed". Every retry answers 409 "The file was not removed (refused)".
- **Database:** the hold stays, with the member `ready`. **Converges:** never by retrying this action.
- **Likelihood:** low.

### 18. Lower
- **Merge † [run]:** `bangumi_merge.py` moves only rows. Files stayed in the loser's folder, and a loser torrent renamed later got the winner's name there. A re-rename of the winner fixes both.
- **Undo after a saved submit [run]:** `collector.py:687-701`. If `set_status` fails, the tasks are deleted although their rows are committed as downloaded. Very rare.
- **A swap in flight when an edit sets the column † [trace]:** `version_swap.py:496, 677`. At `old_retired` it fails `downloader_error`, with the old file gone and the new one unnamed.

## `bangumi.path_override`

**Writers**
- `bangumi_rules.py:265-266` stores the derived folder.
- `relocate.py:185-186` sets NULL (ledger only).
- Migration 0007 only adds the column.

**Can an owner choose it by hand? No.**
- An update carrying `path_override`, `save_path`, `custom_save_path` and `root_path` answered 200 and changed nothing [run].
- No other route, WebUI form, script or `create` caller sets it [trace].
- The comment at `bangumi_rules.py:259-261` ("a folder the user picked by hand") describes nothing that exists.
- So every value written by HEAD's code is a derived folder. I did not check older releases or your data.

**What readers do when it is set**

| Reader | Difference |
|---|---|
| `Bangumi.save_path` (submit, refresh, collect, merge, renamer) | Uses it instead of `<root_path>/Season N` |
| `renamer.py:390` | No slot planning; v2 becomes a conflict |
| `version_swap.py:496, 904` | No season folder; `unsupported` |
| `episode_backfill.py:152`; `repositories/episode_version.py:573` | Card skipped |
| `models/bangumi.py:113` → WebUI | "Custom path" notice, no versions |
| `versioning.py:25`; `_REBINDS` | Moves the card's version; a request without a version is refused |
| `relocate.py:541` | Ledger only |
| `renamer.py:607` | No caller found |

## If the edit wrote `series.root_path` and left the column NULL

I patched the copy this way. A title edit of one completed, unshared card works: file, slot name and card all agree. These cases misbehave:

| Place | Sequence | Result |
|---|---|---|
| **Swaps, old slot name** | The active task is missing from qBittorrent; edit the title; v2 arrives [run] | v2 is placed as `Show S01E01` in `New/` |
| **Planner, season key** | v1 pinned; edit to season 2 [run] | Second set of slots; card shows 2/2 for one episode; pin lost and **pinned v1 deleted** |
| **Planner, season back** | Season 2, then back to 1 [run] | Both slots remain; one episode counts as 2/2 |
| **Swap at `requested`** | Edit the title [run] | Finishes correctly |
| **Swap at `staged`** | Same [run] | Fails `source_dead`; the old file stays in use |
| **Swap at `old_retired`** | Same [run] | Old file gone, new one never named, card 0/1. `place_file` across folders raises `DownloaderUnsupported`, so every tick retries, and cancel refuses this step [trace] |
| **Other cards** | Edit A, then B gets v2 [run] | B's old file stays in the old folder; v2 goes to the new folder under the old name; the swap says done and both files remain |
| **Shared hash, still downloading** | Two cards of the series; edit one [run] | Nothing moves; the file finishes in the old folder under the new name |
| **Still downloading, own hash** | Edit moves it at once [run] | Sound, but a lost move is never repeated, because only `rename_bangumi` moves and only completed torrents |
| **Backfill** | Edit A, then first-start backfill [run] | B's slot records `New S01E02` for a file named `Show S01E02`; the next swap leaves two files |
| **Existing non-NULL rows** | Edit such a card [run] | Moved to `New/`, then straight back to the old override |
| **Merge** | Merge B into A, then re-rename A [run] | Sound after the re-rename |
| **Submit** | `_submit_one`, `download_bangumi` [trace] | Sound; both read the path in the lane |
| **Collect** | Edit during a collect [trace] | The card's version does not move, so the edited card itself falls into accepted gap I8 |
| **Two series, one folder** | Rename Two to One [run] | Accepted with 200; both share the folder and one file becomes a conflict. Only the ledger path checks `holds_folder` |

So the change must also:
- treat the series, not the card, as the unit that moves;
- re-key slots, with their pins and holds, on a season or offset edit;
- refuse or finish swaps in flight;
- clear existing overrides in the same change;
- have a scheduled job that brings files to the recorded folder, comparing with `folder_key` rather than raw strings (`renamer.py:186`).

## Checked and sound [trace]
- **`_submit_one` (refresh):** a crash before the record is repaired by the next refresh; deletes wait for the lane.
- **`_record_submitted`:** writes only the same row, still waiting.
- **Single-file rename, crash before the record:** the next run sees the right name and records it.
- **Swap steps, folder unchanged:** the retire target is recorded before the delete, and each step can rerun.
- **`switch`, `follow_latest`, `retry_swap`:** the database intent comes first; the next tick picks up a lost wake.
- **`undo_submitted` ownership:** removes only hashes this call added and no other card owns.
- **`collector._collect`:** stores its rows before submitting.
- **Merge and undo, database side:** one commit, in the lane.
- **Delete or disable without files, and `remove_pending`:** no outside effect.
- **Rename lock and lane:** the lock never waits, so they cannot deadlock.

## Not verified
- No real qBittorrent was used.
- Two torrents renamed to one name in a folder may overwrite each other `[INFERENCE]`.