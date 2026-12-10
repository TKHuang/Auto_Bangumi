# Series and season

Read this before you change how a series gets its season, the card edit (`services/bangumi_rules.py` `update_rule`), the folder naming rule (`domain/value_objects.py` `gen_root_path`), or code that reads `series.season`. Paths are under `backend/src/module/`.

## What a series is

- A series is one Mikan show page, which is one season or part of one (`第二季` and `第二季 后半部分` are two series). It is internal identity: a card is keyed `(series_id, mikan_subgroup_id)`, an episode slot `(series_id, season, episode_key)`.
- The card (`PATCH /api/v1/bangumi/update/{id}`, the WebUI's Edit Rule popup) is the one place a user edits a show: title, year, season, episode offset (`bangumi.offset`, 0 by default) and filter. No page or route edits a series directly.
- Production has one card per series. `default_filter`, `default_offset` and `cour_part` stay in the table, but nothing sets them.

## Where a new series' season comes from

- A new series takes the explicit season marker of the Mikan show title (`domain/parser/season.py` `season_from_title`: `第二季`, `S2`, `2nd Season`), else the torrent name's, else 1. `第3部分` is a part, not a season. The refresh and the enrichment retry (`services/pipeline/rss_pipeline.py` `_persist_resolved_item`) and the WebUI's analyse (`rss/analyser.py` `official_title_parser`) read it the same way.
- The season the owner types in the add-RSS form wins over both: `torrent_to_data` applies it after the Mikan title.
- A known series (found by `mikan_bangumi_id`) keeps its season whatever a feed item says. Its season is set once, when it is created; a later change would point its cards at a new, empty Season folder.
- Not read as a season: `第2期`, `II-`, a bare trailing number, `R`.

## Folder names

- One rule names a show's folder: `gen_root_path(base, title, year)` gives `<base>/<title>` or `<base>/<title> (<year>)`, with full-width replacements for `? * < > | " : / \`. A new series' `root_path` and a rule's save path (`gen_save_path`, `<root>/Season N`) both use it. Root paths stored before (spaces for those characters, such as `乱马1 2 第三季`) are not rewritten.
- A card without `path_override` saves to `<series.root_path>/Season <series.season>`.

## Changing a show's title, season, year or offset

- qBittorrent: `update_rule` moves the files to the new folder (`move_torrent`, then a `path_override` to it) and renames them again.
- File ledger (PikPak): a change of title, season, year or offset of a show with downloads (`SeriesRepository.holds_files`: an episode slot, a download attempt, or a torrent sent) answers 409 `needs_reseason`, saves nothing and calls no downloader. The ledger has no op yet that moves placed files, so saving would leave the old episodes in the old Season folder, put new ones in a new one and orphan the old slots. Without downloads only the database changes: no `path_override` is written, and the series folder follows a new title or year. Other fields save as usual.
- A ledger op that moves a show's placed files (RESEASON) will replace the 409.
