# Disabled cards, tombstones and revive

Read this before you change how a bangumi rule (a card) is disabled, deleted, enabled, merged or undone, or how a subscribe creates one: `services/bangumi_rules.py` (disable, delete, enable, `bury_rule`, `revive_for_subscribe`), `services/bangumi_merge.py` (merge, undo), `services/pending_enrichment.py` (`resolve_with_mikan_url`), `services/pipeline/rss_pipeline.py` (`finalize_resolved_item`), `repositories/bangumi.py` (`get_listed`, `has_disabled_for_series_and_subgroup`, `cards_of_identity`) and `webui/src/store/bangumi.ts`. Paths are under `backend/src/module/`. The `bangumi-lifecycle` skill models it (`DisabledShowStaysOff`, `UnsubscribedCardStaysHidden`, `ResubscribedShowComesBack`, `OneCardPerShow`).

## Tombstones

- A disabled rule (`deleted=True`) is a tombstone for the refresh. `finalize_resolved_item` skips an item when `BangumiRepository.has_disabled_for_series_and_subgroup` finds a disabled rule of its `(series_id, mikan_subgroup_id)`, instead of building a new enabled rule beside it.
- A hard-deleted rule leaves no row, so the refresh may build it again.
- Unsubscribing a Mikan aggregate card without keeping it (`bury_rule`) deletes its files and torrent rows but keeps the rule as a hidden tombstone (`deleted=True, active=False`, no new column). `get_listed`, the series list and every other list leave it out, and the same check stops the refresh from building it again from items MyBangumi still holds.
- Unsubscribing with `keep_bangumi=True` keeps the card and its files and stops it: the card loses its feed and is disabled (`BangumiRepository.stop_kept` / `stop_kept_many`), a tombstone the refresh respects.

## An explicit subscribe wins

- Only the scheduled refresh is stopped by a tombstone. `mikan_subscribe` (after Mikan accepted it), `add_feed` and `collector._insert_bangumi` call `bangumi_rules.revive_for_subscribe`. It turns the tombstone of the same series back into an enabled rule (same id and settings, its subgroup moved to the one subscribed when that subgroup has no rule) instead of creating a second card.
- It revives a disabled card the WebUI still lists before a hidden one (a merge undo can leave both).
- A tombstone it moves to another subgroup leaves a hidden stop record (`deleted=True, active=False`) for the old subgroup, so that subgroup's items stay off.
- The pending-resolution resolve goes the same way (`pending_enrichment.resolve_with_mikan_url`): it reads the Mikan ids from the URL, then takes the card that already has that URL, an enabled card of the identity, a revived tombstone, and only then creates one. It requires `expect_rss_id` and `expect_first_seen_at` (the queued row the owner looked at; the WebUI sends both, and the route answers 409 "reload" without them) and answers 409 (`PendingChanged`) when another feed queued the same hash meanwhile. A manual retry counts its attempt only on the row it read.

## One card per show

- A merge undo refuses (409, `undo unavailable`) while another shown card, enabled or disabled, holds the loser's identity (`BangumiRepository.cards_of_identity`). The owner deletes or merges that card first.
- `enable_rule` refuses the same way (409 `show_taken`, with the other card's id and a readable message), so a buried card a stale page still offers cannot come back beside the show's card. A second activate of a pending card answers 409 too.
- Both check in the same queue turn as their write (`_enable_refused`, `_refuse_taken_show`), and so does `revive_for_subscribe`, which raises when called outside `mutation()` (`docs/agents/locks.md`). A subscribe, unsubscribe, merge or undo of another request waits until the first one committed, and the first one wins. `tests/test_services/test_wave3_round2.py` to `test_wave3_round5.py` replay every case of the reviews with two sessions and two tasks.
