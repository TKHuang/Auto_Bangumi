# Undo shows the loser as enabled, but it never downloads

Status: resolved
Blocked by: 01

Rule: `EnabledCardDownloads` (bangumi-lifecycle).

Path (replayed): `undo` writes `deleted=False, active=False`. `get_listed` and `webui/src/store/bangumi.ts` split on `deleted`, so the card is enabled and not grey. `_subscribable`, eps completion and the renamer skip it (`active=False`). The WebUI offers `Enable Rule` only when `deleted`, so no button fixes it. A pending loser that is undone and then activated ends the same way.

Cause: `deleted=False, active=False` is a state no screen can show. The only other writer of it, `BangumiRepository.deactivate_siblings_in_series`, has no caller.

## Decision for the owner

- **A (recommended): undo restores the loser's own flags from `loser_snapshot`** (`deleted`, `active`; `_serialize_bangumi` already saves both). An enabled rule comes back enabled, a disabled one comes back disabled. "Undo" then means "as before the merge".
- B: undo always restores the loser as disabled (`deleted=True, active=False`). Matches today's code comment ("user chooses to re-enable"); the card is grey with `Enable Rule`.

Either way the invalid pair is gone.

## Change (A)

- [x] `BangumiMergeService.undo`: set `loser.deleted` / `loser.active` from the snapshot (fallback for a snapshot without them: `deleted=False, active=True`).
- [x] Update the `undo_merge` docstring ("resurrecting the loser bangumi (inactive)").
- [x] Delete `deactivate_siblings_in_series` (unused; `rg` shows no caller), so nothing else writes the invalid pair.

## Observable result

After undo, the restored card looks like it did before the merge, and an enabled card downloads on the next refresh.

## Verify

- [x] Regression test (fails before): merge an enabled loser, undo, assert the loser is in `get_listed` enabled AND `_subscribable` returns its rows.
- [x] Model: `UndoReactivates = TRUE` (A) or an undo that writes `deleted=TRUE` (B) in both configs; `EnabledCardDownloads` -> `pass`.
- [x] `scripts/formal/check.sh` exit 0; full backend suite green.
- [x] Live (`verify` skill): merge two bangumi in the WebUI, undo from merge history, screenshot the restored card's state. No download needed, so no PikPak login beyond the stack's normal one.

## Answer

Option A. `undo` restores `deleted` and `active` from `loser_snapshot`. A disabled rule is `deleted=True, active=True` (disable writes only `deleted`), so "as before" restores both as saved. `deactivate_siblings_in_series` and its tests were removed. Test `test_undo_restores_the_loser_as_it_was_before_the_merge` (both cases) failed before and passes. Model: the merge record keeps `sd`/`sa`, undo restores them; `EnabledCardDownloads` pass; `MaxMerges` 3 -> 2 keeps the run at ~10 s, and putting the old undo back still fails the rule. Live run `20261127-115935-formal-fixes`: merge 1<-2 via API, Undo in Merge History, loser back to `deleted=0, active=1`, both cards enabled (`07-bangumi-after-undo.png`).
