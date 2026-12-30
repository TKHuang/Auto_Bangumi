# Disabled cards, tombstones and revive

Paths are under `backend/src/module/`. A disabled or buried rule is a tombstone for the scheduled refresh (`BangumiRepository.has_disabled_for_series_and_subgroup`, `bury`, `stop_kept_many`); the `bangumi-lifecycle` skill has the rules.

- Only the scheduled refresh is stopped by a tombstone. Every explicit subscribe (`add_feed`, `collector._insert`, `resolve_with_mikan_url`) calls `bangumi_rules.revive_for_subscribe` before it creates a card, so the show never gets a second one. `mikan_subscribe` waits for Mikan in between: it picks the card (`revivable`), and brings it back (`revive`) in a later turn that picks again.
- `enable_rule` and a merge undo refuse while another listed card holds the show (`BangumiRepository.cards_of_identity`), checked in the same queue turn as the write. The owner deletes or merges that card first.
