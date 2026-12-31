# The homepage card's X/Y

Paths are under `backend/src/module/`. The rules are in the docstrings of `domain/card_completion.py`, `services/card_status.py` and `TorrentRepository.card_episodes`.

- With PikPak, what is playable is read from the official video the ledger holds, never from what a download of it does. A re-download that waits, runs, was refused or failed shows on its row in the Torrents window and takes nothing off the card.
- PikPak keeps every finished task, so two tasks can carry one hash. Ask the downloader by `TrackedTorrent.key` (the attempt's task, or the video's file ID) and match its answer by the same key. The hash is only for qBittorrent and for rows from before the ledger.
- With qBittorrent a download none of whose videos is left counts nothing: the settle clears `renamed_at` in the turn it finds them gone, and a `renamed_file_count` of 0 keeps that they were there once (`Torrent.was_named`). A collection with some of its videos left still counts.
- A downloaded row that was never renamed (a legacy PikPak row, a qBittorrent rename conflict or error) counts as not done on purpose: the missing episode points the owner at the stuck row.
- Prove a change end to end offline with `.claude/skills/verify/features/home-card-status.md`.

## Known limits

- With qBittorrent nothing tells AutoBangumi that a file went from the disk. The card counts it until something looks: another release of the episode, an edit, "rename again".
- A scan is all or nothing: one video PikPak does not say is there or gone fails the whole scan, and the last one stays.
- After a restart, until the first scan finishes (about 15 s on PikPak), the cards count from the database alone: a cloud error shows late, nothing shows done that is not.
- A cloud error reaches an open page within one scan interval plus one poll (600 s in production + 60 s). The page shows no sign that the scan is old; `CLOUD_STATUS.last_error` is only logged.
- A download PikPak finishes more than 120 s after its send reaches the card at the next scheduled tick.
- An early ledger wake that finds a tick still running is lost; the scheduled tick catches up.
- The time rule compares UTC wall-clock times. If the clock steps back, an error seen after a completion may not hide the episode until a later scan. The model does not cover this.
- A task, file or hash no scan asks for any more keeps its last observation in memory until the process restarts: a few hundred small entries at most.
