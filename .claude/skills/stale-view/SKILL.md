---
name: stale-view
description: Model-check (TLA+) a destructive change sent from a page (delete a feed with its cards, re-create a feed's cards, delete or disable cards with files, unsubscribe) against what that page showed, while the refresh adds cards, edits rebind or change them, and other requests delete them; and a tab opened before the upgrade that sends no versions. Use before and after changing services/shown.py (Shown, require, shown_now, feed_targets), the version triggers (domain/models/versioning.py, migration 0018), GET /rss/targets, rss_feeds.delete_feed / delete_feeds (only=), collector FeedChoice / subscribe_season / subscribe_batch / collect_season, bangumi_rules delete/disable with shown, a card edit of title, season, year or offset with the file ledger (update_rule's _is_stale, RelocateService.start, the relocating refusals), or the WebUI requests that send shown.
---

# A change from a stale page (TLA+)

Every request that deletes, re-creates, rebinds or collects sends what the page showed: each feed's and card's `version` (`services/shown.py` `Shown`; the dialog reads it from `GET /rss/targets`, the card list, the subscription answer or the Mikan detail's `ab_shown`). The request's queue turn compares it with what is saved now (`shown_check.require`) and answers 409 `stale_view` on any difference, before any downloader call; a request without it is refused too. The delete then acts only on the cards it checked (`only=`), never on a card the refresh added meanwhile. Versions move with every write of a deciding column (SQLite triggers `<table>_version_moves`, migration 0018) and ids are never reused (migration 0017), so equal versions mean the same card in the same state.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `NoUnseenCardDeleted` | Files and rows go only for a card the owner saw in the dialog, at the version seen. | You confirm deleting a feed with 2 shows; a card rebound to it or added by the refresh after the dialog opened is deleted with its files too (H1, H2). |
| `OldTabNeverDeletes` | A request that sends no versions never deletes anything. | A tab open since before the upgrade deletes whatever the feed id names now (H5). |
| `MoveFromWhatWasSeen` | A card edit of title, season, year or offset moves the files (a RELOCATE op) only from the card state the edit popup showed. | A stale popup moves the show's files to a folder named from a title or season the owner never saw. |
| `OneMoveAtATime` | A card's files move by one op at a time. | A second edit while the first move runs plans from files that are half moved. |
| `NeverMoving` | Witness: a location edit opens a move. | A rule that passes only because nothing happens. |
| `TypeOK` | The state stays well formed. | |

## Run

```sh
scripts/formal/check.sh stale-view
```

About a minute. `StaleView.cfg` is the code now (every rule passes, the witness fails). The `Before*.cfg` configs turn one round-5 fix off and must fail the rule it protects:

| Config | Fix turned off | Fails |
|---|---|---|
| `BeforeVersion.cfg` | `VersionChecked = FALSE`: the server decided the targets from the database when the owner confirmed | `NoUnseenCardDeleted` (H1), `OldTabNeverDeletes` (H5) |
| `BeforeScope.cfg` | `ScopeLocked = FALSE`: the versions matched, but the delete took the feed's cards when it ran | `NoUnseenCardDeleted` (H2) |
| `BeforeLocation.cfg` | `LocationChecked = FALSE`: a location edit opens a move without its version and running-move checks | `MoveFromWhatWasSeen`, `OneMoveAtATime` |
| `BeforeVersionRequired.cfg` | `VersionRequired = FALSE`: a location edit that sends no version has nothing to compare and opens a move (the Wave 2 review's versionless PATCH) | `MoveFromWhatWasSeen` |

Read any result with `/statechart`: `model/StaleView.tla`, `model/chart/StaleView.cfg`, `model/view.mjs`.

## What the model covers

| Model action | Code |
|---|---|
| `Open` | `GET /rss/targets` (`shown_now`, `feed_targets`), the card list, `GET /bangumi/{id}/subscription` `shown`, the Mikan detail's `ab_shown`; `Open(FALSE)` is a tab from before the upgrade |
| `RefreshAdds` | the refresh builds a card on the feed (`rss_pipeline` finalize); a new id (migration 0017) |
| `Edit` | `update_rule` rebind or a deciding column, `merge`, `enable`: the trigger moves the version; it waits while the request holds the card (the downloader lane) |
| `OtherDelete` | another delete, bury or recreate of one card |
| `Check` | the request's queue turn: `shown_check.require(session, shown, feeds=..., cards=...)` |
| `Delete` | `delete_feed_of(..., only=checked.cards)`, `FeedChoice` members, the cards a delete or disable named |
| `OpenEdit` | the card's edit popup (`openEditPopup`), which sends back the `version` and `series_version` it read; `OpenEdit(FALSE)` is a request that sends neither (a tab from before, a script) |
| `EditLocation` | `update_rule` in its queue turn and the downloader lane: with the file ledger a location edit without both versions answers 409 `stale_view` (`VersionRequired`), then `_is_stale` (409 `version_conflict`), then `RelocateService.start` (409 `relocating` while a move of the show runs; 202 with the op) |
| `CommitMove` | the executor's `_commit` → `commit_relocation`: the rule's new columns move its version (the version triggers) |
| `Check` refusing a moving card | `relocating_cards_of` in the request's queue turn: `delete_rule(s)`, `disable_rule(s)` with files, `refuse_relocating` in `delete_feed(s)` and `delete_feed_of`, files kept or not, `_read_old_cards` of a recreate (409 `relocating`) |

## Keeping the model true

- A new route that deletes, re-creates, rebinds, collects or unsubscribes takes `shown` and calls `shown_check.require` in the same queue turn as its write, then acts only on what it checked. Add a test to `backend/src/tests/test_services/test_wave3_round5.py` (`test_every_destructive_change_without_what_the_page_showed_is_refused`).
- A column that decides what a change does goes in `DECIDING_COLUMNS` (`domain/models/versioning.py`) and in a new migration's trigger; a column only the refresh writes (status, counts) stays out, so a refresh does not make every page stale.
- A rule that newly fails is a bug until shown otherwise: read the path with `/statechart` and replay it as a test. Never weaken a rule.

## Not covered

One feed, three card ids, three versions, one request at a time; only card 1 is edited. Not modeled: the Mikan side of an unsubscribe (`mikan-intent`), tombstones and revive (`bangumi-lifecycle`), the downloader's own folder rules (`torrent-download-locks`).
