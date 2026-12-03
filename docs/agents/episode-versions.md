# Episode versions

Read this before you change renaming, episode slots, version swaps, the version center, or the episode counts on a bangumi card. Paths are under `backend/src/module/`. The `version-swap` and `torrent-rename` skills model these rules.

## Names and slots

An official file name names an episode, never a release. v1, v2 and a silent repost of episode 6 all rename to `Title S01E06.*`: `generate_rename_path` drops `vN`, and `episode_key_for_name` still reads legacy `S01E06v2` names as episode 6.

The episode slot decides which release holds the name (`domain/models/episode_version.py`):

- `episode_slot`: one per series, season and `episode_key` (such as `E06`, `SP01`, `MOVIE`). It owns `active_member_id`, `pinned_member_id` and `lineage_member_id`.
- `slot_member`: one file of one torrent that fits the slot.
- `version_swap`: one switch and its step. A slot has at most one unfinished swap (`uq_swap_inflight`).

Rules with `path_override` and batch torrents are not managed yet. `BangumiRead.custom_save_path` tells the WebUI which rules those are.

## Decisions

The decisions are pure functions in `domain/episode_versions.py`.

- `decide` places a release in an empty slot. It replaces the active release only with a newer release of its line: same group, shape, episode token and title, an explicit `vN` or a silent repost within 10% size, one candidate, not pinned. Otherwise it holds the release (`hold_reason`) and touches no file.
- `desired_member` names the member a slot should end with.
- A hold that looks like a misread episode (`multi_candidates`, `parse_disagree`, `token_mismatch`) never offers an action that removes a file.

## Startup backfill

`services/episode_backfill.py` fills the slots from renamed and conflicted torrents without the downloader. A newer release that already sat beside the active one is held as `pre_existing` for the owner to approve. An episode whose torrents are all conflicts gets no slot, so they stay in `GET /bangumi/rename-conflicts` for a retry.

`main.py` runs it at startup after the migrations through `backfill_on_first_start`, only while no slot exists. After that the renamer keeps the slots, and a rerun would add back a release the owner dismissed.

## Swaps

`services/version_swap.py` (`VersionSwapService`) runs a `version_swap`, download before delete: `requested -> fetching -> staged -> old_retired -> placed -> done`.

- Each step reads the cloud, commits, calls the downloader, then moves on with `advance_swap` from the step it read. It runs in the downloader lane (`downloader_lane()`, `docs/agents/locks.md`) and hands the change queue back for each downloader call (`yielding`); the caller holds the rename lock.
- The file in use is removed only in `staged`, by the downloader's `retire_file`: one file by its id, strictly below the base path, never a folder or a task. PikPak does it only through `CloudFs`.
- A release no longer in the Season folder is downloaded again into `<base>/.ab-staging/<slot_id>` with `stage_torrent`, as a new task. Never use `add_torrents` for it: its cleanup deletes tasks with the same hash.

### Which file belongs to a release

A file belongs to a release only by evidence (`member_media`):

- it is the file AutoBangumi put under the official name for that member (`slot_member.cloud_file_id`, recorded by the renamer's `PLACE` and by a swap's `old_retired`, cleared when the file is retired); or
- the downloader says it is that torrent's download (`FileIdentity.owner_hash`, set by `list_folder`: the qBittorrent torrent, the PikPak offline task whose `file_id` it is, None once that task is gone).

The swap takes the release's file from the Season folder only that way. It waits while the file is not `complete`: still downloading, or downloading again after a qBittorrent recheck, when its listed size is only what the torrent announced.

### Retire and place

- `staged` retires the file under the official name only when it is the replaced release's file and the release switched to is still there and complete. Otherwise it fails `retire_refused` or `source_dead` and removes nothing. It records the retire action with the id, and a rerun uses the recorded action, never the current setting.
- With no release replaced (an assigned episode into an empty slot), any media file of any extension under the official name fails `name_taken`. So does one that appears before `old_retired` places the file.
- PikPak still lists a file for a moment after it moved it to the recycle bin. So `old_retired` waits while only the retired file's id (`retired_file_id`) holds the name. It lists again after `RETIRED_SETTLE_DELAYS` (`sleep` is injected), then leaves the swap for the next run, and fails `name_taken` only past `RETIRED_SETTLE_TIMEOUT` after the retire (`deadline_at`).
- Any other file under the name, or one with no id, fails at once. So does a `place_file` CONFLICT, unless the listing right after it shows the retired file alone. A folder with the same name, or an entry with no id, never counts as that listing.
- `old_retired` marks the torrent switched to as renamed.
- `placed` retires the old release's subtitles (`<official>.<ext>` or `<official>.<lang>.<ext>` of the same episode only) and commits `old_subtitles_retired`. Only then does it give the new release's subtitles the official name (those named like its file before the switch, or its download). So a rerun never retires them.

### Failures

- A failure before `old_retired` only marks the swap `failed` and cleans what it staged.
- Two failures can come after a file was retired, and both keep `retired_file_id`: `name_taken`, and `source_dead` when the release switched to vanished after the retire.
- `source_dead` in `staged` keeps any `retired_file_id` it recorded, because the listing cannot tell the old file still there from the retired one still listed.
- A swap fails `rule_disabled` before it removes anything when the rule of the release switched to, or of the one it replaces, is disabled.
- Only a `manual_assign` swap (the user assigned the episode) is not checked against the parser's reading of the file name. "Use this one" (`conflict_resolve`) is checked.

### Reconcile

`reconcile_slots` starts a swap where `desired_member` differs from the active member. It never starts one:

- that repeats a swap that failed or was cancelled;
- for a disabled rule;
- where the downloader cannot retire the way `replaced_file_action` asks;
- to a release no longer in the Season folder, when the downloader cannot stage (`DownloaderProtocol.capabilities`). The version center reads the same `can_stage` through `downloader_capabilities` for `can_switch`, switch, follow-latest and retry.

Settings (`version_policy`): `bangumi_manage.auto_upgrade_release`, `auto_upgrade_silent_repost`, `replaced_file_action` (`trash` or `delete`), `notify_version_conflict`.

## The renamer and the rename job

The renamer plans each managed single-file torrent first (`services/episode_slots.py` `SlotPlanner`, one commit, with file sizes read before it):

- An empty slot gets one `PLACE` per tick. Its other new releases get a `DEFER` and stay as they are until the next tick compares them with the placed one.
- The active release is renamed as before.
- A `Replace` starts an `auto_upgrade` swap. The renamer never runs the swap itself. `rename_job` runs it right after the renamer, or the next tick does.
- A `Standby` leaves the file.
- A `Hold` renames nothing and marks the torrent CONFLICT. This includes P3 `parse_disagree`, where the torrent name and the file name read different episodes.

`rename_job` runs the pending swaps, the renamer, `reconcile_slots` and the swaps again in one tick. It converts lone legacy `S01E06v2` names once per process. `wake_version_swaps()` runs the swaps right after an API call.

## Version center

The WebUI reads and answers slots through `services/version_center.py` (routes at the end of `api/v1/bangumi.py`).

- A switch, follow-latest, retry or resolve writes only the intent (the pin, a requested swap), conditional on `slot_version`, and wakes the worker. It answers 409 when `slot_version` is stale or a swap is in flight.
- A choice that the hold's reason does not offer (`allowed_actions_for_hold_reason`) answers 422.
- `keep_current` is the one choice that calls the downloader itself (`retire_member_file`, by id, in the downloader lane).
- `GET /bangumi/rename-conflicts` lists only conflicts with no slot member, and failed renames (`rename_status=error`, the reason in `rename_error`: `no_media`, `unparsed`, `downloader`, `subtitle`). A failed rename is retried every tick; a conflict waits for the retry. Held versions are in `GET /bangumi/version-conflicts`.

## Episode counts on a bangumi card

A bangumi card shows episodes, not torrents: `completed_count/episode_count`.

- An episode is a slot that one of the bangumi's visible torrents has a file in, however many releases it holds (a retired v1, a held duplicate). A visible torrent in no slot (not renamed yet, a batch, a `path_override` rule) is an episode of its own.
- `GET /bangumi/get/all` returns `episode_count` (and `torrent_count`, the visible rows) from one `GROUP BY`.
- `GET /bangumi/completion-status` counts an episode as downloaded when the torrent that stands for it is downloaded: the slot's active release, else the torrent itself. A slot with no active release is not downloaded. It asks the downloader only about those torrents.

## The file ledger (not wired yet)

Migration `0020_file_ledger` adds the ledger that will replace swaps and the renamer's folder scans: `cloud_file` (one row per cloud file id), `download_attempt`, `torrent_manifest` and `manifest_entry`, `official_target`, `ledger_op` and `ledger_step`, `legacy_bind_candidate`, and `episode_slot.op_id` and `slot_member.file_ref`, `binding`, `edition_kind`, `edition_label`, `disposition`. Nothing at runtime reads or writes them yet; the renamer and `version_swap` work as above.

- The models are `domain/models/ledger.py`, the states and their moves `domain/ledger_states.py`, the repository `repositories/ledger.py`. The planners in `domain/ledger_plan.py` are pure: a plan names only the files it was given, PLACE takes only inbox files and places every video it is handed or refuses, and REPLACE, SWITCH and RESTORE run prepared, recovery, official, then `.versions/`. A REPLACE shelves the release's other videos before the old video moves; each must be bound to the slot or placed in it by the classification the caller hands in, and a new subtitle goes only with the video it is named after. Given a classification, an `auto` REPLACE takes the incoming video only when the classification places it in the slot with no conflict (`ambiguous_episode`, `video_of_another_episode`, `unclassified_video` otherwise); an `owner` REPLACE may take one the classification gave no slot, the owner having picked the episode, never one it placed in another slot. A replaced official video stays in `.versions/`: no replace, switch or restore sends a file to the trash. A step into an episode's folders carries `target_slot_id`; `verify_step` binds the file to that slot when it writes the placement, and only after the cloud showed the file at the step's target (`trashed` or `confirmed_gone` for a trash step). `advance_step` never moves a step to `verified`, given the enum or its value. Every repository entry and the planners' value types (`LedgerFile`, `StepPlan`, `OpPlan`, `AttemptFile`) turn a state, kind, trigger or placement handed as its value into its enum (`"committed"` is checked as `OpState.COMMITTED`, `trigger="auto"` as `OpTrigger.AUTO`) and raise `ValueError` for a value that names none.
- `file_classify.classify_attempt` compares the episode and every season written out (`S02E11`, `Season 2`, `第二季`) across the file name, every folder above it and the torrent title, after NFKC and with dates taken out (`2026-12-03`, `2026年12月3日`, and a year-month tag such as `[2026-01]`, `[2026-1]` or `2026年1月`, which is never a batch range). A folder names an episode only with a written mark (`E11`, ` - 11`, `[11]`, `第11話`), never by a bare trailing number. A disagreement, a video no source places, videos of one episode that write different seasons, or several videos of one episode with an unknown size makes the attempt `ambiguous_episode`.
- The repository never commits, and the caller's rollback leaves nothing: its savepoints run inside a real SQLite transaction (`LedgerRepository._savepoint`), since the driver begins none before a SAVEPOINT. An op is `committed` only once it has steps and every required one is `verified`. A file or an op names only an attempt of its own account.
- The database guards the ledger itself: a CHECK keeps an official video from having no slot, `uq_one_official_video` allows one official video per slot whatever its extension, and once an op leaves `planned` the triggers refuse a new step (`ledger_step_frozen_add`), a compensation that does not name a step of the same op and file (`ledger_step_frozen_comp`), an `INSERT OR REPLACE` or `UPDATE OR REPLACE` over a step's id or `(op_id, seq)` (`ledger_step_frozen_replace`, `ledger_step_frozen_update_replace`) or over the op's id (`ledger_op_frozen_replace`, `ledger_op_frozen_update_replace`), all needed with `recursive_triggers` off, deleting a step (`ledger_step_frozen_delete`) or the op (`ledger_op_frozen_delete`), an edit of any step's plan or id (`ledger_step_frozen_edit`), a change of the op's id and a move back to `planned` (`ledger_op_never_replanned`). Keep the trigger SQL in `ledger.py` (`LEDGER_TRIGGERS`) and the frozen copy in the migration the same (`tests/test_migrations/test_0020_file_ledger.py`).
- The ledger never blocks the old deletes: a deleted torrent leaves its attempts with `torrent_id` NULL, and deleting a slot (its series goes with a card's last rule or its feed) turns its official files `gone` with no slot (`ledger_slot_release`, which SQLite also runs for an `ON DELETE CASCADE`).
- 0020 records only facts: a legacy attempt per non-excluded torrent with a hash, and a `legacy_known` file only for a member that alone had its `cloud_file_id`. Every other member, those sharing one id included, stays `binding='unverified'` with no file. Never fill one in by name, size or folder. 0020 runs in one transaction: a failed upgrade leaves 0019 as it was.
- The cloud side is `CloudDrive` (`services/downloader/cloud_drive.py`), `PikPakDrive` (`pikpak/drive.py`) and, in tests, `tests/fake_drive.py`; nothing calls them yet. A step is verified only from `stat` of the step's own file ID (`FileStat.position` is what `verify_step` takes), never from what a write answered: writes return None. `confirmed_gone` comes only from PikPak's 404 `file_not_found` for that ID with no `error_code` key or code 5, `trashed` only from 400 `file_in_recycle_bin` (no code key or 9) or a 200 whose `trashed` is the boolean true, `live` only from a 200 whose `trashed` is the boolean false and that carries no `error_code` but 0; a bare 404, a throttle, a timeout, a failed login, another or a null `error_code` or a missing or non-boolean `trashed` is `not_visible` and authorizes nothing. `ensure_folder` lists every level afresh and reads its one folder back by ID (never pikpakapi's path cache), reads the chain from the root again before it makes a folder and before it answers (a parent moved away mid-call raises), and is not stopped by a live entry whose name is merely not plain and, stripped, is not the name it looks for; `is_under` reads the folder the chain reaches by its own ID and answers None when that folder's parent is one the chain already went through; `walk` reads each subfolder back before it believes its listing, and `tasks_in` raises on a task row it cannot tell apart, including a finished task with no file.
- The inbox is `downloader.inbox_path`, by default `<downloader.path>-inbox`: `Bangumi-inbox` in production, `Bangumi-dev-inbox` in dev (`domain/inbox_paths.py` refuses one inside the library or holding it). rclone mounts only `pikpak:Bangumi` for Jellyfin, so both inboxes are outside what Jellyfin sees. Jellyfin's built-in ignore list has `**/.*`, so it skips `.versions/` (checked 2026-12-03 in its `Emby.Server.Implementations.dll`; no `.versions/` file exists in production yet, so confirm once the first one is placed).
- PikPak facts the drive relies on (dev probe 2026-11-30, live probe 2026-12-03 with `ab` stopped and no login): a trashed file answers 400 `file_in_recycle_bin` (error_code 9) and a deleted or never-made one 404 `file_not_found` (error_code 5), as does a listing of a folder that does not exist. A move onto a taken name succeeds as `name(1).ext` (and `batchMove`, `batchTrash`, `batchCopy` run in the background: they answer a `task_id` and take effect 1–2 seconds later); a rename onto a taken name is refused (400 `file_duplicated_name`), and a rename to its own name answers `not changed`. FakeDrive plays these by default (`move_name_policy="auto_suffix"`, `rename_name_policy="reject"`; `name_policy` sets both), so a step is still verified only by `stat` of its file, and U4 checks the target name before it moves. A new offline task names its file at once, but that file reads 404 for about a second; the task list (`GET tasks`, 500 rows a page) can show a finished task as running for 1–2 minutes. `PikPakDrive` keeps a task listed on two pages at its later phase with the root either page names and the size the later page names (else the other's), and raises for two roots or for both `complete` and `error`. The probe notes are in `/private/tmp/ab-modernize/arena-core/u2-pikpak-contract.md`.

## The download inbox (not wired yet)

`services/inbox.py` (`InboxService`) and `services/torrent_manifest.py` are the U3 half of the ledger. Nothing calls them yet: the RSS refresh still submits through `download_submit.py`, the renamer and `version_swap` still run, and switching over comes with U4 and U5. The `file-ledger` skill (`LedgerInventory`) models them.

- Every entry point works on attempts of its drive's `account_key` only; `advance`, `reinventory`, `confirm_seen_files` and `check_empty_inbox_folder` leave another account's attempt alone.
- `submit(torrent_id)` writes the attempt (`submitting`) and commits, makes `<inbox>/a/<attempt id>` in the downloader lane, records it, and sends the task only into that folder when it is listed empty. Before the send it commits `next_check_at` and the note `submit=sending`; from then on a task may exist. `CloudDrive.submit` raises `SubmitRefused` only when the drive answered and made no task (`PikPakDrive`: a 4xx other than 408; 401, 403, 429 or a rate limit is `throttled`, a duplicate-task error `duplicate`, the rest `rejected`; PikPak's own words for a duplicate are not probed yet). Any other `DriveError` leaves the outcome unknown (`submit=uncertain`): nothing is forgotten and nothing is sent again into that folder. `duplicate` may forget only the tasks finished attempts of the same hash and account recorded (`finished_tasks_of_hash`: never `legacy`, never one that failed `unmatched_files`), and sends once more only when one was forgotten or reads gone; `throttled` sends again after 10 minutes (`not_sent`); `rejected`, or a duplicate with nothing forgotten, fails the attempt (`task_error`) so the owner can start a new one.
- A task the drive hands back is recorded only when no other attempt holds it and its root file does not read trashed or live outside the folder; otherwise the attempt fails (`unmatched_files`) and the task ID stays in the note only. A root found outside the folder later fails the attempt and clears its task and root IDs, so a retry never forgets that task.
- `recover_submitting` finishes an attempt left `submitting`. No folder recorded: no task was sent, so it makes the folder and sends. A folder recorded: it must read as a live folder under `<inbox>/a` (a moved, trashed or gone one fails the attempt, `unmatched_files`, `inbox_folder_relocated` / `inbox_folder_gone`; one not visible waits). With no send begun (`next_check_at` NULL) or `not_sent`, a task or file in the folder is the owner's (`unmatched_files`), and an empty folder listed in full is sent into once `next_check_at` passed. With a send of unknown outcome the folder is never sent into again: one task `tasks_in` lists is recorded, two fail the attempt, and none 30 minutes after the send (`SUBMIT_PATIENCE`: a new task's root file appears late, the task list lags) fails it, `task_error` with `submit_outcome_unknown`, or `unmatched_files` when files arrived; a retry is a new attempt in a new folder.
- `advance` checks a download by its root file first: a live, complete root file in the folder is done even while the task list says running. While the task runs, a root that reads `confirmed_gone` or `not_visible` is still downloading. Once the task is complete, a trashed root fails the attempt (`no_files`, `completed_task_root_trashed`), and so does one that has read gone for 10 minutes (`ROOT_GONE_GRACE`, from `missing_root_since` in the note) and is absent from a full listing (`completed_task_root_gone`). A task in `error` fails it (`task_error`); a root file outside the folder fails it too (`unmatched_files`). A task with no root yet and files in the folder says so in the note.
- The inventory (`inventorying`) first checks the folder is still under `<inbox>/a` (else it waits with `unmatched_files` and records nothing). It walks the folder and records each complete file under the task's root (the root file itself, or the root folder's subtree, never a sibling) whose path the manifest names (`match_manifest`, with PikPak's extensionless single files), with its path, size, MIME type and the kind they give (`file_kind`: an extensionless `video/x-matroska` file is a video, 令和 EP11/12). An extensionless file whose listing gives no MIME type or `application/octet-stream` is read again by `stat` first; a recorded `unknown`/`other` file with such a weak type takes a later video or subtitle type once (`settle_file_kind`), never the other way. A recorded file keeps its path and manifest entry, but counts only when this run's walk shows it under the root or a `stat` by its id finds it live and complete under the root: one gone, trashed or moved out keeps the attempt waiting with `incomplete_listing` (listed in the note's `lost`), one not visible with `waiting_listing`. Files no entry names, outside the root, or another attempt's, are foreign: never recorded, listed in the note. `complete` needs an exhaustive walk, no file under the root still downloading, every required entry (`video`, `unknown`) counted and one video; while the task list still says a folder task runs, also every optional entry and the task's size. Otherwise the attempt stays `inventorying` with `waiting_listing` (`incomplete_listing` 30 minutes after it was first short), `unmatched_files` (a full listing with a required entry missing and a foreign file), or `no_files` / `no_extension` / `no_media`, and is checked again after 1, 5, then every 15 minutes; `reinventory` checks now.
- With no manifest (a magnet, a failed fetch) an attempt never completes by itself (`manifest_missing`). After two identical exhaustive walks of the root whose size is the task's and whose files no other attempt holds, `confirm_seen_files` turns that listing into an `owner_confirmed` manifest and runs the inventory. It refuses (False, nothing written) when the listing changed, a file is another attempt's, the task's size changed, or the hash got a manifest meanwhile. An attempt with a `.torrent` manifest and a short listing has no owner shortcut in U3.
- `problem_detail` holds the attempt's JSON note (`InventoryNote`: since, tries, missing, foreign, downloading, lost, fingerprint, confirmable, submit, sent_at, missing_root_since, message); a field of the wrong type reads as its default.
- `fetch_manifest` runs outside the queue and the lane with a 10 second timeout and gives None for a magnet, a network error, a timeout, a redirect away from http(s), more than 16 MiB (checked before each chunk is kept), a malformed torrent (an integer too long to read too) or another torrent's hash. Tests inject a fetcher; `AB_MANIFEST_FIXTURE_DIR` makes the default one read `<dir>/<info_hash>.torrent`, never through a symlink or out of the directory, never the network.
- `check_empty_inbox_folder` only reads: an attempt's folder may be cleaned when the attempt is finished, none of its files is `inbox` or still in the folder by a fresh `stat`, and a full empty listing comes at least 24 hours after the one the caller kept (`first_empty_at`). Nothing trashes inbox folders yet.
