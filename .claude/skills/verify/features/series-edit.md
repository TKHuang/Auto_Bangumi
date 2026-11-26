# Edit a series or a bangumi rule

A user edits settings in two places. Series (`/#/series`): canonical title, default filter, default offset; a title change moves the series root path, so the UI asks first. Edit Rule (bangumi card on `/#/bangumi`): title, year, season and exclude filter of one bangumi; only a changed title, season or year value moves files.

## Sub-features

- `series-list` lists series (`GET /api/v1/series/?limit=100&offset=0`).
- `series-detail` opens one (`/#/series?id=<id>`, `GET /api/v1/series/{id}`).
- `series-save` saves only changed fields (`PATCH /api/v1/series/{id}`).
- `series-root-confirm` asks before a title change (`Confirm title change`). On `Confirm` the files of every bangumi in the series without `path_override` are moved and renamed at once (`api/v1/series.py`, `renamer.rename_bangumi(..., retrigger=True)`).
- `rule-save` saves one bangumi (`PATCH /api/v1/bangumi/update/{id}`). A save that changes nothing returns 200 with `data` and never calls the downloader. `year` outside 1–9999 or non-numeric returns 422 before any move.
- `rule-version-conflict` the WebUI sends back `version` and `series_version`; a save from a stale page returns 409 `version_conflict`, the dialog stays open and shows the server message.
- `rule-move` a changed title, season or year moves the PikPak files and re-renames them.

## How to get to it (user POV)

- Sidebar `Series` → click a row → edit fields → Save.
- `/#/bangumi` → bangumi card → `Edit Rule` popup → edit → `Apply`.

## Driving it with agent-browser

Preconditions:

- At least one series. Subscribing (from `rss-subscribe.md`) creates one. With no series the page shows `No series yet.` Note its id: `$S/db.sh "select s.id from series s join bangumi b on b.series_id=s.id"`.

- **Open.** `agent-browser find role link click --name Series`, then `agent-browser find text "<title>" click` (rows are `row` elements named after their cells). The URL becomes `/#/series?id=<id>` and the heading `Series Detail` shows.
- **Fields.** The inputs have no accessible names. In `agent-browser snapshot -i` they appear in this order: textbox (canonical title), disabled textbox (root path), textbox (default filter), spinbutton (default offset). `Save` and `Cancel` stay disabled until a field changes.
- **Edit and save.** `agent-browser fill @<filter ref> 'verifytest'`, then `agent-browser find role button click --name Save`. The log shows `PATCH /api/v1/series/<id>` 200. Reopen `/#/series?id=<id>`; the field shows the new value.
- **Title confirm.** Change the title textbox and press `Save`. The dialog `Confirm title change` opens with `Cancel` and `Confirm`. Press its `Cancel`, then the panel's `Cancel`; the title reverts.
- **Proof.** `$S/db.sh "select id, canonical_title, root_path, default_filter, default_offset from series where id=<id>"` before and after. The endpoint logs nothing besides the access line, so the DB row and the PATCH 200 are the proof. One `Save` sends one `PATCH`. Restore the filter afterwards; clearing it stores `NULL`.
- **Rule no-op save.** Open the card, press `Apply` without changes. `PATCH /api/v1/bangumi/update/<id>` 200, no `PikPak move_torrent called` in the log, `bangumi.version` unchanged.
- **Rule 422.** `$S/api.sh "$RUN" PATCH /api/v1/bangumi/update/<id> '{"year":"0"}'` returns 422; `torrent.pikpak_cloud_path` unchanged.
- **Rule 409.** `agent-browser tab new "http://localhost:5173/#/bangumi"` gives tab B; both tabs load the list before A saves. Tab A (`agent-browser tab t1`): open the card, the unnamed `+` button after the exclude tags, `agent-browser keyboard type staleA`, Enter, `Apply` → 200, `bangumi.version` +1. Switching tabs closes B's popup; open the card again in B (its list is still the old one), add `staleB`, `Apply` → `PATCH ... 409`, toast `This bangumi was changed elsewhere. Reload the page and edit again.`, the popup stays open, the DB filter still has `staleA`.
- **Rule move.** Reload, open the card, `snapshot -i` (refs exist only after a snapshot), `agent-browser fill @<title ref> '<new title>'`, `Apply`. The log shows one `PikPak move_torrent called: ... new_location=Bangumi-dev/<new>/Season 1`, `Successfully moved files to: Bangumi-dev/<new>/Season 1`, the rename inside the new folder and `[API] Re-renamed <N> files for bangumi <id>`. `path_override` and `torrent.pikpak_cloud_path` both point at the new folder. A second `move_torrent` back to the old folder is the bug fixed in `7b464d4f` (the re-rename read the bangumi the session held before the save). A failed move leaves both on the old folder, so the same save again retries it.

## Gotchas

- `default_filter` and `default_offset` are copied into a bangumi when it is created in that series (`_inherit_series_defaults`); existing bangumi keep theirs.
- Confirming a series title change moves real PikPak files right away. Do it only on the series this run created.
- A rule title change sets `path_override`, so a later series title change leaves that bangumi's files where they are (proved 2026-11-26).
- The plain case (subscribe, change nothing, then `Confirm` a new series title) was proved on 2026-11-26: one `move_torrent` from `<old>/Season 1` to `<new>/Season 1`, the file renamed to `<new> S01E42.mkv`, `torrent.pikpak_cloud_path` on the new folder, `path_override` still NULL. A later rule title change then moved it once more and never back. Driving a series move needs a bangumi without `path_override`: confirm the series title before any rule title edit.
- The WebUI always sends title, season and year, so only a changed value counts as a move; a filter-only save keeps a folder picked by hand.
- A title with outer spaces keeps them in the title but not in folder or file names (PikPak rejects names that start with a space with `illegal characters`). Proved 2026-11-26 (run `20261126-220203-title-space-rename`): `agent-browser fill @<title ref> ' 名侦探验证'` (`agent-browser get value` trims, so read `'['||canonical_title||']'` from the DB instead), `Apply` → one `move_torrent` to `Bangumi-dev/名侦探验证/Season 1`, file renamed to `名侦探验证 S01E42.mkv`; a second `Apply` without changes sends no `move_torrent` and keeps `version`. A blank title (`'   '`) returns 422 `title must not be blank` on both `PATCH /api/v1/bangumi/update/<id>` and `PATCH /api/v1/series/<id>`, and changes nothing.
- Right after a move, the rename may log `No file at <new folder>/<old name>` and then `Re-rename via task file_id`; PikPak's listing lags the move, and the file_id fallback renames it.
- A rule move trashes the old Season folder and the series folder it left empty: `[PikPak] Trashed empty folder: /Bangumi-dev/<old>/Season 1`, then `.../<old>` (proved 2026-11-26, run `20261126-231429-empty-folder-cleanup`). A series folder that still holds another season stays.
