# The homepage card's X/Y

Paths are under `backend/src/module/`. The rules are in the docstrings of `domain/card_completion.py`, `services/card_status.py` and `TorrentRepository.card_episodes`.

- A downloaded row that was never renamed (a legacy PikPak row, a qBittorrent rename conflict or error) counts as not done on purpose: the missing episode points the owner at the stuck row.
- Prove a change end to end offline with `.claude/skills/verify/features/home-card-status.md`.

## Known limits

- A scan is all or nothing: one folder that cannot be listed fails the whole scan, and the last one stays.
- After a restart, until the first scan finishes (about 15 s on PikPak), the cards count from the database alone: a cloud error shows late, nothing shows done that is not.
- A cloud error reaches an open page within one scan interval plus one poll (600 s in production + 60 s). The page shows no sign that the scan is old; `CLOUD_STATUS.last_error` is only logged.
- A download PikPak finishes more than 120 s after its send reaches the card at the next scheduled tick.
- An early ledger wake that finds the rename lock held (a rule edit, a title change) is lost; the scheduled tick catches up.
- The time rule compares UTC wall-clock times. If the clock steps back, an error seen after a completion may not hide the episode until a later scan. The model does not cover this.
- A hash no scan asks for any more keeps its last observation in memory until the process restarts: a few hundred small entries at most.
