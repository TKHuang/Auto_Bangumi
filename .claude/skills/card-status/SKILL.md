---
name: card-status
description: "Model-check (TLA+) whether the homepage card counts one episode done, from the database and the last downloader scan, across a re-download, a completion, a cloud break, a disabled card, failed or overlapping scans and a restart. Use before and after changing a file in its model/covers.txt."
---

# Homepage card status (TLA+)

The rules in plain words and the tests that enforce them are in `docs/agents/card-status.md`.

Every config but `CardStatus.cfg` is a design the code must not return to. Two are not explained in the model:

- `CloudUpgrades.cfg`: the snapshot may add a done episode. PikPak keeps the old `completed` task of a re-downloaded hash, so the episode stays counted while it downloads again.
- `DropUnscanned.cfg`: a scan replaces the whole snapshot. Disable a card with a known error, let a scan run, enable it, and it reads all done.

## Keeping the model true

- Compare the scan's `started_at` with `done_since`; do not add a `forget(hash)` to the writers instead.
- Look for any new `except` that turns a downloader failure into an empty map.
- A rule that newly fails is a bug until shown otherwise.

## Not covered

- More than one episode (one hash), or more than three clock ticks.
- `Shown` is the count the card has when enabled; a disabled card shows none.
- When the ledger tick makes the database's `Complete`: it may happen at any step.
- The Torrents window.
- How the database counts an episode (slots, retired and held releases, a kept file).
- The scan's timeout length and the WebUI's polling.
