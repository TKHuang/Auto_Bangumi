---
name: card-status
description: "Model-check (TLA+) whether the homepage card counts one episode done, from the database and the last downloader scan, across a re-download, a completion, a cloud break, a disabled card, failed or overlapping scans and a restart. Use before and after changing a file in its model/covers.txt."
---

# Homepage card status (TLA+)

The rules in plain words and the tests that enforce them are in `docs/agents/card-status.md`.

`CardStatus.cfg` is PikPak and `Qbittorrent.cfg` qBittorrent. Every other config is a design the code must not return to. Those the model does not explain:

- `NewestOnly.cfg` (`OfficialFirst = FALSE`): the card reads the torrent's newest download only. A failed re-download hides an episode whose video is in the library.
- `CloudUpgrades.cfg`: the snapshot may add a done episode. One whose first download broke and is queued again stays counted from an old scan.
- `DropUnscanned.cfg`: a scan replaces the whole snapshot. Disable a card with a known error, let a scan run, enable it, and it reads all done.
- `KeepsTheLost.cfg` (`WritesLoss = FALSE`): the settle found the files of a download gone and kept `renamed_at`, so the card went on counting it. No scan sees such a loss: qBittorrent lists the file as whole (`silent`).

## Keeping the model true

- Compare the scan's `started_at` with `done_since`; do not add a `forget(key)` to the writers instead.
- Look for any new `except` that turns a downloader failure into an empty map.
- A rule that newly fails is a bug until shown otherwise.

## Not covered

- More than one episode, more than two downloads of it, or more than two clock ticks (three with one download).
- A collection of which some videos are gone: `renamed_file_count` counts those that are there (`test_lost_on_disk.py`).
- `Shown` is the count the card has when enabled; a disabled card shows none.
- When the ledger tick makes the database's `Complete`: it may happen at any step.
- The Torrents window.
- How the database counts an episode (slots, retired and held releases, a kept file, a video from before the ledger), and that a video from a folder is asked for by its file ID.
- The scan's timeout length and the WebUI's polling.
