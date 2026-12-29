---
name: stale-view
description: "Model-check (TLA+) a destructive change sent from a page (delete or re-create a feed's cards, delete, disable, unsubscribe, a card edit that moves files) against what that page showed, while the refresh and other requests change the cards. Use before and after changing a file in its model/covers.txt, or adding a route that deletes, re-creates, rebinds, collects or unsubscribes."
---

# A change from a stale page (TLA+)

Run `scripts/formal/check.sh stale-view`. The `.tla` header maps each action to its code.
