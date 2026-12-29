# Manage RSS feeds

RSS Manager (`/#/rss`): each row's menu (`.i-mdi:dots-vertical`) has `Refresh`, `Recreate`, `Edit`, `Delete`; ticking rows shows `Enable`, `Disable`, `Delete`. Delete is in [bangumi-delete.md](bangumi-delete.md).

Precondition: a feed this run added (`rss-subscribe.md`).

- **Refresh.** `agent-browser click '.i-mdi\:dots-vertical'` → `find text "Refresh" click`. With every kept episode downloaded or excluded, the log shows no new `[inbox] attempt ... submitting`.
- **Disable / enable.** Tick the row's checkbox (the one under `cell ""`, not the `columnheader` one) → `Disable`; `$S/db.sh "select id, enabled from rssitem"` shows `0`. The selection clears; tick again → `Enable` → `1`.
- **Edit.** Row menu → `Edit`, fill the `Optional` (Name) textbox, `Update`; `rssitem.name` changes.

`Refresh` sends every waiting episode to PikPak, new ones of the feed included. Refresh only the feed this run created, after its bangumi keeps one episode.
