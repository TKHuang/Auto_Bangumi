# Place and name downloaded episodes

With PikPak the rename job runs the file ledger instead of the renamer: it takes a finished download from `Bangumi-dev-inbox` and places it in the Season folder as `<title> S01E40.mkv`. The renamer runs for qBittorrent only.

Precondition: a bangumi with one PikPak download (from `rss-subscribe.md`).

- **Wait for finish.** Card → `Torrents`, or poll `$S/api.sh "$RUN" GET /api/v1/bangumi/torrent/<bangumi id>`. Do not poll faster than every 30 s; each call lists PikPak tasks. `name` stays the RSS title; it never shows the new file name.
- **Placed on the tick.** The log shows `[inbox] attempt <n>: complete`, `[tidy] attempt <n>: op <o> places ...`, `[ledger] op <o> committed`.
- **Proof.** Save those lines. `$S/db.sh "select id, rename_status, renamed_at, renamed_file_count from torrent where state='pending'"` prints `done`, a timestamp and the number of placed files.

## Gotchas

- The log format has no logger name, so grep message text, not the module.
- The card's `Re-rename` still calls the old renamer; the PikPak adapter refuses to rename by path.
