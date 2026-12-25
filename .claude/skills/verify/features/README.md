# AutoBangumi verification map

This directory is the maintained source for verifying user-facing behavior of AutoBangumi. Read this index, then use the matching feature file as the recipe. Launch, doctor, evidence, and cleanup rules are in [`../SKILL.md`](../SKILL.md).

| Feature | File | Last proved |
|---|---|---|
| Add RSS and subscribe (download to PikPak) | [rss-subscribe.md](rss-subscribe.md) | 2026-11-26, WebUI: cancel deletes the RSS, keep one, subscribe |
| Delete or disable a bangumi, delete an RSS | [bangumi-delete.md](bangumi-delete.md) | 2026-11-26 (run `20261126-231429-empty-folder-cleanup`): WebUI delete with files leaves no empty Season or series folder, rule move trashes the emptied old folders; (run `20261126-170935-greycard-rename`): disabled card stays grey, `Enable Rule` from the card, enable 409 after a re-subscribe, batch disable `file=true` keeps a grey card's files; delete `file=true` keeps a same-hash task in another folder (run `20261126-175558-scoped-delete`); earlier: WebUI delete `file=true`, RSS page single delete |
| Rename downloaded episodes | [rename.md](rename.md) | 2026-11-26, job tick, WebUI Re-rename, Torrents list |
| Edit a bangumi rule (the card) | [rule-edit.md](rule-edit.md) | 2026-12-10 (Wave 1, offline FakeDrive, desktop and mobile): offset field, `needs_reseason` 409 toast for a ledger show with downloads, no Series page; 2026-11-26 (run `20261126-220203-title-space-rename`): rule title with a leading space moves once into a folder without it and renames; blank title 422; no-op save; rule 422/409 |
| Search bangumi (Mikan, nyaa, dmhy) | [search.md](search.md) | 2026-11-26, WebUI Mikan search, open a result, 10-word limit |
| Manage RSS feeds | [rss-manage.md](rss-manage.md) | 2026-11-26, WebUI refresh, disable/enable, edit name |
| Pending review, activate, backfill, re-download | [pending-review.md](pending-review.md) | 2026-12-05 (item 22, FakeDrive fixture, not the dev stack): Torrents list `Download` and `Batch Download` with PikPak send at once, `queued` and `refused` rows, accepted and failed counts, a filtered row refused, a change before the send withdraws it; 2026-11-27 (run `20261127-100030-pending-remove`): WebUI remove a pending bangumi; 2026-11-26, WebUI activate (aggregate feed, keep one); backfill (nothing new); re-download of a disabled bangumi (API, 400) |
| Merge history and undo | [merge-history.md](merge-history.md) | not yet driven |
| Homepage card `X/Y`: counts with the list, PikPak errors, re-download at once, polling (offline, FakeDrive) | [home-card-status.md](home-card-status.md) | 2026-12-10, offline API and WebUI desktop and mobile, English and Chinese: no spinner on entry, a hung or failed scan, Download counts out at once, background completion within a poll |
| Collections (packs): incomplete, complete, gap, two packs, and an old video not found; drop, replace picked episodes, download again (offline, FakeDrive) | [collections.md](collections.md) | 2026-12-25, offline FakeDrive, WebUI desktop and mobile (Chinese; one English phone check): a three-episode replace whose E07 record the database dropped (new video, old video, only the end, a rollback) stops only E07, the collection stays undone, and Retry finishes it; drop with trash, partial re-download, three-episode replace with binding, two packs in one bar; one-episode replace after a kept first download (11 files counted, sent and trashed, 12 left), two packs with the trash unticked on one; a gap pack downloaded again from the Torrents list, one-episode replace (11 files counted, sent and trashed, E03 and E08 still playing); two compact cards told apart by their torrent; old E02 not found: keep mine, replace one, replace all, two packs, each keeping its file, then filled from the Shelf |
| Version center answers: fill an empty official place, place an orphaned episode, keep the existing file of a `name_taken` stop, all in one batch (offline, FakeDrive) | [legacy-fill.md](legacy-fill.md) | 2026-12-06 (Item 27), offline API and WebUI desktop and mobile, English and Chinese: discard three `name_taken` stops in one send with the existing files untouched, Place this on prod slot 923's orphan, Fill all; 2026-12-05, offline API (E01–E09, qBittorrent) and WebUI: retry after a renamed Season folder pauses, same-season retry completes, an old subtitle blocks |

Not mapped (unchanged since 2026-11-14, no user-visible churn): Pending Resolution, Config, Log, Auth, program control, health checks, player/downloader/calendar pages.

## Baseline preconditions

- The stack was launched by this run through `make dev`, with `guard.sh` started first. Do not drive an instance you did not start.
- `doctor.sh` prints `DOCTOR OK`. `downloader.path` is `Bangumi-dev`.
- The dev DB has no bangumi, torrent, or rssitem rows (check with `db.sh`). Clean up left-over rows from an earlier run through the API before you start.
- Logged in to the WebUI as `admin` in the `ab-verify` agent-browser session.

## Driving conventions

- Use accessible names (`find role button --name`, `find text`) before CSS. The CSS handles listed in feature files are the ones that have no name.
- Every subscribe downloads real files into the user's paid PikPak storage. Keep one episode.
- Delete what you created, with `file=true`, before `cleanup.sh`.

## Proof and skip reporting

- Proof = screenshot before and after the action + the API response or DB row + the backend log line that shows the PikPak side effect.
- Record the feature file and the entry point used.
- If a precondition is missing (for example, no finished download for rename), report the journey as not verified and say why. Do not report another path as verified for it.
