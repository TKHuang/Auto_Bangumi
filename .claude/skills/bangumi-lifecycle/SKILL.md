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

## Run

```sh
scripts/formal/check.sh bangumi-lifecycle
```

About 40 seconds (about 900,000 states: 3 rules, up to 3 merges). Exit 0 means every rule ended as `model/BangumiLifecycle.expected` says. Read every result with the `/statechart` skill: give it `model/BangumiLifecycle.tla`, `model/chart/BangumiLifecycle.cfg` (2 rules, 1 merge, small enough to draw) and `model/view.mjs`. It shows the life of rule 1 in the WebUI's words.

## Known findings (current code)

None. Both earlier findings were fixed and their rules now pass:

- `EnabledCardDownloads`: `BangumiMergeService.undo` restores the loser's `deleted` and `active` from `loser_snapshot`, so no undo leaves a card that looks enabled but never downloads. The unused `deactivate_siblings_in_series`, the only other writer of that state, was deleted.
- `NoInvisibleRule`: `_disable_rule` answers 409 for a pending-review rule, and `_disable_rules` skips it.

## What the model covers

| Model action | Code |
|---|---|
| `RssFeedCreates` | `services/pipeline/rss_pipeline.py` `finalize_resolved_item` (`active=True`, `pending_review=item.globally_filtered`); also `rss_feeds.add_rss`, `collector.subscribe`, `rss/analyser.py` |
| `ActivatePending` | `services/bangumi_download.py` `activate_pending` -> `repositories/bangumi.py` `activate_pending` |
| `Disable` | `services/bangumi_rules.py` `_disable_rule` / `_disable_rules` (`deleted=True`; refuses or skips a pending-review rule) |
| `Enable` (`EnableRefusesMergedLoser`) | `bangumi_rules.py` `enable_rule` |
| `Merge` | `services/bangumi_merge.py` `BangumiMergeService.merge`; `merge_history.is_pair_blacklisted` |
| `Undo` | `BangumiMergeService.undo` (restores `deleted` and `active` from `loser_snapshot`; the merge record's `sd`/`sa`); `merge_history.find_cascade_blockers` |
| `HardDelete` | `bangumi_rules.py` `_delete_rule` -> `delete_one`; merge-history FKs set NULL (migration 0010) |
| `Listed`, `InPendingList` | `repositories/bangumi.py` `get_listed`, `get_pending_review`; `webui/src/store/bangumi.ts` |
| `Downloads` | `repositories/torrent.py` `_subscribable` |

Sync commit: `51503c70719256dc3625bb997609326f8b3ca03c` (2026-11-27).

## Does my change touch this?

```sh
git diff --stat 51503c70719256dc3625bb997609326f8b3ca03c -- \
  backend/src/module/services/bangumi_rules.py backend/src/module/services/bangumi_merge.py \
  backend/src/module/repositories/bangumi.py backend/src/module/repositories/merge_history.py \
  backend/src/module/repositories/torrent.py backend/src/module/services/bangumi_download.py \
  backend/src/module/services/pipeline/rss_pipeline.py webui/src/store/bangumi.ts
```

Look for any write of `deleted`, `active` or `pending_review`, and any query that lists or downloads by them.

## Keeping the model true

- A flag write is one step in the model because each request commits once. A new flag, a new writer of a flag, or a new list query needs a new action or operator, with a comment pointing at the code.
- The constants mirror code choices. `Undo` restores the flags the merge recorded; if `undo` ever writes fixed values again, model them and expect `EnabledCardDownloads` to break.
- `MaxMerges = 2` keeps the run near 10 seconds (3 merges with the snapshot fields take about 4 minutes); two merges are enough for the cascade guard.
- A rule that newly fails is a bug until shown otherwise: read the path with `/statechart`, then replay it with the real services on a test database. If the replay does not fail, fix the model, not the rule. Never weaken a rule.
- After you confirm the model describes the code at a new commit, write that commit as the sync commit above.

## Not covered

Identity conflicts (`IntegrityError` on enable), series edits, torrent rows (see `torrent-download-locks`), and concurrency: every action is one commit, applied one at a time.
