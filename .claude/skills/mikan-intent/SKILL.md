---
name: mikan-intent
description: "Model-check (TLA+) the owner's subscribes and unsubscribes of one Mikan show from the WebUI (the mikan_command row, its send, its local half, the finisher) against a lost answer, a late request, a restart at any step, another login, newer choices and a changed card. Use before and after changing a file in its model/covers.txt, or adding a path that sends a Mikan subscribe or unsubscribe."
---

# Mikan subscribe and unsubscribe order (TLA+)

## Keeping the model true

- A request that decides, sends, then acts locally is three steps, and a restart may come between any two.
- A POST that lost its answer may be applied at any time until `Age`, also after a newer one. Never assume Mikan does them in the order they were sent.
- `apart` marks where the rules leave Mikan and the card different. Never add a mark to make `Agree` pass: first show, with a test, that the rules in `services/subscription.py` say so.
- A rule that newly fails is a bug until shown otherwise: replay the path as a test in `backend/src/tests/test_services/test_mikan_commands.py`.

## Not covered

- More than one show, two requests, one restart, one new login or one card change.
- A choice for the whole show beside one for a subgroup, and a card an unfinished file operation holds (`test_mikan_commands.py`, `test_ledger/test_mikan_unsubscribe.py`).
- How soon the finisher ends a command: the model has no time but "long enough after the send". The tests count the ticks.
- The downloader lane and file moves (`torrent-download-locks`).
- Tombstones and merges (`bangumi-lifecycle`).
- A subscription the owner changes on Mikan's own site.
