# AutoBangumi

AutoBangumi subscribes to anime RSS feeds (mostly Mikan Project), downloads the torrents through qBittorrent or PikPak, renames the files to `Title S01E01` names for media libraries, and has a Vue WebUI (`webui/`) on a FastAPI backend (`backend/`).

## Commands

- Backend, from `backend/`: `uv run python -m pytest src/tests -q` (about 12 min) and `uv run ruff check src`.
- WebUI, from `webui/`: install pnpm with `npm install -g pnpm@12.25.1` (Node 26 has no Corepack). `pnpm install` also installs the git hooks. Run `pnpm test --run`: without `--run` vitest watches and never exits.

## Hard rules

- **PikPak and production.** Dev and production share one paid PikPak account: a dev login logs production out, and repeated failed logins ban the account for 24 h. Follow `.claude/skills/verify/SKILL.md` before you start the dev stack (only through `make`) and before you touch the production container `ab`. Dev downloads go only to `Bangumi-dev`, and with PikPak first to the file ledger's inbox `Bangumi-dev-inbox`.
- **Database file.** While the service runs, never open `bangumi.db`, `bangumi.db-wal` or `bangumi.db-shm` from the host, not even with `mode=ro`: the host and the container do not share SQLite's locks, and `mode=ro` still touches `-shm`, so the app may read a stale page and lose a write with no error. Always query inside the container. To analyse on the host, first make a backup inside the container with SQLite's backup API, then copy that backup out.
- **Schema.** Change the database schema only with a new Alembic revision (`backend/AGENTS.md`).
- **Mikan secrets.** The Mikan username, password, cookies and MyBangumi token live only in `data/mikan_session.enc`. Never put them in a log line, an API answer, `config.json`, the database (the feed URL aside, `docs/agents/mikan.md`), a test fixture or a commit; answers show the token's last 4 characters only.
- **The real Mikan.** Never log in to or send anything to the real Mikan from the dev stack or an ad-hoc script; pytest refuses it (`backend/src/tests/no_real_mikan.py`).
- **Formal models.** When a change touches code a TLA+ model covers (each `.claude/skills/<name>/SKILL.md` names its code), follow that skill before and after the change and run `scripts/formal/check.sh <name>` (no argument runs every model and takes well over 20 minutes). Known findings are the expected failures in each model's `.expected` files.
- **Checks.** When a test, lint, hook or model check fails, fix the code and leave the check as it is.

## Read before you change

- `backend/AGENTS.md`: anything under `backend/`.
- `docs/agents/locks.md`: code that writes a bangumi, series, feed, torrent row, pending item, merge record, version slot or ledger row, calls the downloader to change tasks or files, or takes a feed reservation.
- `docs/agents/stale-view.md`: a route or service that deletes, re-creates, rebinds, collects or unsubscribes, the version triggers, or the WebUI requests that send `shown`.
- `docs/agents/bangumi-lifecycle.md`: disable, delete, enable, merge undo, bury or revive of a card, the pending resolve, or anything a subscribe creates.
- `docs/agents/mikan.md`: `mikan/`, the Mikan services and routes, `services/subscription.py`, or the WebUI's Mikan page. It lists the known gaps the owner accepted (I1–I10).
- `docs/agents/downloader.md`: `services/downloader/`, or code that gives the downloader save paths and folder ownership.
- `docs/agents/series-and-season.md`: where a series' season comes from, the folder naming rule, or a card edit of the title, season, year or offset.
- `docs/agents/episode-versions.md`: renaming, episode slots, version swaps, the version center, or the file ledger and its download inbox.
- `docs/agents/card-status.md`: the homepage card's `X/Y` (what it is for: PikPak errors at a glance, instantly), the counts of `GET /bangumi/get/all`, the downloader scan behind them, or the homepage polling and re-download refresh.
- `docs/agents/issue-tracker.md`: before you file or update an issue. Issues live in `.scratch/`, not on GitHub.
