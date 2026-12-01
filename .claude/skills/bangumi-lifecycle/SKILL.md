---
name: bangumi-lifecycle
description: Model-check (TLA+) the life of a bangumi rule (deleted, active and pending_review flags, merge and undo) against what the WebUI lists and what the refresh downloads. Use before and after changing services/bangumi_rules.py enable/disable/delete, services/bangumi_merge.py merge/undo, repositories/bangumi.py get_listed / get_pending_review / activate_pending, repositories/torrent.py _subscribable, services/pipeline/rss_pipeline.py bangumi creation, or webui/src/store/bangumi.ts.
---

# Bangumi rule lifecycle (TLA+)

A bangumi's state is three flags on its row plus the merge history. No code names the combinations. This model enumerates every combination the code can reach and checks it against two views: what the WebUI shows, and what the refresh downloads.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `EnabledCardDownloads` | A card in the WebUI's enabled list gets new episodes. | The show looks subscribed and silently downloads nothing. |
| `MergedLoserNeverDownloads` | A bangumi merged into another one never downloads on its own. | Episodes download twice into two folders. |
| `NoInvisibleRule` | Every saved rule appears in the bangumi list, the pending-review list, or the merge history. | A rule nobody can see or enable again. |
| `DisabledShowStaysOff` | A show the user disabled or unsubscribed gets no new episodes until the user turns it back on (enable, add it again, delete the rule, undo the merge). | The next refresh rebuilds a disabled Mikan rule as a new enabled one, so the user cannot stop one show of an aggregate feed. |
| `UnsubscribedCardStaysHidden` | A card unsubscribed without keeping it stays out of every list. | A card the user removed comes back. |
| `ResubscribedShowComesBack` | A show the user subscribes again on purpose downloads again. | The tombstone the unsubscribe left blocks the show forever. |
| `OneCardPerShow` | The WebUI lists at most one card per Mikan identity. | Two cards of one show, one of them dead. |

## Run

```sh
scripts/formal/check.sh bangumi-lifecycle
```

Several minutes (TLC runs once per rule and config). Each config has its own `.expected`:

- `BangumiLifecycle.cfg`: 3 rules, each its own show, up to 2 merges.
- `BangumiLifecycleSameShow.cfg`: rules 1 and 2 share one Mikan identity `(series_id, mikan_subgroup_id)`, so the partial UNIQUE index and the tombstones matter.
- `BangumiLifecycleSameShowNoMerge.cfg`: the same without merges.
- The `Before*` configs each switch one fix off and expect the rule it fixed to fail:
  - `BeforeF1` (`RefreshSkipsDisabled = FALSE`): `DisabledShowStaysOff` (disable, then the refresh builds a second rule).
  - `BeforeBury` (`UnsubscribeBuries = FALSE`): `DisabledShowStaysOff` (the deleted row is built again from MyBangumi).
  - `BeforeRevive` (`SubscribeRevives = FALSE`): `ResubscribedShowComesBack`.
  - `BeforeUndoGuard` (`UndoRefusesTakenShow = FALSE`): `OneCardPerShow` (an undo restores a disabled loser beside the show's new card).
  - `BeforeKeepStops` (`UnsubscribeKeepDisables = FALSE`): `DisabledShowStaysOff` (a kept card only lost its feed).
  - `BeforeReviveShownFirst` (`ReviveShownFirst = FALSE`): `OneCardPerShow` (a show with a disabled card and a hidden tombstone revives the hidden one).
  - `BeforeEnableGuard` (`EnableRefusesTakenShow = FALSE`): `OneCardPerShow` (a stale page enables a buried card beside the disabled card a merge undo brought back).
  - `BeforeRecheck` (`EnableRechecksAfterWrite = FALSE`): `OneCardPerShow` (an enable checks the show, another session's undo restores the loser or a subscribe brings a card back, the enable writes), `MergedLoserNeverDownloads` and `NoInvisibleRule` (another session merges the card away between the enable's check and its write).

Exit 0 means every rule ended as its `.expected` says. Read every result with the `/statechart` skill: give it `model/BangumiLifecycle.tla`, `model/chart/BangumiLifecycle.cfg` (2 rules, 1 merge, small enough to draw) and `model/view.mjs`. It shows the life of rule 1 in the WebUI's words.

## Known findings (current code)

None. The earlier findings were fixed and their rules now pass:

- `DisabledShowStaysOff` (F1): `finalize_resolved_item` skips an item when `BangumiRepository.has_disabled_for_series_and_subgroup` finds a disabled rule of its identity, so a disabled rule is a tombstone for the refresh. A hard-deleted rule leaves no row, so the refresh may build it again.

- `EnabledCardDownloads`: `BangumiMergeService.undo` restores the loser's `deleted` and `active` from `loser_snapshot`, so no undo leaves a card that looks enabled but never downloads. The unused `deactivate_siblings_in_series`, the only other writer of that state, was deleted.
- `NoInvisibleRule`: `_disable_rule` answers 409 for a pending-review rule, and `_disable_rules` skips it.

## What the model covers

| Model action | Code |
|---|---|
| `RefreshCreates` | `services/pipeline/rss_pipeline.py` `finalize_resolved_item` (scheduled refresh and `enrichment_retry`; `active=True`, `pending_review=item.globally_filtered`; attaches to `get_by_series_and_subgroup`, skips on `has_disabled_for_series_and_subgroup`) |
| `UserSubscribes` (`SubscribeRevives`, `ReviveShownFirst`) | `subscription.mikan_subscribe`, `rss_feeds.add_feed`, `collector._insert_bangumi`, `pending_enrichment.resolve_with_mikan_url`: `bangumi_rules.revive_for_subscribe` turns a tombstone back on (a shown disabled card before a hidden one) instead of a rule beside it |
| `Unsubscribe` (`UnsubscribeBuries`) | `subscription.unsubscribe_card` / `mikan_unsubscribe` with `keep_bangumi=False` -> `bangumi_rules.bury_rule` (`deleted=True, active=False`) |
| `UnsubscribeKeep` (`UnsubscribeKeepDisables`) | the same with `keep_bangumi=True`, and a feed removed keeping its cards -> `repositories/bangumi.py` `stop_kept` / `stop_kept_many` (`deleted=True`, no feed) |
| `Taken` (guards on create, `Enable`, `Undo`) | partial UNIQUE index `(series_id, mikan_subgroup_id) WHERE deleted=0` in `domain/models/bangumi.py` |
| `ActivatePending` | `services/bangumi_download.py` `activate_pending` -> `repositories/bangumi.py` `activate_pending` |
| `Disable` | `services/bangumi_rules.py` `_disable_rule` / `_disable_rules` (`deleted=True`; refuses or skips a pending-review rule) |
| `Enable` (`EnableRefusesMergedLoser`, `EnableRefusesTakenShow`, `EnableRechecksAfterWrite`); `EnableCheck`, `EnableWrite` when the recheck is off | `bangumi_rules.py` `enable_rule` / `_enable_locked` / `_enable_refused` (refuses a merged loser and a show another shown card holds: `cards_of_identity`; writes; checks again after the write and rolls back). SQLite lets no other connection commit between a transaction's first write and its commit, so the recheck makes check and write one step |
| `Merge` | `services/bangumi_merge.py` `BangumiMergeService.merge`; `merge_history.is_pair_blacklisted` |
| `Undo` (`UndoRefusesTakenShow`) | `undo_and_commit` -> `BangumiMergeService.undo` (restores `deleted` and `active` from `loser_snapshot`; the merge record's `sd`/`sa`); `merge_history.find_cascade_blockers`; refuses while another shown card holds the loser's identity (`_refuse_taken_show`: `cards_of_identity`, before and again after its flush, so one step like `Enable`) |
| `HardDelete` | `bangumi_rules.py` `_delete_rule` -> `delete_one`; merge-history FKs set NULL (migration 0010) |
| `Listed`, `InPendingList` | `repositories/bangumi.py` `get_listed`, `get_pending_review`; `webui/src/store/bangumi.ts` |
| `Downloads` | `repositories/torrent.py` `_subscribable` |

`enabling` holds the enables that passed their checks and have not written yet. `off`, `on` and `unsub` are history variables (the identities whose latest user action was Disable/Unsubscribe or a subscribe, and the cards unsubscribed without keeping), not columns.

Sync commit: `51503c70719256dc3625bb997609326f8b3ca03c` (2026-11-27); F1 tombstone added on the Mikan wave 1 branch (2026-12-01); bury, revive, the undo guard, keep-disables, revive-shown-first and the enable guard on the Mikan wave 3 branch (2026-12-01); the enable and undo recheck after their write (and `EnableCheck`/`EnableWrite` for the config without it) in wave 3 round 2 (2026-12-01).

## Does my change touch this?

```sh
git diff --stat 51503c70719256dc3625bb997609326f8b3ca03c -- \
  backend/src/module/services/bangumi_rules.py backend/src/module/services/bangumi_merge.py \
  backend/src/module/repositories/bangumi.py backend/src/module/repositories/merge_history.py \
  backend/src/module/repositories/torrent.py backend/src/module/services/bangumi_download.py \
  backend/src/module/services/pipeline/rss_pipeline.py backend/src/module/services/subscription.py \
  backend/src/module/services/pending_enrichment.py webui/src/store/bangumi.ts
```

Look for any write of `deleted`, `active` or `pending_review`, and any query that lists or downloads by them.

## Keeping the model true

- A flag write is one step in the model because each request commits once. A request that checks and then writes is one step only when it checks again after its write (`enable_rule`, `undo`); a check before the write alone lets other sessions commit in between (`EnableRechecksAfterWrite = FALSE` shows what that breaks). A new flag, a new writer of a flag, or a new list query needs a new action or operator, with a comment pointing at the code.
- The constants mirror code choices. `Undo` restores the flags the merge recorded; if `undo` ever writes fixed values again, model them and expect `EnabledCardDownloads` to break.
- `MaxMerges = 2` keeps each run near 10 seconds; two merges are enough for the cascade guard.
- A rule that newly fails is a bug until shown otherwise: read the path with `/statechart`, then replay it with the real services on a test database. If the replay does not fail, fix the model, not the rule. Never weaken a rule.
- After you confirm the model describes the code at a new commit, write that commit as the sync commit above.

## Not covered

Which write wins an identity race (the model only refuses the write the partial UNIQUE index would reject), series edits, torrent rows (see `torrent-download-locks`), and concurrency: every action is one commit, applied one at a time.
