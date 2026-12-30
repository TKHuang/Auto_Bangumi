# AutoBangumi verification map

Use the matching feature file as the recipe. Launch, evidence, and cleanup rules are in [`../SKILL.md`](../SKILL.md).

| Feature | File |
|---|---|
| Add RSS and subscribe (download to PikPak) | [rss-subscribe.md](rss-subscribe.md) |
| Delete or disable a bangumi, delete an RSS | [bangumi-delete.md](bangumi-delete.md) |
| Place and name downloaded episodes | [rename.md](rename.md) |
| Edit a bangumi rule (the card) | [rule-edit.md](rule-edit.md) |
| Search bangumi (Mikan, nyaa, dmhy) | [search.md](search.md) |
| Manage RSS feeds | [rss-manage.md](rss-manage.md) |
| Pending review, activate, backfill, re-download | [pending-review.md](pending-review.md) |
| Merge history and undo (never driven live) | [merge-history.md](merge-history.md) |
| Homepage card `X/Y` (offline, FakeDrive) | [home-card-status.md](home-card-status.md) |
| Collections (packs) in the version center (offline, FakeDrive) | [collections.md](collections.md) |
| Version center answers: fill, place, discard, a removal or a reject that stops, a card edit that moves files (offline, FakeDrive) | [legacy-fill.md](legacy-fill.md) |

Not mapped: Pending Resolution, Config, Log, Auth, program control, health checks, player/downloader/calendar pages.

## Baseline preconditions

- This run launched the stack (`DOCTOR OK`). Do not drive an instance you did not start.
- The dev DB has no bangumi, torrent, or rssitem rows (check with `db.sh`). Clean up left-over rows from an earlier run through the API before you start.
- Use accessible names (`find role button --name`, `find text`) before CSS. The CSS handles in the feature files are for elements that have no name.

## Reporting

- Record the feature file and the entry point used.
- If a precondition is missing (for example, no finished download), report the journey as not verified and say why. Do not report another path as verified for it.
