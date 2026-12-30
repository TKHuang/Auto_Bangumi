---
name: torrent-download-locks
description: "Model-check (TLA+) the RSS refresh submitting torrents while the WebUI disables, deletes with files, enables or undoes a merge of the same bangumi and the removal runs, and (model-inbox) the PikPak dispatch that refresh, re-download and recovery share. Use before and after changing a file in either covers.txt, or anything that moves torrent rows between bangumi."
---

# Torrent download vs. disable, delete and undo (TLA+)

Run `scripts/formal/check.sh torrent-download-locks`. The `.tla` header maps each action to its code.
