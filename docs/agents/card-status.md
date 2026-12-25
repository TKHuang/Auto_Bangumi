# The homepage card's X/Y

Read this before you change how a card counts its episodes, `GET /bangumi/get/all`, the downloader scan behind the counts, the downloaders' `get_hash_status_map`, or the homepage's polling and its refresh after a re-download. Paths are under `backend/src/module/` unless they start with `tests/` (`backend/src/tests/`) or `webui/`.

The card's `X/Y` is how the owner sees at a glance that PikPak failed or lost an episode. It must be on screen the moment the homepage opens, never behind a spinner that waits for PikPak (a whole-account scan takes 10-17 s). A re-download must show on the card at once, and a completion or a cloud error must reach an open page by itself.

## The rule

- The database decides whether an episode is there (`domain/card_completion.py` `done_since`): its torrent is downloaded and renamed (`renamed_at`), or its newest download attempt is `complete` (`finished_at`). A re-download writes `downloaded=False` (PikPak) or `renamed_at=None` (qBittorrent) and commits, so the episode stops counting in that commit, with no change to the re-download code.
- The last downloader scan may only take a done episode away (`shows_done`): when it saw the episode's hash broken (`error`, `missing`, `missingFiles`) and the scan started after the database learned the episode was done. It never adds an episode: PikPak keeps the old `completed` task of a re-downloaded hash, and it outranks the new one. An in-progress state never takes one away: PikPak's task list lags the database by 1-2 minutes.
- An episode is the torrent that stands for it (`repositories/torrent.py` `card_episodes`): a slot's active release, whichever card it belongs to, or a torrent in no slot. A slot whose official video is a file the owner kept (Item 31) is done while the ledger holds it `official` and last read it `live`; no scan reaches it. A slot with no active release is not done. A torrent in no slot whose manifest makes it a collection (`LedgerRepository.pack_torrents`) is no episode: while it downloads, waits or stopped short it adds nothing to `Y`, so a season of 12 with a pending pack still reads `12/12`; its episodes count through their slots. A disabled card has no completed count.
- `GET /bangumi/get/all` returns `torrent_count`, `episode_count` and `completed_count` together (`services/card_status.py` `list_cards`), in at most three SQL statements for fewer than 500 cards (the third reads the manifests of the downloads in no slot), without the downloader. A card whose show a RELOCATE moves also carries `relocating` (`services/relocate.py` `relocating_cards`, one more read of the open RELOCATE ops; the key is left out for every other card, so their JSON is as before).

## The scan

- `services/card_status.py` `CLOUD_STATUS` (`CloudStatus`) owns the snapshot, in memory only: for each hash, what the last scan that read it saw and when that scan started (`domain/card_completion.py` `CloudObservation`). `refresh(hashes, scan)` runs one scan at a time (a second call returns at once) and keeps the snapshot when a scan raises, times out (`CLOUD_SCAN_TIMEOUT`) or is cancelled. A finished scan replaces only the hashes it asked for (`after_scan`): a hash it left out, such as one of a card disabled for a while, keeps its observation and that observation's time, so a known error is on the card the moment it is enabled again, and the time rule still lets a later completion count. A state of a hash not asked for is ignored: PikPak answers every task, but resolves files only for the hashes asked.
- The `cloud_status` schedule (`scheduler/jobs/cloud_status.py`, interval `rename_time`, 600 s in prod) runs as soon as it is added, which warms the snapshot at startup; `/program/stop` and `/program/restart` include it, and shutdown cancels it. The job reads the done hashes of the enabled cards (`done_hashes`: by the database, never by the last scan, so a hidden episode is read again and comes back once fixed), closes its session, then asks the downloader. With no done episode it asks nothing and the snapshot stays as it was.
- `get_hash_status_map` raises when the downloader cannot answer. An empty map would read as "the downloader holds nothing". PikPak's also raises when a folder of a completed task cannot be read (`resolve_task_files(..., raise_on_error=True)`): it says `missing` only when PikPak answered that the folder is not there, never for a timeout.

## The WebUI

- `webui/src/store/bangumi.ts` reads the counts with the list, one request; the card never shows a spinner.
- `webui/src/components/ab-bangumi-torrents.vue` reads the list again (`getAll({ force: true })`) after a single re-download, and after a batch with any accepted.
- `webui/src/pages/index/bangumi.vue` reads the list every 60 s while the tab is visible (`HOME_POLL`), and skips a round while the rule window or the batch confirmation is open over it.

## After the owner's Download (PikPak)

- The ledger tick runs early: each time one of the owner's re-downloads is sent (`scheduler/jobs/rss_refresh.py` `_submit_to_inbox` calls `_send_woken`'s `on_submitted` right after it records a row whose attempt is live), `scheduler/jobs/rename.py` `wake_ledger_soon` wakes the `rename` schedule at +30 s and +120 s (`LEDGER_WAKE_DELAYS`) through `AsyncScheduler.wake_later`. An attempt PikPak finishes at once is then `complete` in about 30 s, so the card counts it at the next poll, not at the next tick (`rename_time`, 600 s; Re:Zero EP23 waited 4.5 minutes). A batch's first sent row starts the wakes at once, without waiting for the sends after it; a send that is refused, fails or sends nothing wakes nothing, even while another attempt is live. A burst of clicks keeps one pending wake per delay; a wake that finds no live attempt (`submitting`, `downloading`, `inventorying`) wakes nothing; `/program/stop` (`remove_schedule`) and `scheduler.stop()` cancel the pending ones, so none wakes a schedule started again. The refresh wakes nothing, and `rename_time` is unchanged.
- The Torrents window (`GET /bangumi/torrent/{id}`, `services/torrent_status.py` `bangumi_torrent_status`) reads the database first, back to back, and PikPak's task list after it. From the click until the episode is done the database alone places each row, first rule that applies: the next dispatch sends it (`queued`, or `refused`); its newest attempt is `submitting` (`queued`); it is `downloading` or `inventorying` (what the task list says, unless it shows no task or a broken one, `CLOUD_BROKEN_STATES`, which is an old task of the hash: then `downloading`); the task list (a `completed`, `error` or `missing` it shows is what the row says); the downloader unreachable; with no task of the hash listed, done by `done_since`, the card's own rule (`archived`), else `missing`. So the window never says `missing` while PikPak has not listed the new task yet, and `archived` is the fallback for an episode the card counts that the task list does not show.

## Invariants and their checks

| Invariant | Model rule (`.claude/skills/card-status`) | Check that fails |
|---|---|---|
| A re-download shows at once and stays out until it completes | `RedownloadShowsAtOnce` | `tests/test_e2e/test_redownload_card.py` |
| The scan never adds an episode | `NeverUpgrades` | `tests/test_domain/test_card_completion.py` `test_never_upgrades`, `test_redownload_card.py` |
| A scan older than the database's fact never hides it | `NoStaleTakeaway` | `test_card_completion.py` `test_no_stale_takeaway`, `test_redownload_card.py` stale error |
| A seen break stays shown through a failed or overlapping scan, or one that left it out (its card disabled, then enabled) | `BreakStaysShown` (`DropUnscanned.cfg`) | `test_card_completion.py` `test_a_hash_left_out_of_a_scan_keeps_what_an_earlier_scan_saw`, `tests/test_e2e/test_bangumi_crud.py` `test_a_known_error_is_on_the_card_the_moment_it_is_enabled` |
| A seen break stays shown through a failed or overlapping scan | `BreakStaysShown` | `tests/test_services/test_card_status.py`, `tests/test_services/test_pikpak.py` and `test_qbittorrent.py` (raise, not `{}`) |
| A folder PikPak cannot read is never missing | `NoStaleTakeaway` (`ReadFailIsMissing.cfg`) | `tests/test_services/test_pikpak.py` `TestStatusMapReadsBeforeItSaysMissing` |
| The snapshot can hide a broken episode | `NeverHidden` (fails, the witness) | `tests/test_services/test_episode_completion.py` `test_active_release_gone_from_downloader_is_not_done` |
| The list never waits on the downloader | none | `tests/test_api_contract/test_bangumi.py` `test_get_all_returns_counts_without_the_downloader`, `test_get_all_answers_while_a_scan_hangs`; `tests/test_architecture.py` `test_the_card_list_never_reaches_the_downloader`; `tests/test_api_contract/test_batched_counts.py` (at most 3 statements) |
| The scan runs at startup and on its schedule | none | `tests/test_scheduler/test_cloud_status_schedule.py` |
| The WebUI reads the counts with the list, every minute, and after a re-download | none | `webui/src/home-card-contract.test.ts`, `webui/src/pages/index/bangumi.test.ts`, `webui/src/components/ab-bangumi-torrents.test.ts` |
| An instant PikPak finish reaches the card about 30 s after its own send; a burst wakes the tick once per delay, the second wake is skipped once nothing is live, a send that is not made wakes nothing, and stop or `/program/stop` leaves no wake | none | `tests/test_ledger/test_manual_redownload_wake.py` `TestARedownloadWakesTheLedgerEarly`, `tests/test_scheduler/test_engine.py` `TestWakeLater` |
| The Torrents window never says `missing` for a re-download in flight, and says `archived` when the card counts it and the task list shows no task | none | `tests/test_ledger/test_manual_redownload_wake.py` `TestTheTorrentsListNeverSaysMissingWhileARedownloadRuns` |

Each test's docstring starts with what the card is for. When one fails, fix the code and leave the check as it is.

Prove a change end to end offline with `.claude/skills/verify/features/home-card-status.md` (a hung and a failed scan, PikPak errors and a re-download, in the built WebUI).

## Deliberate behavior changes (from the live count of `/completion-status`)

| Case | Before | Now | Why |
|---|---|---|---|
| qBittorrent: downloaded, seeding, not renamed yet | done | done once renamed (at most one rename tick) | the scan only takes away; an old seeding torrent would keep a re-download counted |
| PikPak legacy row: downloaded, never renamed | by the PikPak phase | not done | the same; a missing episode on the card points the owner at the stuck row |
| Done, while PikPak says `downloading` (lagging list, re-seed) | not done | done | the database decides progress; `downloading` is not a cloud error |
| Newest attempt `abandoned` or `failed` | by the old task | not done | the newest download did not succeed |
| qBittorrent: rename conflict or error, in no slot | done while seeding | not done | the owner has to act; showing it is right |

## Known limits

- A scan is all or nothing: one batch whose folder cannot be listed fails the whole scan, and the last one stays.
- After a restart, until the first scan finishes (about 15 s on PikPak), the cards count from the database alone: a cloud error shows late, nothing shows done that is not.
- A cloud error reaches an open page within one scan interval plus one poll (600 s + 60 s). The page shows no sign that the scan is old; `CLOUD_STATUS.last_error` is only logged.
- The Torrents window (`GET /bangumi/torrent/{id}`) still asks the downloader live, after the database; a row the database does not place (not downloading, not done) shows what the task list says.
- A download PikPak finishes more than 120 s after its send reaches the card at the next scheduled tick; a row sent while an earlier row's wake of the same delay is pending rides that wake, so its own wakes may come sooner than +30 s and +120 s. A wake that finds the rename lock held by a rule edit or a title change is lost; the scheduled tick catches up.
- The time rule compares the scan's start with `renamed_at` / `finished_at` on the UTC wall clock (`utc_naive_now`). It assumes that clock only moves forward: if it steps back, a scan can start "before" a completion it ran after, and an error it saw no longer takes the episode away until a scan starts after the completion again. The model's `Tick` only moves forward, so TLC does not cover a clock that steps back.
- A hash no scan asks for any more (its card deleted, or disabled) keeps its last observation in memory until a scan reads it again or the process restarts: a few hundred small entries at most.

## Removing either half breaks the card

- Drop the snapshot and count from the database alone, and the card no longer shows a PikPak error: the reason it exists.
- Ask the downloader on the request again, and the homepage waits 10-17 s on PikPak, or shows spinners that may never resolve.
