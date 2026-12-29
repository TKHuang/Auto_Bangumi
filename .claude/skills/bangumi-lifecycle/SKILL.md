---
name: bangumi-lifecycle
description: "Model-check (TLA+) a bangumi rule's flags (deleted, active, pending_review), merge and undo, unsubscribe and re-subscribe, and a card whose files are moving, against what the WebUI lists and the refresh downloads. Use before and after changing a file in its model/covers.txt, or any code that writes those flags or lists or downloads by them."
---

# Bangumi rule lifecycle (TLA+)

Run `scripts/formal/check.sh bangumi-lifecycle`. The `.tla` header maps each action to its code.
