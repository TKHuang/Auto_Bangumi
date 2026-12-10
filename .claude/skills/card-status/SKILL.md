---
name: card-status
description: Model-check (TLA+) the homepage card's X/Y for one episode against the in-memory downloader snapshot that overlays the database (the database decides done, the snapshot may only take a done episode away), with a re-download, a completion, a cloud break, a scan that fails or is cancelled, a scan that leaves the episode out (its card disabled), two scans at once and an app restart at any step. Use before and after changing domain/card_completion.py, services/card_status.py (CloudStatus.refresh, list_cards, done_hashes), scheduler/jobs/cloud_status.py, repositories/torrent.py card_episodes, the downloaders' get_hash_status_map, api/v1/bangumi.py get_all_data, the cloud_status schedule in api/v1/program.py, or the WebUI's homepage polling (webui/src/pages/index/bangumi.vue) and re-download refresh (webui/src/components/ab-bangumi-torrents.vue).
---

# Homepage card status (TLA+)

The card's `X/Y` exists so the owner sees at a glance, the moment the page opens, that PikPak lost or failed an episode. `GET /bangumi/get/all` counts an episode done from the database alone (`domain/card_completion.py` `done_since`: renamed, or its newest download attempt complete), then lets the last downloader scan take a done episode away (`shows_done`): only when the scan saw its hash broken (`error`, `missing`, `missingFiles`) and the scan started after the database learned it was done. `services/card_status.py` `CloudStatus` owns that scan: one at a time, a failed or cancelled scan keeps the snapshot, and a scan replaces only what it read: a hash it left out keeps what an earlier scan saw, with that scan's time (`domain/card_completion.py` `after_scan`). This model checks one episode through every order of re-download, completion, cloud break, disabling and enabling its card, scans and restart. The rules in plain words, the snapshot's life and the deliberate behavior changes are in `docs/agents/card-status.md`.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `RedownloadShowsAtOnce` | From the re-download click until the download completes, the card never counts the episode. | The owner thinks the click did nothing. |
| `NeverUpgrades` | The cloud only takes a done episode away; it never adds one. | PikPak keeps the old task of a re-downloaded hash, and its `completed` outranks the new task: the episode stays counted while it downloads again. |
| `NoStaleTakeaway` | A done episode is hidden only by a break that happened after the database learned it was done. | A scan older than the fix hides a repaired episode for up to one scan interval. |
| `BreakStaysShown` | Once a scan saw the episode broken, it stays hidden while the cloud stays broken: a failed or older scan, or one that left it out, never clears it. | A PikPak error flashes on the card and vanishes, or a card enabled again reads all done until the next scan. |
| `NeverHidden` (witness, expected to fail) | A done episode is always counted. | If it passes, the snapshot can no longer show a PikPak error on the card. |

## Run

```sh
scripts/formal/check.sh card-status
```

About 20 seconds. Exit 0 means every rule ended as each `model/*.expected` says.

| Config | What it changes | Result |
|---|---|---|
| `CardStatus.cfg` | The code | Four rules pass, `NeverHidden` fails as the witness |
| `CloudUpgrades.cfg` | The snapshot may add a done episode (the live rule of the deleted `/bangumi/completion-status`) | `RedownloadShowsAtOnce`, `NeverUpgrades` fail |
| `NoTimeRule.cfg` | `shows_done` ignores the scan's start time | `NoStaleTakeaway` fails |
| `SwallowFailure.cfg` | A failed scan publishes an empty map (the adapters' old `except: return {}`) | `BreakStaysShown` fails |
| `DropUnscanned.cfg` | A finished scan replaces the whole snapshot, also for a hash it did not read (its card disabled, or not done) | `BreakStaysShown` fails: disable a card with a known error, a scan runs, enable it, and it reads all done |
| `ReadFailIsMissing.cfg` | A PikPak folder that cannot be read is taken for missing files (`CloudFs`'s `except: return []` on the scan's path) | `NoStaleTakeaway` fails: a timeout hides an episode whose files are there |
| `TwoRunners.cfg` | Two scans run at once | `BreakStaysShown` fails: the scan that read first can publish last |

## Known findings (current code)

None. The four bug configs record the designs the code must not return to.

## What the model covers

| Model action | Code |
|---|---|
| `Redownload` | `services/bangumi_download.py`: PikPak `_queue_for_inbox` writes `downloaded=False`; qBittorrent `_redownload_locked` writes `renamed_at=None`. PikPak keeps the old task |
| `Complete` | `repositories/ledger.py` `advance_attempt` to `complete` (`finished_at`), or `repositories/torrent.py` `mark_renamed` (`renamed_at`): `done_since` |
| `Break` | PikPak: the task errors or its files are deleted (`pikpak/tasks.py` `normalize_task_state` gives `error` or `missing`) |
| `ScanStart` | `services/card_status.py` `CloudStatus.refresh`: `_scanning` set and `started_at` read before the scan awaits anything. `scoped`: the hash is in `done_hashes` (card enabled, done by the database), read by the job before |
| `ScanRead` | `scheduler/jobs/cloud_status.py` `cloud_status_job`: `get_hash_status_map` of the done hashes. PikPak resolves a completed task's files with `resolve_task_files(..., raise_on_error=True)`: `missing` only when PikPak answered the folder is not there, a read that fails raises (`ScanFail`) |
| `ScanPublish` | `refresh` sets `snapshot` to `after_scan`: a scoped hash becomes what the scan saw, any other keeps its observation and its time (`KeepUnscanned`). With no done hash the job asks nothing and keeps the snapshot |
| `Disable`, `Enable` | `services/bangumi_rules.py` disable keeping files (`deleted=True`) and enable: neither touches the cloud or the database's done |
| `ScanFail` | `refresh`: the scan raised, timed out (`CLOUD_SCAN_TIMEOUT`) or was cancelled; `snapshot` kept |
| `Restart` | process stop: `CLOUD_STATUS` is in memory only |
| `Shown` | `domain/card_completion.py` `shows_done`, summed per card in `services/card_status.py` `list_cards` |
| `SingleFlight` | `refresh` returns False while `_scanning`; the scheduler also runs one `cloud_status` at a time |

Sync commit: `b8f62de3` (2026-12-10).

## Does my change touch this?

```sh
git diff --stat 37f0d066 -- \
  backend/src/module/domain/card_completion.py backend/src/module/services/card_status.py \
  backend/src/module/scheduler/jobs/cloud_status.py backend/src/module/repositories/torrent.py \
  backend/src/module/services/downloader backend/src/module/api/v1/bangumi.py \
  backend/src/module/api/v1/program.py webui/src/pages/index/bangumi.vue \
  webui/src/components/ab-bangumi-torrents.vue webui/src/store/bangumi.ts
```

Search the diff for `card_episodes`, `done_since`, `shows_done`, `CLOUD_BROKEN_STATES`, `CLOUD_STATUS`, `refresh(`, `get_hash_status_map`, `cloud_status` and `HOME_POLL`, and for any `except` that turns a downloader failure into an empty map.

## Keeping the model true

- The snapshot only takes away. Never let a downloader state make an episode done that the database says is not (`CloudUpgrades.cfg`), and never let an in-progress state (`downloading`, `stalledDL`) take one away: PikPak's task list lags the database by 1-2 minutes.
- Compare the scan's `started_at` with `done_since`; do not add a `forget(hash)` to the writers instead (`NoTimeRule.cfg`).
- A downloader that cannot answer raises; never publish `{}` for a failure (`SwallowFailure.cfg`).
- A scan publishes only the hashes it asked for, and every other hash keeps what an earlier scan saw, with that scan's time (`DropUnscanned.cfg`). Never take a state of a hash the scan did not ask for: PikPak answers every task, unresolved.
- A folder read that fails is not a missing file: the status map raises (`ReadFailIsMissing.cfg`). Only `get_hash_status_map` passes `raise_on_error=True`; the other `CloudFs` callers keep reading a failure as empty.
- One scan at a time is enforced by `CloudStatus` itself, not only by the scheduler (`TwoRunners.cfg`).
- A rule that newly fails is a bug until shown otherwise. Never weaken a rule.
- After you confirm the model describes the code at a new commit, write that commit as the sync commit above.

## Not covered

One episode (one hash), at most three clock ticks; `Shown` is the count the card has when enabled (a disabled card shows none). Not modeled: when the ledger tick makes the database's `Complete` (every `rename_time`, and early at +30 s and +120 s after each of the owner's re-downloads is sent: `scheduler/jobs/rename.py` `wake_ledger_soon`; `Complete` may happen at any step), the Torrents window (`services/torrent_status.py`, which reuses `done_since` for `archived`), how the database counts an episode (slots, retired and held releases, a kept file: `tests/test_repositories/test_card_episodes.py` covers them), the scan's timeout length, and the WebUI's 60 s polling. After a restart the snapshot is empty until the first scan finishes (about 15 s on PikPak): the card counts from the database alone until then, so a cloud error shows late but nothing shows done that is not.
