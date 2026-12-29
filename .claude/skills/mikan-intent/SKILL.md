---
name: mikan-intent
description: "Model-check (TLA+) the owner's subscribe and unsubscribe of one Mikan show from the WebUI against the login epoch, the order Mikan answers in, newer requests of the same show and a card replaced under another id. Use before and after changing a file in its model/covers.txt, or adding a path that sends a Mikan subscribe or unsubscribe."
---

# Mikan subscribe and unsubscribe order (TLA+)

## Keeping the model true

- A request that waits, sends, then acts locally is three steps.
- A rule that newly fails is a bug until shown otherwise: replay the path as a test in `backend/src/tests/test_services/test_wave3_round4.py` (two sessions, separate tasks).

## Not covered

- More than one show, two requests, two epoch changes or one card replacement.
- The downloader lane and file moves (`torrent-download-locks`).
- Tombstones and merges (`bangumi-lifecycle`).
- Mikan failing to answer: `remote_error(sent=True)` keeps everything local.
