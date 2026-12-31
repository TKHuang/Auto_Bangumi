---
name: torrent-rename
description: "Model-check (TLA+) where a torrent's files are, their names and its rename_status / renamed_at while the qBittorrent settle runs and the owner edits the show, renames again or retries a conflict. Use before and after changing a file in its model/covers.txt, or any code that writes rename_status or renamed_at."
---

# Torrent rename status (TLA+)

This is the qBittorrent path. With PikPak the settle never runs: the file ledger marks a torrent DONE, and the `file-ledger` skill's `LedgerPlace` (`DoneOnlyCommitted`) and `LedgerDone` models check that.

An edit writes what is wanted and takes no lock. The settle moves and names the files and writes `done` only for what it read back, in a turn that finds the show unchanged; `TorrentRename_nocheck.cfg` shows what happens without that check. Whether a file is there is what the disk shows, not its torrent (`TorrentRename_torrentsword.cfg` is the code that believed the torrent).

A release whose episode another one has is written down as `standby`, so a tick with nothing to do asks qBittorrent nothing (`TorrentRename_unrecorded.cfg` is the code that left it `pending`), and it is due again by itself once the episode has no file in use (`TorrentRename_leftbehind.cfg` is a settle that would forget it).

The settle asks whose a torrent is before it changes anything: AutoBangumi's category, or a folder AutoBangumi named for it. `TorrentRename_theowners.cfg` is the code that went by the info-hash, `TorrentRename_foldernotnamed.cfg` a move whose folder is not written down first. A file another torrent may have written is left alone (`TorrentRename_sharedfile.cfg` took it). A disk that is away ends the step with nothing written (`TorrentRename_diskaway.cfg` called its files gone).

A release the settle found gone is not there to watch: `renamed_at` is cleared, and `Torrent.was_named` keeps that it was there once (`TorrentRename_stillwatchable.cfg` is the code that kept `renamed_at`, so the homepage went on counting a collection without a video).

## Keeping the model true

- A new field that changes the folder or the file name needs its own variable, and raises the series' or the card's version.
- A new downloader call inside a step needs its own action, so a crash and an edit can fall between.
- After a change, check every write of `rename_status` or `renamed_at`: only `record_settled` writes `done` for a qBittorrent file, or a swap that placed it, which makes the row `pending` again in the turn that ends it (`RenameAgain` here). `remove_put_away` and `nothing_to_settle` write it on a release that has no file any more: nothing is left to settle. The next edit looks again for one that was lost or let go of, never for one whose torrent went by a decision (`Torrent.held` false).
- A rule that newly fails is a bug until shown otherwise: replay the path with `ShowRig` (`backend/src/tests/show_rig.py`) and `backend/src/tests/fake_qbittorrent.py`.

## Not covered

- Which names a show's files get, and in what order when they trade names: `domain/show_layout.py`, `test_show_layout.py` and `test_show_settle.py`. So are one torrent of two cards, and subtitles. Of the numbers only the offset is here: it moves regular episodes and no special (`TorrentRename_specials.cfg`).
- Which episode slot a release is in after an older program left it in two: `domain/release_seats.py`, `test_show_numbers.py`.
- Which release an episode has: here it is one fact (`taken`). `HOLD` and `DEFER` mark no row DONE before its file holds the name, so the rules are unchanged. The swap is the `version-swap` model.
- A delete, a re-download or a swap during a step: they wait for the downloader lane the step holds.
- A move qBittorrent takes only after its request timed out, and a disk that goes away while qBittorrent moves files to or from it.
- How the adapter tells a disk that is away from a library that is empty (`_must_see`): `test_library_away.py` and `test_qbittorrent_contract.py`.
- A disabled card: only the files named before are settled, the same way.
