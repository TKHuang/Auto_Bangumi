# AutoBangumi

AutoBangumi subscribes to anime RSS feeds (mostly Mikan Project), downloads the torrents through qBittorrent or PikPak, renames the files to `Title S01E01` names for media libraries, and has a Vue WebUI (`webui/`) on a FastAPI backend (`backend/`).

This is the owner's own version and does not follow the official AutoBangumi it was forked from: do not weigh compatibility with the official project, and leave its `.github/workflows` alone.

## Commands

- Backend, from `backend/`: `uv run python -m pytest src/tests -q` (about 12 min) and `uv run ruff check src`.
- WebUI: the scripts in `webui/package.json`. Node 26 has no Corepack: install the pnpm version that file names with `npm install -g`.
- TLA+ models: `scripts/formal/check.sh --changed` runs the models whose `covers.txt` names a file you changed (minutes each; `--list` only names them). Read the skill of each before and after the change; `grep -rl <file> .claude/skills --include=covers.txt` finds it before you start. Known findings are the expected failures in the `.expected` files.

## Hard rules

- **PikPak and production.** Dev and production share one paid PikPak account: a dev login logs production out, and repeated failed logins ban the account for 24 h. Follow `.claude/skills/verify/SKILL.md` before you start the dev stack (only through `make`) and before you touch the production container `ab`.
- **Database file.** While the service runs, never open `bangumi.db`, `bangumi.db-wal` or `bangumi.db-shm` from the host, not even with `mode=ro`: the host and the container do not share SQLite's locks, so the app may read a stale page and lose a write with no error. Query inside the container. To analyse on the host, first make a backup inside the container with SQLite's backup API, then copy that backup out.
- **Mikan secrets.** The Mikan username, password, cookies and MyBangumi token live only in `data/mikan_session.enc`. Never put them in a log line, an API answer, `config.json`, the database (the feed URL aside, `docs/agents/mikan.md`), a test fixture or a commit; answers show the token's last 4 characters only.
- **The real Mikan.** Never log in to or send anything to the real Mikan from the dev stack or an ad-hoc script.
- **Checks.** When a test, lint, hook or model check fails, fix the code and leave the check as it is.

## Read before you change

- `GLOSSARY.md`: the domain terms, with the words to avoid. Use them in names, docstrings and WebUI text.
- `docs/agents/locks.md`: code that writes the database, calls the downloader to change tasks or files, or takes a feed reservation.
- `docs/agents/stale-view.md`: a route or service that deletes, re-creates, rebinds, collects or unsubscribes, or the WebUI requests that send `shown`.
- `docs/agents/bangumi-lifecycle.md`: disable, delete, enable, merge undo or revive of a card, the pending resolve, or anything a subscribe creates.
- `docs/agents/mikan.md`: `mikan/`, the Mikan services and routes, `services/subscription.py`, or the WebUI's Mikan page. It lists the gaps the owner accepted (the `I` numbers).
- `docs/agents/downloader.md`: `services/downloader/`, or code that gives the downloader save paths.
- `docs/agents/series-and-season.md`: where a series' season comes from, the folder naming rule, or a card edit of the title, season, year or offset.
- `docs/agents/episode-versions.md`: renaming, episode slots, version swaps, the version center, or the file ledger and its download inbox.
- `docs/agents/card-status.md`: the homepage card's `X/Y`, the downloader scan behind it, or the homepage polling.

Issues live in `.scratch/<feature>/issues/<NN>-<slug>.md`, not on GitHub; copy the header lines of an existing one.
