## Read-only audit of PikPak and Mikan

All findings below are **code traces at `e80e798c`**. I made no repository changes, ran no tests or models, and contacted no live services. Likelihood estimates are qualitative inferences from the prerequisites for each failure. Backend paths are relative to `backend/src/module/`.

The most consequential gap is that the ledger protects individual cloud operations but does not always preserve the owner’s entire decision. A recoverable file deletion can therefore outlive the request that authorized it, while an accepted download can outlive the decision to remove it.

## Findings ranked by harm

### 1. Critical — Deleting one card can trash another card’s retained, potentially sole copy

`services/bangumi_rules.py:141–175`, `repositories/torrent.py:422–440`, `services/download_removal.py:52–67`, `services/ledger_ops.py:1123–1137`, `domain/ledger_plan.py:634–654`.

- A and B have separate torrent rows with the same hash, which `domain/models/torrent.py:109–124` permits. Each has its own PikPak attempt. B’s stopped collection was dropped, its torrent excluded, and a potentially irreplaceable video retained in the inbox.
- The owner deletes A with files. `owned_hashes` ignores B’s excluded row when deciding which hashes belong exclusively to A. `remove_downloads` then expands the hash into **every** matching torrent ID, including B’s. PURGE selects their files indiscriminately and accepts `INBOX` placement. It never asks `Pack.holds`.
- The database retains B’s excluded torrent and abandoned attempt, but the retained file becomes `TRASH`. PikPak trashes B’s video. The owner gets success for deleting A and never approved deleting B’s copy.
- No ordinary job reverses PURGE. Take-back only recognizes a verified inbox REJECT. Recovery requires the owner to find the file in PikPak’s recycle bin before it expires.
- **Likelihood:** Low, requiring a shared hash and excluded second owner. The consequences include losing the only known copy of an episode.

The converse is also proven. When A and B both have visible rows, the shared hash is excluded entirely from A’s deletion. A can lose its database relationships while its distinct cloud files remain. PikPak ownership must be determined by the authorized torrent IDs, attempts, account and file IDs. The shared-task assumption also affects RSS deletion and recreation through `repositories/rss.py:147–174` and `services/collector.py:175–182`.

### 2. Critical — A PURGE can continue deleting files after the owner is told they were kept

`services/download_removal.py:60–67`, `services/ledger_ops.py:1090–1120`, `services/ledger_executor.py:1361–1397,1496–1557,1669–1709`, `services/bangumi_rules.py:430–480,594–634,637–716`.

- Delete a card containing two videos. The PURGE plan commits first. PikPak trashes the first video and the executor separately commits its placement and clears the active member. The next trash is delayed or temporarily unreadable.
- The operation returns `WAITING`. `remove_downloads` converts every outcome other than `DONE` into false. The enclosing request rolls back its own transaction and returns 502 with **“the card and its files are kept. Try again.”**
- The card remains enabled. The first video is already in the recycle bin. The next ledger tick resumes the second trash and commits the PURGE without deleting the card. A process exit after PURGE commits but before the card mutation commits produces the same split.
- `domain/ledger_plan.py:638–654` records the file operation alone. The intended delete, disable, bury, feed removal or recreation, owner-selected targets and their versions are absent. `services/ledger_runtime.py:78–89` and `ledger_executor.py:565–584,869–887` consequently have nothing to resume for the parent action.
- A manual retry can complete that action if the original targets still qualify. A later unrelated purge also runs all non-stopped pending purges of the account first.
- **Likelihood:** Material, particularly for large cards, slow cloud responses and batch deletion. A crash is unnecessary. Batch delete and disable can finish several purges before one later failure prevents all card changes.

The same durability boundary occurs in `services/bangumi_rules.py:493–524`, `services/rss_feeds.py:216–276`, `services/collector.py:162–221` and `services/subscription.py:423–457,519–532`. Some RSS and subscription messages correctly acknowledge uncertainty. The explicit false assurance about files being kept is in the card-rule response.

### 3. High — Delete or disable with files ignores a running PikPak download

`services/download_removal.py:7–13,58–67`, `services/ledger_ops.py:1103–1109,1123–1137`, `domain/models/ledger.py:246–275`, `services/inbox.py:1154–1181,1198–1283,1496–1525,1812–1820`, `services/tidy.py:336–368`.

- Start an offline task and delete the card with files before inventory has recorded its first `CloudFile`. The task is already durable and running. PURGE finds no file rows and immediately returns `DONE`.
- The owner receives successful deletion of the rule and torrents. `repositories/bangumi.py:390–397` removes the torrent, leaving the attempt with `torrent_id=NULL`. PikPak continues downloading. Given the manifest already fetched at submit, inbox inventory can complete normally.
- The resulting file stays in the attempt folder with placement `INBOX`. Tidy rejects the attempt without a torrent. Empty-folder cleanup explicitly refuses folders containing an inbox file at `inbox.py:2008–2011`. The card no longer exists to offer another deletion.
- **Disable with files** is worse in a different way. `bangumi_rules.py:670–680` retains the torrent and disables the rule. Tidy checks for a card and series but ignores the card’s deleted/active state and the torrent exclusion. The subsequently completed download can be placed in the library. Another disable answers “already disabled” at lines 662–663.
- `inbox.py:926–949` forgets proven finished duplicate tasks only. That operation preserves their files and does not implement deletion of running downloads.
- **Likelihood:** Material whenever an owner stops following a show while downloads are pending.

There is a related unsent orphan. Delete a card after its attempt was created but before its first successful send. `_recover` can create its folder, but `_torrent_url` returns `None` and `_recover_unsent` reaches the withdrawal check only under `if url` (`inbox.py:576–580,1055–1110`). The orphan can remain `SUBMITTING` indefinitely with an empty folder. It is absent from the attention states.

### 4. High — Removing a card while a PLACE is in progress destroys the identities needed to record the move

`api/v1/bangumi.py:80–91`, `services/bangumi_rules.py:430–439,470–475`, `concurrency/mutation.py:240–256,309–346`, `services/ledger_executor.py:613–635,1669–1686`, `repositories/ledger.py:735–772`.

- A first placement has verified the video in `prepared/`. The executor sends its move to the Season folder. While PikPak is answering, the owner deletes the last card **without** files.
- The executor holds `downloader_lane()` without naming the card. The delete requires no downloader lane and refuses only an open RELOCATE. The HTTP route adds no other guard.
- `repositories/bangumi.py:373–399,440–470` deletes the torrent, card and orphan series. The member and slot cascade away. The attempt and ledger step remain. The step retains its frozen `target_slot_id` as an integer (`domain/models/ledger.py:144–158,377–406`).
- PikPak completes the move. Verification tries to assign the now nonexistent slot to `cloud_file.slot_id`. The savepoint catches the foreign-key failure. `_stop` records the actual sighting and stops the op with `ledger_refused`, but placement remains `PREPARED`. The owner got successful card deletion and can later see a stopped operation.
- Retry checks the same frozen target. Even the offered one-episode discard cannot complete. `_park` tries to assign the deleted slot ID again (`ledger_executor.py:685–755`, `domain/op_kinds.py:186–191`). That update violates the same foreign key. When another card preserves the slot, `_bind_member` instead refuses because the torrent’s member was deleted (`ledger_executor.py:1717–1721`).
- **Likelihood:** Low to moderate, especially during a slow move or an operation left awaiting recovery. The gap is wider than the duration of the original API call.

This concerns a file actively being moved by AutoBangumi. It is separate from the accepted case of an owner-kept file with no torrent.

### 5. High — A PikPak relocation can finish all cloud moves and then fail the database commit permanently

`domain/models/series.py:20–43`, `repositories/series.py:49–57`, `services/relocate.py:348–407,512–580,173–198`, `services/ledger_executor.py:565–584,632–646,869–887`.

- Two non-Mikan series have the same normalized title and null cour, in seasons 1 and 2. They are valid distinct fallback identities. The first has a placed video.
- Edit the first series to season 2 and a different display title or year so its destination root differs from the second series’ root. The folder check passes. The survey checks folder ownership, episode keys, account and slot occupancy. It does not check the fallback identity constraint.
- The API returns 202 and opens RELOCATE. Its moves and intermediate verifications commit. PikPak now holds the renamed files at the new destination.
- `commit_relocation` changes the series season and canonical title but leaves `normalized_title` unchanged. Updating the series violates `uq_series_fallback_null_cour`, also present in migration `0006_series_fallback_partial.py:31–39`. The equivalent non-null-cour index has the same issue.
- The final transaction rolls back, leaving the original series rule, already moved files and an unfinished operation. The executor handles lost ledger writes and stale rows here, but the unique constraint failure escapes. The tick logs the failure. Every subsequent recovery tries the same conflicting final write. The owner’s page continues to present a move in progress and blocks another location correction. The ordinary owner-answer interface requires `NEEDS_OWNER`.
- **Likelihood:** Low, specific to fallback identities and a season correction colliding with another series. No concurrent writer or cloud failure is necessary.

### 6. High — Tidy can accept stale rule inputs and place a first episode under the old name

`services/tidy.py:282–325,336–368,423–437,451–507`, `services/bangumi_rules.py:287–295,383–397`, `services/relocate.py:323–335,433–444,464–478`.

- Tidy reads a complete inbox attempt, including its card, series, title, season, offset and save path, then releases the queue for its cloud checks. There is no library file or slot yet.
- The owner edits the title or offset. That edit takes the lane before tidy does. The attempt is accounted for, so relocation correctly chooses the database-only branch and commits the edit with a 200 response.
- Tidy resumes, finds no open RELOCATE, creates the slot using the earlier context and ensures the earlier Season folder. Its final `_read` compares only the set of file IDs. The same file still qualifies.
- PLACE commits the old name, episode key and target folder. The rule and series retain the newly accepted values. The file is now official and is no longer eligible for normal tidy. No relocation exists to reconcile them.
- The ledger branch returns before the qBittorrent rename-lock guard, so the scheduler’s rename lock does not exclude this edit.
- **Likelihood:** Low to moderate around first inventory, particularly when the owner corrects a newly created card while its files are being checked.

A separate ordinary PLACE risk is the destination folder itself changing. `_step` only rechecks the path for destinations present in `rules.destination(op)` (`ledger_executor.py:818,1203–1243`). Normal PLACE has no such mapping. If the owner moves the Season folder after it was selected but before the file enters it, a full name listing can still succeed by ID. The executor can place and mark the video official outside the configured path. A subsequent tidy does not revisit its placement. RELOCATE and confirmed legacy-fill have additional guards against this sequence.

### 7. High — Mikan can accept the subscription decision before any durable local record exists

`services/subscription.py:325–364,385–391,652–674,761–818,855–904`, `services/bangumi_rules.py:527–590`.

- Subscribe a show whose subgroup has a disabled or buried tombstone. Mikan accepts the POST at line 770. Exit before the revival commit at line 808.
- Mikan is subscribed. The local tombstone still prevents the scheduled refresh from rebuilding the show. There is no restart job to replay the explicit revival. The owner gets no completed response and, after reloading, the subscribed subgroup opens the unsubscribe dialog (`webui/src/components/mikan/mikan-expand.vue:183–189`).
- The inverse occurs on card unsubscribe at line 664 and Mikan-page unsubscribe at line 869. A crash before or between the local target commits leaves Mikan unsubscribed and remaining cards active, possibly retaining files the owner asked to remove.
- A fresh explicit subscription or repeated unsubscribe can reconcile the state. The normal refresh cannot infer the lost choice, including whether to keep files.
- **Likelihood:** Low per request, with a larger exposure for multi-card removals and slow purges.

Two narrower sequences require no process exit.

- **Independent subgroup requests.** A subscribe for subgroup A is waiting on Mikan. A second subscribe for subgroup B registers a later `_Intent` for the same show before it obtains `_one_show`. A succeeds remotely and is then refused locally as `superseded`. With a tombstone for each subgroup, B revives only B (`bangumi_rules.py:565–567`). Both remote subscriptions can exist while A remains blocked locally. The 409 says the newer request decides, though it never addresses A.
- **Partial multi-card unsubscribe.** One target has already committed `_keep_card` or `_local_bury_rule` when a new request or login epoch invalidates the remaining targets. `_act_for_account` rechecks at line 551. `mikan_unsubscribe` reraises at lines 895–898 without attaching the completed-target progress. `_superseded` or `_login_changed` says nothing local changed, even though at least one target did. This affects shows with multiple applicable cards.

These are distinct from the ten accepted Mikan gaps.

### 8. High — The WebUI discards the backend’s warning that a Mikan POST may already have succeeded

`services/mikan_errors.py:67–94`, `api/response.py:19–21`, `webui/src/api/mikan.ts:25–45`, `webui/src/utils/mikan.ts:141–174`, `webui/src/i18n/en.json:934–935,948–950`.

- Mikan accepts a subscribe or unsubscribe but the response is lost or unreadable. The backend retains the local state, returns 502 and explicitly supplies `remote_state="unknown"`.
- The response interceptor preserves the body in `detail`. `toMikanError` copies selected fields but drops `remote_state`, `remote` and progress data. `errorKey` therefore cannot select `mikan.errors.remote_unknown`. It chooses `mikan_unreachable` or `mikan_unexpected`.
- Both the subgroup page (`components/mikan/mikan-expand.vue:65–71,225–231,333,947`) and card dialog (`components/ab-unsubscribe-dialog.vue:92–102,116–133`) can tell the owner **“Nothing was changed”** after a successful remote effect. Loss of the connection to AutoBangumi itself also becomes that assurance through status zero.
- Reloading or explicitly retrying may reveal or correct the remote result. Nothing reconciles it automatically.
- **Likelihood:** Material whenever a POST has an ambiguous network outcome.

The Mikan-page unsubscribe also checks for an existing relocation only after the remote POST when `keep_bangumi=false` (`subscription.py:855–879,452–453`). The result can be remote unsubscribe, local refusal and a 409 about the relocation. That refusal can be retried when the move ends. Its remote metadata is similarly discarded by the WebUI.

### 9. High — Stopped collection trash has no committed intent or per-file receipt

`services/pack_actions.py:226–267,357–423,425–460,514–532`, `repositories/ledger.py:446–469`.

- A stopped failed attempt has two recorded inbox videos. The owner confirms trashing both. The first trash lands and reads back successfully. Exit before the second trash or before the final `_release` transaction.
- PikPak has the first file in trash. The database still describes both as `INBOX`, with their earlier sightings. The attempt remains failed and there is no ledger op to resume. A later refusal during the other episode actions can leave the same stale receipts without a crash.
- The regular inbox pass does not inventory failed attempts. A repeat drop with trash can reconcile these files through `_look` and `_left`. The UI truthfully tells the owner to press again for `trash_unconfirmed` (`webui/src/i18n/en.json:1714`).
- However, choose the offered redownload instead. `_redownload` abandons the old attempt and queues another without releasing the stale file. Once the later attempt completes without a waiting episode, `_status` drops the collection from the view. The abandoned attempt is absent from attention, and its stale `INBOX` row prevents folder cleanup.
- **Likelihood:** Low to moderate for interrupted or large stopped-pack drops. Cloud calls are sequential and all their bookkeeping waits for the end.

### 10. High — A previous PikPak task can impersonate a newer attempt and even suppress submission of a different row

`services/torrent_status.py:65–120`, `services/downloader/pikpak/adapter.py:112–114,144–203,219–249`, `services/downloader/pikpak/tasks.py:42–49,179–202,259–310`, `services/collector.py:505–553`.

- Attempt A completed. The owner starts B for the same torrent. PikPak’s listing still contains A, potentially alongside B. The adapter discards task identity and prefers completed over running, stalled and error.
- `_row_status` uses B’s attempt state only to suppress an absent or broken online result while B runs. A completed A passes through and appears as `completed` at 100% while B is downloading. A terminal failed B can inherit A’s success too.
- A completed single-file task can supply a synthetic file entry from the task’s filename and size, without a current read of that file. Collection resolution can include direct files from the shared save folder. Neither establishes the active episode’s identity.
- A later listing without A may correct the display. No stored association forces correction while both remain present.
- The season collector gives this a lasting write consequence. If a tracked row elsewhere supplies the same hash and an existing task, even an error task qualifies for the hash set. A new collection row is inserted `downloaded=True` without its own attempt. Dispatch skips it and the owner can receive “All episodes … already in download client.” A fresh manual download can correct the row.
- **Likelihood:** Material for redownloads and duplicate tasks, lower for cross-card collector suppression.

### 11. Medium — An older PLACE can write the completion marker of a newer download

`services/ledger_executor.py:929–955`, `services/bangumi_download.py:195–204,224–246`, `repositories/torrent.py:687–704`, `domain/card_completion.py:82–98`.

- A completed attempt has a PLACE waiting for recovery or owner retry. A new download is allowed because the earlier attempt is no longer live. Queueing clears `renamed_at` and `renamed_file_count` but leaves the previous `rename_status` untouched.
- Dispatch records the newer attempt as downloaded. The older PLACE now finishes. `_project_torrent` checks for a newer attempt only when `placed_by_op` is false. A successful PLACE or REPLACE bypasses that check and writes `renamed_at`, file count and `DONE` on the shared torrent row.
- The older file is genuinely placed. The newer transfer can still be running or fail. `done_since` prefers `renamed_at` before examining the newest attempt, so the homepage can count it as done under the newer download’s row.
- Later successful placement can overwrite the marker. A failed or abandoned newer attempt need not remove it.
- **Likelihood:** Low to moderate for redownloads of episodes with outstanding operations.

### 12. Medium — Automatic inbox cleanup can invalidate an offered take-back

`services/inbox.py:1994–2039,2065–2098`, `services/ledger_center.py:163–166,219–229`, `services/ledger_ops.py:837–883`, `services/ledger_executor.py:1473–1481,1567–1606`.

- Reject a single-file inbox release. The rejected video is trashed and the REJECT retains its original attempt-folder ID. The attempt is complete and the folder is now empty.
- Two qualifying empty listings at least a day apart allow cleanup to trash the folder. The cleanup check does not reserve the destination for a still-takeable rejection.
- The version center still offers take-back. It opens a RESTORE using the original parent. PikPak’s `children` returns an incomplete walk for a missing or trashed folder (`services/downloader/pikpak/drive.py:669–679`).
- `_check_name` waits before sending any untrash. The video stays trashed, its ledger file claimed and the operation running. The owner receives `WAITING`. Every recovery repeats the missing-parent check. Attention lists only `NEEDS_OWNER` operations, and there is no operation to recreate or restore the required folder.
- **Likelihood:** Material for delayed changes of mind after rejection. No concurrency is required.

### 13. Medium — Files retained from a stopped collection lose their durable owner-facing listing

`services/pack_view.py:372–427,449–493,539–609`, `services/pack_actions.py:257–267,380–396,441–460`, `services/ledger_center.py:418–432,608–629`.

The owner drops a stopped collection containing a candidate for an episode whose existing video audit says `no_file`. The pack correctly excludes the candidate from trash. The file remains in PikPak and the attempt becomes abandoned. The confirmation can explain that a file will stay, but the subsequent shelf shows the unwanted collection and a download-again control without the retained files.

There is no automatic subsequent placement or owner-facing inventory of every such file. A new download or changed audit can remove even the collection-level evidence. This is the reopened retention gap. Its persisted facts and reader are detailed below.

**Likelihood:** Deterministic for a qualifying retained file, with occurrence dependent on incomplete packs and missing old videos.

### 14. Medium — A stopped inbox take-back is described as historical recovery of the official video

`webui/src/components/ledger/ledger-op-card.vue:46,76–83,133,144–160,212,276–285`, `webui/src/utils/ledger.ts:726–764`.

Reject an alternate release while an official video remains in place. Start take-back and let the untrash encounter a name collision or refusal. The ledger has a stopped inbox-return operation and the original active video remains official. The WebUI calls it “Historical restore” and can say the episode has no verified video. Unconfirmed guidance refers to the Season folder and old swap record. Retry can settle the actual inbox operation, but the guidance remains incorrect throughout the stop.

**Likelihood:** Deterministic whenever this form of take-back enters the affected stopped-operation UI.

### 15. Low — Relocation folder creation and old-root cleanup can produce false cloud records

`services/relocate.py:323–346,480–499,607–660,684–692`.

- RELOCATE can create the destination Season folder, then fail reading or creating `.versions/`. The response says nothing changed. The database has no operation and the new empty folder remains.
- At the other end, `_clean_root` sends `trash(parent)` and immediately reports “old show folder trashed” without read-back. An acknowledged asynchronous write that does not land leaves the terminal cleanup record disagreeing with PikPak. If the Season trash only becomes observable on a later pass, `_clean` calls `_clean_root` with `parent=None`, so the old show root is skipped permanently.
- No ordinary later cleanup revisits a terminal result.
- **Likelihood:** Low. These traces concern empty directories.

## Which facts should determine torrent and homepage status?

Three separate questions require separate identities.

| Question | Durable facts | Permitted live refinement |
|---|---|---|
| Is this row waiting to send? | Current torrent ID, queue/eligibility state, active owner, applicable refusal and newest attempt | None needed |
| What happened to this download? | Newest `DownloadAttempt.id` for the torrent, `account_key`, `state`, `problem`, note, `finished_at`, `pikpak_task_id`, `root_file_id`, inventory | Only the matching account and task ID, with compatible verified root and progress |
| Does this episode have a playable video? | Active slot member and its exact `file_ref`, account, cloud file ID, official placement, slot and sighting, plus the supplying attempt when applicable | A newer observation of that same file or attempt identity |

`domain/models/ledger.py:253–275` already makes the account/task pair unique and retains the transfer root. `services/downloader/pikpak/drive.py:506–551` already exposes a bulk task listing keyed by task ID. Its `task_state` representation at lines 205–232 would also need progress for the torrent view.

A missing or unproven current task must never select a different task merely because the hash matches. Use the attempt’s durable phase and distinguish absence, failure, abandonment, inventorying and an unavailable listing. Keep hash-based handling for genuine legacy/non-ledger rows. A completed transfer alone cannot prove an official file still occupies its recorded location.

**Affected readers**

- `api/v1/bangumi.py:190–196`, `api/v1/rss.py:397–403` → `services/torrent_status.py:51–145` → `repositories/torrent.py:168–178` and PikPak `adapter.py:112–203`. The corresponding UI consumers are `webui/src/components/ab-bangumi-torrents.vue`, `ab-rss-torrents.vue` and `utils/torrent-look.ts:3–35`.
- `scheduler/jobs/cloud_status.py:19–29` → `services/card_status.py:49–77,104–118` → PikPak `adapter.py:219–249`. The in-memory observations currently collapse all attempts of a hash.
- `repositories/torrent.py:301–404`, `domain/card_completion.py:29–72,82–109`, `services/card_status.py:83–101`, `api/v1/bangumi.py:46–52`. The active-file join currently uses the official file only for owner-kept members with no torrent. Normal members inherit the active torrent’s newest attempt, even when a different attempt supplied the verified file. UI readers include `webui/src/store/bangumi.ts:113–114` and `components/ab-bangumi-card.vue:24–28,51–54`.
- `services/ledger_executor.py:929–955` and `services/bangumi_download.py:195–204` write the shared completion markers and must preserve their attribution across redownloads.
- `services/collector.py:505–553`, reached from `api/v1/rss.py:498–507`, must use the ownership of the actual ledger row before suppressing a new submit. `services/download_submit.py:65–67` already delegates ordinary PikPak submission to inbox dispatch.
- The separate `services/renamer.py` reader is bypassed for PikPak by `scheduler/jobs/rename.py:94–104`.

The homepage snapshot currently only subtracts from database completion. An older successful task alone cannot turn a database-incomplete episode into a completed one. It can conceal a relevant broken observation, while an old failed task can wrongly subtract a valid completed episode. Preserve the current scan-time guard, saved observation for omitted identities, and database-only homepage reads when changing the observation key.

The `Torrent.downloaded` field itself serves multiple meanings. Dispatch sets it for a live attempt, inventory can repair it on completion, `_hold_asked` sets it for a refused collection with no task (`inbox.py:877–886`), and `_exclude_unused` sets it to suppress an unwanted pack. Its value alone cannot establish a task, completion or file presence.

## How to list retained files without another table

The durable starting point is **all abandoned attempts for the account**, including attempts whose torrent relationship has subsequently been cleared.

1. `domain/models/ledger.py:246–277,329–354` retains attempt ID, account, info-hash, inbox folder, task/root evidence, and individual cloud file IDs, manifest indexes, source relative paths, kind, size, placement, last sighting, parent, name and operation claim. A retained recorded file remains `INBOX`, often without a slot or member.
2. Include unrecorded candidates from `InventoryNote.foreign_ids`, `foreign`, `foreign_sizes` and `left_inbox` through `services/attempt_note.py:390–405`. `services/pack_view.py:504–522` already combines these with recorded inbox files and can recognize a hash-named file through verified root and unique size.
3. Reuse `pack_view.py:449–453,483–493,539–584` to annotate **currently** protected candidates from the legacy audit, manifest and episode mapping. The exact historical reason a file was retained is not persisted as a flag. Current missing-video evidence can change independently of the retained file. A file kept by an explicit keep-all choice can have the same persistent shape.
4. Later drop processing can release a moved or trashed file to `placement=GONE`, preserving the actual sighting (`repositories/ledger.py:446–469`). A verified PURGE can move a recorded file into `TRASH`. Redownload creates a different attempt, leaving earlier files intact. Deleting the card clears `attempt.torrent_id` while retaining the attempt, hash and files. An abandoned attempt never becomes complete through the ordinary inventory pass.

`Pack.json` already returns a separate `held` list at `pack_view.py:275–300`, including on some `unwanted` packs. The shelf at `webui/src/components/ledger/ledger-unwanted.vue:15–65` does not render it. `PackFile.json` at lines 217–219 omits the attempt ID and full source path. Rendering this existing list would cover only the subset that still has a visible pack.

A durable view can be returned alongside `collections` by `services/ledger_center.py:232–269`, served by `api/v1/ledger.py:237–246`, or as an account-scoped section of `attention`. Use `file_json` at lines 118–128, `seen_files`, and `inbox_foreign`, with optional torrent/card/series and current protection annotations. It must survive exclusion, newer attempts, disappearing pack status, missing slot membership and a null torrent ID. Label the evidence as last-known inbox files when no current cloud read is available.

## RESTORE inventory and actual confusion

`domain/ledger_states.py:49–56` persists a shared `restore` value.

| Meaning | Producer | Durable discriminator |
|---|---|---|
| Historical swap recovery | `services/legacy_swaps.py:355–421`, `domain/ledger_plan.py:726–741` | `legacy_swap_id` populated, no attempt, UNTRASH to `OFFICIAL` with a target slot and activation |
| Rejected release taken back | `services/ledger_ops.py:837–883`, `domain/ledger_plan.py:677–691` | Attempt populated, no legacy swap, UNTRASH to `INBOX` without a target slot, potentially including subtitles |
| Shelf/recovery swap-in planner | `domain/ledger_plan.py:599–617` | `plan_restore` has test references only, no production caller in the reference inventory |

**Backend readers**

- `domain/op_kinds.py:194–205,219–222,280–288` dispatches both live forms to `_Restore(_Swap)`, with official-taking and historical-swap policy. The shared policy describes more than an inbox return actually does.
- `services/ledger_executor.py:436–466,722–738,805–847,869–897,1638–1667` consumes those rules for owner answers, guards, rollback and commit. The official guard considers only activating steps (`957–979`). Both live plans lack a recovery step required for rollback. Historical swap settlement explicitly requires `legacy_swap_id`.
- `ledger_executor.py:1669–1744` correctly distinguishes the destinations. Historical recovery binds and activates the member. Inbox take-back restores `AWAITING_OWNER` and `PENDING` without changing the active member.
- `services/legacy_swaps.py:338–343` checks the swap ID when dismissing an old swap. `services/ledger_center.py:272–322` serializes the shared kind, IDs, step destinations and permitted owner answers. Episode history selects operations by `target_slot_id`, so an inbox take-back without one also falls outside that slot’s operation history.
- Other kind filters in `repositories/ledger.py:668`, `services/jellyfin.py:173`, `services/ledger_ops.py:1099,1154`, `services/name_holder.py:253,284`, and `services/relocate.py:85,608` select other operation kinds. `ledger_holds.py:119–128` emits generic stopped-operation notices. None of these assigns historical recovery semantics to take-back.

**WebUI readers**

- `webui/types/ledger.ts:39,330,461` declares the shared kind, nullable historical swap ID and separate historical action vocabulary.
- `webui/src/components/ledger/ledger-center.vue:254–255` correctly matches a historical operation by `legacy_swap_id`. `ledger-swap-card.vue:19,176` emits the historical action.
- `components/ledger/ledger-op-card.vue:46,76–83,133,144–160,212,276–285` incorrectly treats every `restore` as historical. Its title, effect, vacancy explanation and warning follow that assumption.
- `utils/ledger.ts:726–764` incorrectly derives official-video playability from the first RESTORE video step regardless of destination. An inbox take-back should report the official video unaffected.
- `i18n/en.json` and `i18n/zh-CN.json:1247,1256,1280–1281,1332–1337` contain the corresponding historical strings. The historical owner action is separately worded at line 1412.

I found no trace in which taking back a rejected release actually activates it or updates an unrelated historical swap. The proven confusion is the owner-facing interpretation and the shared policy classification.

## Paths checked that are sound for this defect class

- **Ordinary inbox submit** — `services/inbox.py:733–761,796–819` commits the attempt before folder creation and the sending marker before the offline-task request.
- **Uncertain submit recovery** — `inbox.py:1055–1130` distinguishes a proven unsent request from one that may already have reached the drive.
- **Duplicate task handling** — `inbox.py:497–503,926–949,966–1025` restricts forgetting to proven-own finished attempts, with `delete_files=false` in `downloader/pikpak/drive.py:564–579`.
- **Successful inventory after a lost dispatch receipt** — `inbox.py:1812–1820` marks the torrent downloaded in the completion turn, repairing the ordinary missing refresh receipt.
- **Manual redownload and pack redownload queueing** — `bangumi_download.py:224–246` and `pack_actions.py:514–532` commit eligible queue decisions before waking dispatch. A lost wake is covered by refresh.
- **Ordinary ledger operations** — `repositories/ledger.py:548–594,735–772` and `ledger_executor.py:539–584,1361–1397,1669–1686` persist plans, claims and sent markers, verify by ID and recover unfinished operations.
- **Ordinary replace, switch and reject** — `ledger_ops.py:453–483` rechecks inputs before opening the durable operation. Official video rejection is refused at lines 778–779.
- **Legacy binding and fill** — `legacy_binding.py:325–360,487–517,621–669` binds confirmed evidence and retains the approved scope with the opened placement operation.
- **Historical swap restoration** — `legacy_swaps.py:355–421` opens the operation with the old swap identity before untrash. The executor records historical settlement in the committing transaction.
- **Relocation under valid, stable identities** — `relocate.py:512–580,173–198` persists the move plan, destinations, reservations and claims before moving media, then commits the rule, slots and targets together.
- **Pending resolution** — `pending_resolve.py:91–135` performs read-only Mikan resolution, rechecks the queued identity and commits finalization or retry bookkeeping.
- **Mikan account RSS binding** — `mikan_account.bind_rss` verifies the account and feed, checks the login epoch and serializes the binding write. It sends no subscription mutation.
- **Homepage scan publication** — `card_status.py:49–77` preserves the previous snapshot on failure or cancellation and prevents overlapping scans. The remaining defect is the hash identity used within that otherwise guarded publication.