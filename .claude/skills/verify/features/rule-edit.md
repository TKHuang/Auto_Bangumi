# Edit a bangumi rule

The card is the one place a user edits a show: `/#/bangumi` → bangumi card → `Edit Rule` popup → edit → `Apply`. It holds the title, year, season, episode offset (`0` by default) and exclude filter. The `series` table is internal (one Mikan show page, one season); there is no Series page or `/api/v1/series` route.

## Sub-features

- `rule-save` saves one bangumi (`PATCH /api/v1/bangumi/update/{id}`). A save that changes nothing returns 200 with `data` and never calls the downloader. `year` outside 1–9999 or non-numeric returns 422 before any move.
- `rule-version-conflict` the WebUI sends back `version` and `series_version`; a save from a stale page returns 409 `version_conflict`, the dialog stays open and shows the server message.
- `rule-move` (qBittorrent) a changed title, season or year moves the files and re-renames them; a changed offset re-renames them.
- `rule-needs-reseason` (PikPak, the file ledger) a changed title, season, year or offset of a show with downloads returns 409 `needs_reseason`, saves nothing and calls no downloader; the popup stays open and the toast says why. Without downloads only the database changes (no `path_override`). Other fields save as usual.

## Driving it with agent-browser

- **Fields.** In `agent-browser snapshot -i` the popup's inputs have no accessible names; they appear in this order: textbox (title), textbox (year), spinbutton (season), spinbutton (offset), then the exclude tags.
- **Rule no-op save.** Open the card, press `Apply` without changes. `PATCH /api/v1/bangumi/update/<id>` 200, no downloader call in the log, `bangumi.version` unchanged.
- **Rule 422.** `$S/api.sh "$RUN" PATCH /api/v1/bangumi/update/<id> '{"year":"0"}'` returns 422; nothing changes.
- **Rule 409.** `agent-browser tab new "http://localhost:5173/#/bangumi"` gives tab B; both tabs load the list before A saves. Tab A (`agent-browser tab t1`): open the card, the unnamed `+` button after the exclude tags, `agent-browser keyboard type staleA`, Enter, `Apply` → 200, `bangumi.version` +1. Switching tabs closes B's popup; open the card again in B (its list is still the old one), add `staleB`, `Apply` → `PATCH ... 409`, toast `This bangumi was changed elsewhere. Reload the page and edit again.`, the popup stays open, the DB filter still has `staleA`.
- **Needs re-season (offline).** `serve.py PORT --ui <dist>` (`features/legacy-fill.md`, FakeDrive) holds ledger cards with downloads. Open a card, `agent-browser fill @<season ref> 2`, `Apply` → `PATCH ... 409`, toast `... already has downloads. Changing its title, season, year or episode offset would leave them in the old folder ...`, the popup stays open. Proved 2026-12-10 (Wave 1, screenshots in `/tmp/ab_perf/wave1-screenshots/`).

## Gotchas

- The WebUI always sends title, season and year, so only a changed value counts as a move; a filter-only save keeps a folder picked by hand.
- A title with outer spaces keeps them in the title but not in folder or file names (PikPak rejects names that start with a space with `illegal characters`). A blank title (`'   '`) returns 422 `title must not be blank` and changes nothing.
- With qBittorrent a rule title change sets `path_override` to the new folder; with the file ledger nothing writes a derived `path_override`.
