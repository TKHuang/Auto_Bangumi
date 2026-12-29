# Search bangumi

Search does not call PikPak. Opening a result shows the rule and torrent preview; `Subscribe` there subscribes directly, with no `Review Bangumi Rules` dialog.

## Driving it with agent-browser

- **Open.** The magnifier is the first unnamed `button [expanded=false]` in `agent-browser snapshot -i` (the second one opens the program menu). Click its ref, then check `input[placeholder="Type to search"]` exists.
- **Search.** `agent-browser fill 'input[placeholder="Type to search"]' '<keyword>'`, `agent-browser press Enter`, `agent-browser wait 20000`. `agent-browser eval "document.querySelectorAll('.search-list > *').length"` counts the results.
- **Proof.** Screenshot the list; the log shows `GET /api/v1/search/bangumi?site=mikan&keywords=...` 200.
- **Open a result.** The card itself does nothing; click its round, unnamed `+` button (`.search-list > :first-child .box`). `Keep (N)` and `Subscribe` need about 15 s to show. Close it with Escape without subscribing.

## Gotchas

- Subscribing from a result downloads to PikPak; follow `rss-subscribe.md` and keep one episode.
- `agent-browser open` of the same URL does not reload the SPA, so an open search panel or popup stays and covers the top bar. Use `agent-browser reload` before the next journey.
