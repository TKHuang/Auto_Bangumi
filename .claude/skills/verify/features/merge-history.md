# Merge history

A user opens Merge History, sees past bangumi merges, and can undo one.

## Sub-features

- `merge` `POST /api/v1/bangumi/merge` moves torrents and tasks into one bangumi. API only: no WebUI entry.
- `merge-history` `GET /api/v1/merge-history/` (`webui/src/pages/index/merge-history.vue`).
- `merge-undo` `Undo` → `Undo this merge?` → `POST /api/v1/merge-history/{id}/undo` → `Undone`.

## How to get to it (user POV)

- Sidebar → Merge History → a row → `Undo`.

## Driving it with agent-browser

Preconditions:

- Two bangumi this run created in one series, merged through the API. Source: `backend/src/module/api/v1/merge.py`, `backend/src/module/services/bangumi_merge.py`.

- Not yet driven live.

## Gotchas

- A merge moves PikPak tasks between bangumi; it takes both bangumi locks.
