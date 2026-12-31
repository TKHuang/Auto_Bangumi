# Series and season

Paths are under `backend/src/module/`.

- A series is one Mikan show page, which is one season or part of one: `第二季` and `第二季 后半部分` are two series.
- The card (`PATCH /api/v1/bangumi/update/{id}`, the WebUI's Edit Rule popup) is the one place a user edits a show. No page or route edits a series directly.
- Production has one card per series. Nothing sets `default_filter` or `default_offset`.
- `第2期`, `II-` and `R` in a Mikan title are deliberately not read as a season.
- Every path that creates a series passes the Mikan title (or the one the owner typed) unchanged to `gen_root_path`, so one show gets one folder name.
- Root paths stored before the full-width replacements (spaces instead, such as `乱马1 2 第三季`) are not rewritten.
- The offset is never guessed: it changes only when the owner types it.
- The offset counts the regular episodes of a season: a special, an OVA or an OAD keeps its number. Count with `offset_number` (`domain/episode_naming.py`), as names, episode slots, the edit with either downloader and the tidy do; never add an offset beside it.
- A series without a Mikan id is unique by its identity (normalized title, season, cour). An edit writes the normalized title and cour with the title, and is refused 409 `identity_taken` when another such series has the new identity.
- While a RELOCATE moves a show, it has its old and its new identity. Find a series by identity only through `SeriesRepository.get_by_fallback`, and check an edit with `identity_holder` in the turn that writes or opens it. Never read the `series` row alone.

## An edit of title, season, year or offset

- With the file ledger it is a RELOCATE op: `docs/agents/episode-versions.md` and the docstring of `services/relocate.py`.
- `torrent.pikpak_cloud_path` is spelled as `Bangumi.save_path` is (`Bangumi/...`), and the paths of the ledger and of a `Relocation` start at the root (`/Bangumi/...`, `clean_cloud_path`). Never compare one with the other as they are.
- With qBittorrent it writes what is wanted in one queue turn and calls no downloader: the docstring of `services/show_edit.py` has the rules and the refusals. The settle (`services/renamer.py`) moves and names the files right after, and again at each rename tick. Skill: `torrent-rename`.
- With either downloader it must send the `version` and `series_version` the page showed, else 409 `stale_view`; when either moved since, whichever of the two the edit writes, 409 `version_conflict`.
- The show is the unit, not the card: an edit of title, season or year marks the files of every card of the series.
- `rename_status` says whether a torrent's files are where the rule says and called what it says. `renamed_at` says since when the episode can be watched, and an edit keeps it. Choose what to settle by `rename_status`, never by `renamed_at`.
- Such an edit clears `path_override` on every card of the series (with the file ledger in the turn that commits the move), and nothing writes it any more. Older programs pinned the folder an edit moved to and left the slots with the old names. `unpin_shows` in `services/show_edit.py` puts such a show right on each start, before any job runs, and leaves pinned what it cannot do safely. So a pin that is left is a folder of the owner's own, or a show whose cards or slots an edit must sort out first: also one with an episode in another slot than its name and the card's offset give (`misnumbered`), which an edit of the pinned show puts where the offset on its page says.
- The offset is the card's, the episode slots are the show's: an edit is refused (`offset_shared`) when an episode it would shift also has a release of another card.
- With qBittorrent an edit, and "rename again", first put each release in the one slot of its episode (`domain/release_seats.py`): older programs left some in two, and numbered specials with the offset. Nothing is renamed for that without one of the two. When two slots meet and a pin cannot hold any more, its release is held as `pinned_before`: nothing replaces either file until the owner chose.
