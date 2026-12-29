# Pending review, backfill and re-download

The version center's New and Needs you tabs are not this feature: see [legacy-fill.md](legacy-fill.md).

Entry points:

- Top bar → pending-review button (named, only while something is pending) → a bangumi → keep/exclude → `Apply & Activate` or `Remove`.
- `/#/bangumi` → card → `Backfill Source`.
- `/#/bangumi` → card → `Torrents` → a row's `Download`, or tick rows (the header box ticks all) → `Batch Download`. (`ab-rss-torrents.vue` is mounted nowhere.)

With PikPak, activate and backfill send nothing by themselves: the next refresh does. A re-download goes at once.

## Driving it with agent-browser

- **Make one pending.** A bangumi turns pending when a refresh finds a new show whose torrents all match a global rule. Use a Mikan search feed whose titles all contain `简` (in dev's global filter), narrowed to one show so the refresh makes few Mikan calls, e.g. `https://mikanani.me/RSS/Search?searchstr=%E5%83%B5%E5%B0%B8%E6%90%9C%E5%AF%BB%E4%B8%AD+%E7%AE%80%E6%97%A5`. Add it with `$S/api.sh "$RUN" POST /api/v1/rss/add '{"url":"<feed>","name":"verify-pending","aggregate":true,"parser":"mikan"}'`, then `/#/rss` row menu → `Refresh`. Log: `[pipeline] created pending review for globally filtered item`, no `[inbox] attempt`.
- **Activate.** Click the bangumi row. The preview loads the show's whole source feed, so releases the search feed did not list are kept: exclude all but one with `find text "<name>" click`. Tick the bangumi's checkbox (both buttons stay disabled until then), `Apply & Activate`. `pending_review=0`, one kept row, the rest `excluded`.
- **Remove.** Tick the row → `Remove` → `Yes`. The bangumi, its torrents and its orphan series are gone, with no downloader call. The next refresh creates the pending row again while the feed still lists the show (intended).
- **Backfill.** Exclude all but one missing episode first. With every episode downloaded or excluded it adds nothing.
- **Re-download.** With one episode: `[inbox] attempt <n> of torrent <id>: submitting` within seconds of the click and no `[rss_refresh]` run before it. On a disabled card, or a row the card's own filter excludes: 400 and no `[inbox] attempt` line.

Activate, backfill and re-download fetch real files. Keep one episode.
