# Search bangumi

A user types a keyword in the top-bar search, picks a provider (`mikan`, `nyaa`, `dmhy`), and gets one result per bangumi and subgroup. Mikan reads `/Home/Search` (first 10 bangumi, `MAX_MIKAN_BANGUMI`), then each bangumi page, and streams hits over SSE as each page parses; each hit carries an `RSS/Bangumi?bangumiId=&subgroupid=` link. nyaa and dmhy search the site's RSS, apply the global filter (an empty rule list keeps every torrent), and emit a site search RSS link. Clicking a result opens `ab-add-rss` straight at the rule and torrent preview step; `Subscribe` there posts `POST /api/v1/rss/subscribe` directly (no `rss/add` and no `Review Bangumi Rules` dialog).

## Sub-features

- `search-providers` lists providers (`GET /api/v1/search/provider`).
- `search-stream` streams results (`GET /api/v1/search/bangumi?site=<provider>&keywords=<words>`, at most 10 words).

## How to get to it (user POV)

- Top bar → magnifier button → type → Enter.

## Driving it with agent-browser

Preconditions:

- Baseline from the README. Search does not call PikPak.

- **Open.** The magnifier is the first unnamed `button [expanded=false]` in `agent-browser snapshot -i` (the second one opens the program menu). With pending reviews, a named pending-review button with `aria-expanded` renders before it; skip it by name. Click its ref, then check `input[placeholder="Type to search"]` exists.
- **Search.** `agent-browser fill 'input[placeholder="Type to search"]' '<keyword>'`, `agent-browser press Enter`, `agent-browser wait 20000`. The provider button shows `mikan`. Results list the title, season, and subgroup; `agent-browser eval "document.querySelectorAll('.search-list > *').length"` counts them (20 for `光之美少女` on 2026-11-14).
- **Proof.** The log shows `GET /api/v1/search/bangumi?site=mikan&keywords=...` 200 and the DEBUG line `https://mikanani.me:443 "GET /Home/Search?searchstr=...` 200. Screenshot the list.
- **Open a result.** The card itself does nothing; its round `+` button (an unnamed `button` per card in `snapshot -i`, CSS `.search-list > :first-child .box`) opens the add-RSS popup on the rule and preview step. It needs about 15 s before `Keep (N)` and `Subscribe` show. Close it with Escape without subscribing.
- **Word limit.** `$S/api.sh "$RUN" GET "/api/v1/search/bangumi?site=mikan&keywords=a+b+c+d+e+f+g+h+i+j+k"` returns 400.

## Gotchas

- Clicking a result opens the add-RSS dialog. Subscribing from there downloads to PikPak; follow `rss-subscribe.md` and keep one episode.
- Press Escape to close the search panel.
- `agent-browser open` of the same URL does not reload the SPA, so an open search panel or popup stays and covers the top bar. Use `agent-browser reload` before the next journey.
