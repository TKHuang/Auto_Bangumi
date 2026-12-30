---
name: rss-feed-recreate
description: "Model-check (TLA+) one RSS feed's last_status, feed lock and old cards' files while the user re-subscribes it (recreate) and the scheduled refresh runs, with an app restart at any step. Use before and after changing a file in its model/covers.txt, or any code that writes last_status or takes the feed lock."
---

# RSS feed recreate status (TLA+)

## Keeping the model true

- Each action is one commit, one read or one lock step. If `subscribe` gains or loses a commit, or the refresh takes or releases the feed lock elsewhere, add or remove a step.
- Never store a "being recreated" mark in the database: a restart leaves it behind and the refresh skips the feed forever (`FeedNotStuck`).
- Never delete the old files before the turn that replaces the cards: a refusal or a restart in between leaves cards without files (`FilesFirst.cfg`).
- The turn that saves a card also writes that its own feed is still to be read (`Bangumi.read_owed`), and only the turn that stores what the feed listed ends that: a request that alone knows it forgets it when it stops (`ReadNotOwed.cfg`).
- A rule that newly fails is a bug until shown otherwise: replay the path as a test. For the restart, raise `CancelledError` from a patched step of `subscribe`.

## Not covered

- More than one feed, one re-subscribe at a time or one restart.
- Which torrents the new cards download, and a re-create that keeps the files.
- A card disabled or deleted while it owes the first read (`bangumi-lifecycle`), and more than one new card.
- The eps completion and downloads the refresh runs after the pipeline.
- The WebUI's `autoDeleteOnCancel`.
