# Series and season

Read this before you change how a series gets its season, the card edit (`services/bangumi_rules.py` `update_rule`), the folder naming rule (`domain/value_objects.py` `gen_root_path`), or code that reads `series.season`. Paths are under `backend/src/module/`.

## What a series is

- A series is one Mikan show page, which is one season or part of one (`第二季` and `第二季 后半部分` are two series). It is internal identity: a card is keyed `(series_id, mikan_subgroup_id)`, an episode slot `(series_id, season, episode_key)`.
- The card (`PATCH /api/v1/bangumi/update/{id}`, the WebUI's Edit Rule popup) is the one place a user edits a show: title, year, season, episode offset (`bangumi.offset`, 0 by default) and filter. No page or route edits a series directly.
- Production has one card per series. `default_filter`, `default_offset` and `cour_part` stay in the table, but nothing sets them.

## Where a new series' season comes from

- A new series takes the explicit season marker of the Mikan show title (`domain/parser/season.py` `season_from_title`: `第二季`, `S2`, `2nd Season`, and `第一季`, `S01` or `1st Season` for 1), else the torrent name's, else 1. `第3部分` and `Part 3` are parts, not seasons. The refresh and the enrichment retry (`services/pipeline/rss_pipeline.py` `_persist_resolved_item`) and the WebUI's analyse (`rss/analyser.py` `official_title_parser`) read it the same way.
- The season the owner types in the add-RSS form wins over both: `torrent_to_data` applies it after the Mikan title. A title the owner types does not: the Mikan title's season still applies, and the torrent name's stays the fallback. Season 0 (`S00`) is an explicit season, never a missing one.
- A known series (found by `mikan_bangumi_id`) keeps its season whatever a feed item says. Its season is set once, when it is created; a later change would point its cards at a new, empty Season folder.
- Not read as a season: `第2期`, `II-`, a bare trailing number, `R`.

## Folder names

- One rule names a show's folder: `gen_root_path(base, title, year)` gives `<base>/<title>` or `<base>/<title> (<year>)`, with full-width replacements for `? * < > | " : / \`. A new series' `root_path` and a rule's save path (`gen_save_path`, `<root>/Season N`) both use it. Every path that creates a series (a single feed, the aggregate refresh, Mikan search) passes the Mikan title unchanged, so one show gets one folder name. Root paths stored before (spaces for those characters, such as `乱马1 2 第三季`) are not rewritten.
- A card without `path_override` saves to `<series.root_path>/Season <series.season>`.

## Changing a show's title, season, year or offset

- qBittorrent: a change of title, season or year moves the files to the new folder (`move_torrent`, then a `path_override` to it). A change of title, season or offset also renames them again; a change of the year alone only moves the folder, since the year is not in a file name.
- File ledger (PikPak): a change of title, season, year or offset of a show with placed files moves them by one RELOCATE op of the series (`services/relocate.py`, `docs/agents/episode-versions.md`) and answers 202 (an edit that does not send both page versions answers 409 `stale_view`): the files move in the background, every file first into the op's `prepared/` under a name of its own, then under its new name to the new Season folder, and the rule, the series and every episode slot's key change only in the turn that commits the op. Until then the card shows the move (`relocating` on `GET /bangumi/get/all`), its title, year, season and offset fields are locked in the WebUI, a second location edit answers 409 `relocating`, and a delete, a disable with files, an unsubscribe that drops the card or its feed with files, a feed delete (files kept or not) or a recreate with its files, a merge or an undo of the card answer 409 `relocating`. New downloads of the show wait in the inbox (the tidy's series gate). A move the ledger cannot make answers 422 and saves nothing: `legacy_unbound` (old videos not confirmed yet: the popup links to the card's episode versions), `unaccounted_downloads` (a batch or a download from before the ledger), `episode_below_one`, `episode_key_collision`, `stray_slots`, `offset_shared` (another card of the show has downloads), `season_folders_disagree` or `season_folder_unknown`; another op holding an episode answers 409 `op_in_flight`. A show with no placed file changes only in the database (200). The offset is never guessed: it changes only when the owner types it.
- A change that would put the card in a Season folder another series saves to (`SeriesRepository.holds_folder`) answers 409 `folder_taken` and saves nothing. Other fields save as usual.
- After the commit the old Season folder goes to PikPak's trash (`clean_old_folders` in the ledger tick) only when a full walk finds no file in it at any depth; one with any file is kept for good (`kept:not_empty`), and a walk that cannot tell waits (`pending:*`). An offset-only edit moves the files inside one folder and cleans nothing.
