---
name: torrent-rename
description: "Model-check (TLA+) where a torrent's files are, their names and its rename_status / renamed_at while the qBittorrent settle runs and the owner edits the show, renames again or retries a conflict. Use before and after changing a file in its model/covers.txt, or any code that writes rename_status or renamed_at."
---

# Torrent rename status (TLA+)

This is the qBittorrent path. With PikPak the settle never runs: the file ledger marks a torrent DONE, and the `file-ledger` skill's `LedgerPlace` (`DoneOnlyCommitted`) and `LedgerDone` models check that.

An edit writes what is wanted and takes no lock. The settle moves and names the files and writes `done` only for what it read back, in a turn that finds the show unchanged; `TorrentRename_nocheck.cfg` shows what happens without that check.

## Keeping the model true

- A new field that changes the folder or the file name needs its own variable, and raises the series' or the card's version.
- A new downloader call inside a step needs its own action, so a crash and an edit can fall between.
- After a change, check every write of `rename_status` or `renamed_at`: only `record_settled` writes `done` for a qBittorrent file, or a swap that placed it. `remove_put_away` writes it on a release whose file goes: nothing is left to settle.
- A rule that newly fails is a bug until shown otherwise: replay the path with `ShowRig` (`backend/src/tests/show_rig.py`) and `backend/src/tests/fake_qbittorrent.py`.

## Not covered

- Which names a show's files get, and in what order when they trade names: `domain/show_layout.py`, `test_show_layout.py` and `test_show_settle.py`. So are one torrent of two cards, and subtitles. Of the numbers only the offset is here: it moves regular episodes and no special (`TorrentRename_specials.cfg`).
- Which episode slot a release is in after an older program left it in two: `domain/release_seats.py`, `test_show_numbers.py`.
- Episode slots (`HOLD`, `STANDBY`, `DEFER`, `SWAP`): none marks a row DONE before its file holds the name, so the rules are unchanged. The swap is the `version-swap` model.
- A delete, a re-download or a swap during a step: they wait for the downloader lane the step holds.
- A move qBittorrent takes only after its request timed out.
- A disabled card: only the files named before are settled, the same way.
