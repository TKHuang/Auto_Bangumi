# Page versions and `stale_view`

Read this before you change a route or service that deletes, re-creates, rebinds, collects or unsubscribes, the version triggers, or the WebUI requests that send `shown`. Paths are under `backend/src/module/`. The `stale-view` skill models it (`NoUnseenCardDeleted`, `OldTabNeverDeletes`; `BeforeVersion.cfg` and `BeforeScope.cfg` keep the old bugs).

A destructive change acts on what the owner's page showed, never on what the server would pick now (`services/shown.py`).

## Versions

- `bangumi`, `rssitem` and `series` carry a `version` that moves with every write of a column that decides what a change does (`DECIDING_COLUMNS` in `domain/models/versioning.py`): a card's feed, series, subgroup, filter, offset, path and enabled state; a feed's URL, enabled, aggregate and parser; a series' Mikan id, title, season, year and folder.
- SQLite triggers `<table>_version_moves` (migration `0018_version_triggers`, also installed by `create_all`) move it for any UPDATE of those columns, ORM or core. A status write of the refresh (`last_status`, counts, `eps_collect`) does not, so a refresh does not make every page stale. A new deciding column needs a new migration that recreates the trigger.
- Ids are never reused (migration `0017_ids_never_reused`), so the same id and version mean the same row in the same state.

## What a request sends

Every GET returns the versions. A destructive request sends them back as `shown` (`Shown(feeds={id: version}, cards={id: version})`):

- `DELETE /bangumi/delete|disable/{id}`: `{"shown": ...}` (disable needs it only with `file=true`).
- `DELETE /bangumi/delete|disable`: `{"bangumi_id": [...], "shown": ...}`.
- `DELETE /rss/delete/{id}` and `POST /rss/delete/many` (`{"rss_ids": [...], "shown": ...}`).
- `/rss/subscribe` and `/rss/subscribe/batch`: the feed's `shown` with `change=recreate`; `{}` for a feed the request creates.
- `/rss/collect`: the candidate's `version`.
- `POST /bangumi/{id}/unsubscribe`: the `shown` of `GET /bangumi/{id}/subscription`.
- `POST /mikan/unsubscribe`: the subgroup's `ab_shown` from the Mikan detail.
- `PATCH /bangumi/update/{id}` that rebinds a card or moves its folder (`rss_id`, `rss_link`, `path_override`): its `version`.

A dialog that lists what a feed change touches reads `GET /rss/targets?rss_id=..&change=delete|recreate` (`{shown, bangumi}`). `delete` names every card the cascade takes (also those matched only by `rss_link`); `recreate` names the cards of the feed.

## What the server does

- In the request's queue turn, before any downloader or Mikan call, `shown_check.require(session, shown, feeds=, cards=)` compares `shown` with what is saved. Any difference, or no `shown` at all (a tab opened before the upgrade), answers 409 `stale_view` ("reload and try again").
- The change then acts only on the cards it checked (`delete_feed_of(..., only=)`, `FeedChoice` members). A card the refresh adds or an edit rebinds while the files go stays.

## WebUI

- `utils/axios.ts` words `stale_view` in one place: a warning toast, then `announceStaleView()` (`utils/stale-view.ts`).
- Every page listening (`onStaleView`: the bangumi list, the RSS list) reads its list again. Dialogs that sent the request close or read again.
