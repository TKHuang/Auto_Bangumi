---
name: torrent-download-locks
description: "Model-check (TLA+) the RSS refresh submitting torrents while the WebUI disables, deletes with files, enables or undoes a merge of the same bangumi (model), one torrent of two cards with several adds under way (model-shared), and the PikPak dispatch (model-inbox). Use before and after changing a file in one of the covers.txt, or anything that moves torrent rows between bangumi."
---

# Torrent download vs. disable, delete and undo (TLA+)

Run `scripts/formal/check.sh torrent-download-locks`. The `.tla` header maps each action to its code.
