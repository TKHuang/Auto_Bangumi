# Edit a bangumi rule

`/#/bangumi` → bangumi card → `Edit Rule` popup → edit → `Apply`.

## Driving it with agent-browser

- **Fields.** In `agent-browser snapshot -i` the popup's inputs have no accessible names; they appear in this order: textbox (title), textbox (year), spinbutton (season), spinbutton (offset), then the exclude tags.
- **No-op save.** `Apply` without changes: 200, no downloader call in the log, `bangumi.version` unchanged.
- **Stale page (409).** `agent-browser tab new "http://localhost:5173/#/bangumi"` gives tab B; both tabs load the list before A saves. Tab A (`agent-browser tab t1`): open the card, the unnamed `+` button after the exclude tags, `agent-browser keyboard type staleA`, Enter, `Apply` → 200. Switching tabs closes B's popup; open the card again in B, add `staleB`, `Apply` → 409 and a toast, the popup stays open, the DB filter still has `staleA`. Do it within a minute of loading B: the homepage reads its list again after 60 s, and then B is not stale.
- **Title, season, year or offset of a show with downloads** moves its files in PikPak. Drive it offline: `serve.py --relocate` in [legacy-fill.md](legacy-fill.md).

## Gotchas

- PikPak rejects names that start with a space (`illegal characters`), so a title's outer spaces must never reach a folder or file name.
