---
name: version-swap
description: Model-check (TLA+) one version swap of an episode slot (requested, fetching, staged, old_retired, placed, done / failed / cancelled) with a crash between any cloud change and the write that records it, a dead or slow download, a refused removal, a pinned slot, another file taking the official name, the verified new file vanishing and the owner putting a file of their own under the name. Use before and after changing services/version_swap.py, the retire_file / stage_torrent / inspect_staged / place_file / cleanup_staging downloader methods, repositories/episode_version.py advance_swap / create_swap / set_active, or how the renamer and the API start swaps.
---

# Version swap (TLA+)

A swap removes the file in use only after the release it switches to is a verified file (Download-Before-Delete). Every step reads the cloud again, so a step killed after its cloud change and before its database write is simply run again. This model checks that through every order of steps, crashes, downloads, cancels and a pin.

## Rules

| Rule | Design | Plain sentence | Harm when broken |
|---|---|---|---|
| `OneActiveNamed` | I1 | With no swap in flight, the active member's file holds the official name (`name_taken` aside). | The library shows one release while the slot says another, or nothing. |
| `DownloadBeforeDelete` | I3 | The file in use is retired only while the new release is a verified file, whole on disk (not one a qBittorrent recheck is downloading again). | An episode disappears because its replacement never downloaded. |
| `PinnedNeverAuto` | I6 | An automatic swap never runs on a pinned slot. | The release you chose is replaced behind your back. |
| `RerunAddsNothing` | I8 | A rerun never stages the release twice or retires a second file. | Duplicate downloads, or a second file in the recycle bin. |
| `FailedKeepsTheOld` | I9 | A failed swap leaves the old release active and its file where it was, except the two failures after the retire (`name_taken`, and `source_dead` when the new file vanished after it), which keep the retired file's id. | A failure leaves the episode missing with no way back. |
| `RetiresOnlyTheOld` | | Only the old release's own file is retired (by the id recorded when it was placed, or as its download), never a file the owner put under the name. | Someone else's file ends up in the recycle bin. |
| `NameTakenOnlyWhenTaken` | | `name_taken` means a file holds the name: never the retired file PikPak still lists for a moment after the retire, unless it is still listed past the settle time. | A swap fails with the old file already in the recycle bin and the new one never placed, though nothing took the name. |
| `NeverDone`, `NeverNameTaken`, `NeverLostAfterRetire` | | Witnesses, expected to fail: `done`, `name_taken` and `source_dead` after the retire are reachable. | |

## Run

```sh
scripts/formal/check.sh version-swap
```

About 15 seconds (TLC needs a local socket; outside a sandbox it just runs). Exit 0 means every rule ended as the `.expected` files say. Read a result with `/statechart`: `model/VersionSwap.tla` and `model/chart/VersionSwap.cfg`.

| Config | What it checks |
|---|---|
| `VersionSwap.cfg` | The release is downloaded again into `.ab-staging/<slot>` (manual switch, follow latest). |
| `VersionSwap_inseason.cfg` | The release is already in the Season folder (automatic upgrade). |
| `VersionSwap_noadopt.cfg` | `RerunAddsNothing` fails when `requested` stages without `inspect_staged` first. |
| `VersionSwap_rerunbug.cfg` | `FailedKeepsTheOld` fails with the `_staged` rerun before its fix (a new holder of the name made it `retire_refused` after the old file was retired). |
| `VersionSwap_nocheck.cfg` | `DownloadBeforeDelete` and `RetiresOnlyTheOld` fail with `_staged` before its fix: it neither checked that the new file was still there nor that the file under the name was the old release's download. |
| `VersionSwap_incomplete.cfg` | `DownloadBeforeDelete` fails with `_staged` before its Phase 4E fix: a release in the Season folder that qBittorrent rechecked and downloads again (`FileIdentity.complete` False) counted as there. |
| `VersionSwap_ghost.cfg` | `NameTakenOnlyWhenTaken` fails with `_old_retired` before its fix: the file the retire had just moved to the recycle bin, still in PikPak's listing, failed the swap as `name_taken` (production, 2026-12-01). |
| `VersionSwap_lostghost.cfg` | `FailedKeepsTheOld` fails with `_staged` before its fix: killed after the retire, a rerun that found the new file gone and the retired file still listed failed `source_dead` and cleared `retired_file_id`, with the old file in the recycle bin (Thermo review). |

## Known findings (current code)

None. `VersionSwap_rerunbug.cfg` pins the bug fixed in `_staged`: a rerun with `retired_file_id` recorded now goes on to `old_retired` whoever holds the name, and placing reports `name_taken`. `VersionSwap_nocheck.cfg` pins the two found by the Phase 4B review: `_staged` now fails `source_dead` when the verified file is gone and `retire_refused` when the file under the name is not the old release's file (`SlotMember.cloud_file_id` or `FileIdentity.owner_hash`). `VersionSwap_incomplete.cfg` pins the one found by the Phase 4C recheck: `requested` and `staged` now wait while the new file is not `complete`. `VersionSwap_ghost.cfg` pins the bug fixed in `_old_retired`: it now waits while only the retired file's id lists under the name (`RETIRED_SETTLE_DELAYS`, then the next run) and fails `name_taken` for it only past `RETIRED_SETTLE_TIMEOUT` after the retire; any other file under the name, or a `place_file` CONFLICT the listing right after it does not explain with the retired file alone (a same-named folder, an entry with no id), still fails at once. `VersionSwap_lostghost.cfg` pins the bug fixed in `_staged`: `source_dead` now keeps any id it recorded, since a listing cannot tell the old file still in place from the retired one still listed.

## What the model covers

| Model action | Code (`services/version_swap.py`) |
|---|---|
| `AutoStart` | `RenamerService` on `Replace` (it only records the swap; `rename_job` runs it after the renamer), `reconcile_slots` (`desired_member`: the pinned member first) |
| `Pin` | `POST /bangumi/episodes/{slot}/switch` (409 while a swap is in flight, `uq_swap_inflight`) |
| `ReqInSeason` | `_requested` -> `_source_in_season` -> `_verify` -> `_stage_done` |
| `ReqStage`, `ReqRecord` | `_requested`: `inspect_staged` (adopt) else `stage_torrent`, then `advance_swap(requested, fetching)` |
| `FetchReady`, `FetchFail` | `_fetching`: `inspect_staged`, `_verify`, `_expired`, `_fail` (cleans with `cleanup_staging`) |
| `StLost`, `StTimeout`, `StNotOwner` | `_staged`: `_staged_file` None -> `source_dead` (a recorded `retired_file_id` is always kept); not `complete` -> waits, past the time limit with nothing recorded -> `timeout`; the holder is not the old release's file (`member_media`: its `cloud_file_id` or its hash as `owner_hash`) -> `retire_refused` |
| `StRecord`, `StRetire`, `StRefused`, `StDone` | `_staged`: write `retired_file_id` and `retired_action`, `retire_file` with the recorded action, REFUSED -> `retire_refused`, RETIRED / ALREADY_GONE -> `old_retired` |
| `OrPlace`, `OrRecord`, `OrTaken` | `_old_retired`: `place_file` once the listing shows no holder (a holder whose id is `retired_file_id` is waited out, `_is_retired`); OK -> `placed` + `set_active`; another holder, or a CONFLICT the listing right after it does not show as the retired file alone -> `name_taken`; the retired file still listed past the deadline `_staged` set -> `name_taken` |
| `Finish` | `_placed`: old subtitles retired, staging cleaned, `done` |
| `Cancel` | `POST /bangumi/version-swaps/{id}/cancel` (only requested / fetching) |
| `Vanish`, `Recheck`, `Usurp`, `GhostFades`, `SettlePasses` | Environment: the verified file disappears in `staged`, before or after the old one is retired; qBittorrent rechecks the new file in the Season folder and downloads it again; the owner moves the old file aside and saves their own under the name; PikPak's listing stops showing the retired file; `RETIRED_SETTLE_TIMEOUT` passes |

Sync commit: the U6 commit on `TKHuang/feat-episode-version-p2` (see `git log -- .claude/skills/version-swap`).

## Keeping the model true

- A new step, or a new cloud call inside a step, needs its own action: one action per cloud change, one per database write, so a crash can fall between them.
- A rule that newly fails is a bug until shown otherwise: replay the trace with `tests/fake_cloud.py` and `crash_on(n)` in `tests/test_services/test_version_swap.py`. Never weaken a rule.

## Not covered

Several slots or swaps at once (`uq_swap_inflight` keeps one per slot), subtitles (`placed` retires the old ones, commits `old_subtitles_retired`, then names the new ones; `test_version_swap.py`), the delete-for-good branch of `retire_file` (a second call on the same id, covered by `test_pikpak_single_files.py`), a staged task created after a cancel landed (`_requested` cleans it when its record finds the swap cancelled; `test_version_swap.py`), the retry of a failed swap (a new swap, which `StNotOwner` covers), a disabled rule of either release (`rule_disabled` before anything is retired; `test_version_swap.py`), a file of another extension under the official name (`name_taken`; `test_version_swap.py`). A card edit of the title, season, year or offset with the file ledger, which moves the show's files by one RELOCATE op (`file-ledger` `model-relocate/`).
