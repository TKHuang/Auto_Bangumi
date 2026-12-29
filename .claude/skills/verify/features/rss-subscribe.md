# Add RSS and subscribe

A user pastes a Mikan RSS link, sees its torrents split into Keep and Exclude, and subscribes. Excluded torrents become sentinel rows, so no refresh downloads them. With PikPak, `Subscribe` sends nothing by itself: the next refresh sends the kept torrents to the inbox `Bangumi-dev-inbox`.

Entry points: top bar → Add RSS icon → `Next` → `Review Bangumi Rules` → `Subscribe`; RSS Manager → row menu → `Recreate`.

## Driving it with agent-browser

Feed: a single-subgroup Mikan feed, `https://mikanani.me/RSS/Bangumi?bangumiId=<id>&subgroupid=<sid>` (ids on `https://mikanani.me/Home/Bangumi/<id>`). Choose a subgroup whose titles do not match dev's global filter (`720`, `\d+-\d`, `GB`, `合集`, `简`), such as `bangumiId=3883&subgroupid=370`.

- **Add and analyse.** `agent-browser click '.i-icon-add-one'`, fill `input[placeholder="Please enter the RSS link"]`, click `Next`, `agent-browser wait 15000`. `Subscribe` spins until every preview has loaded. PikPak is not called yet.
- **Cancel once.** Close the dialog (or Escape) before subscribing: `$S/db.sh "select count(*) from rssitem"` is back to the earlier count, and `/#/rss` does not list it. Then add the feed again.
- **Keep one episode.** For each episode except the newest: `agent-browser find text "<show> - 01 [" click` (loop the number). Check `agent-browser snapshot | grep -E "Keep|Exclude"` shows `Keep (1)` and `Exclude (N-1)`. Screenshot.
- **Subscribe.** Click `Subscribe`; the dialog closes. The log shows `[Collector] Inserted N-1 excluded torrents` and `torrents wait for the next refresh to go to the inbox`.
- **Send.** `/#/rss` → row menu → `Refresh`. The log shows `[inbox] attempt <n> of torrent <id>: submitting`, then `[inbox] attempt <n>: task <task id> in folder <folder id>`. Note the attempt for the delete check.
- **Proof.** `$S/db.sh "select state, count(*), min(pikpak_cloud_path) from torrent group by state"` shows N-1 `excluded` with no path and 1 `pending` whose path (its Season folder) starts with `Bangumi-dev/`.
- **Cleanup.** Follow `bangumi-delete.md`, then delete the RSS.

## Gotchas

- Do not count items in a Mikan feed with `grep -c '<item>'`: the XML is one line, so it always prints 1.
- `POST /api/v1/rss/add` without `skip_bangumi=true` (direct API use) creates the bangumi and its downloads at once, with no Keep/Exclude choice.
- `rss_refresh` also runs once at startup and, with dev's `eps_complete_from_source` on, fills episodes from the bangumi's own feed. Only the excluded sentinels keep it from taking the others.
- `Found N hash-status entries in PikPak` is the whole account, production included. It is a read. Do not act on those tasks.
- A popup left over from an earlier journey can keep a stale `Subscribe loading` button in the snapshot. `agent-browser reload` before `.i-icon-add-one`, and click `Subscribe` by name once it no longer reads `loading`.
