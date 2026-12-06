# AutoBangumi

AutoBangumi subscribes to anime RSS feeds (mostly Mikan Project), downloads the torrents through qBittorrent or PikPak, renames the files to `Title S01E01` names for media libraries, and has a Vue WebUI.

`AGENTS.md` files are the only source of agent instructions. Each `CLAUDE.md` only imports the `AGENTS.md` beside it.

## Map

- `backend/`: the FastAPI app. Entry point `backend/src/main.py`, code in `backend/src/module/`, tests in `backend/src/tests/`, migrations in `backend/alembic/versions/`.
- `webui/`: Vue 3, Vite 8 and UnoCSS. Pages in `webui/src/pages/`, API clients in `webui/src/api/`, strings in `en.json` and `zh-CN.json`. In production FastAPI serves the build (`backend/src/module/api/static.py`).
- `.claude/skills/`: `verify` drives the dev stack; the other skills are TLA+ models (see "Hard rules").
- `scripts/formal/check.sh`: runs the TLA+ models.
- `docs/`: the user documentation site. `docs/agents/` holds the agent docs listed below.
- `.scratch/`: local issues and specs.
- `Makefile`, `docker-compose.dev.yml`, `Dockerfile`, `entrypoint.sh`: the dev stack and the production image.
- Settings: `backend/src/module/conf/` reads `config/config.json` under the working directory (`/app/config` in the image, a mounted volume). A dev build, which has no `module/__version__.py`, reads `config/config_dev.json` instead.

## Commands

Backend (Python 3.14, uv). `uv run` installs the dev tools (pytest, ruff) from the lock file.

```bash
cd backend
mkdir -p config    # a fresh worktree has no backend/config/; without it the tests fail to write config_dev.json

uv run python -m pytest src/tests -q    # full suite, about 6 min
uv run python -m pytest src/tests/test_repositories/ src/tests/test_domain/ src/tests/test_services/ -q    # fast unit tests
uv run python -m pytest src/tests/test_repositories/test_torrent.py::TestTorrentRepository::test_create_torrent_success -q
uv run ruff check src
```

WebUI (Node 24.15 or newer, pnpm 12). The image builds with Node 26, which has no Corepack, so install pnpm with `npm install -g pnpm@12.25.1`.

```bash
cd webui
pnpm install
pnpm test --run   # vitest; without --run it watches and never exits
pnpm build
pnpm lint:fix     # oxlint and eslint
pnpm format       # prettier
```

A commit that stages files under `webui/` runs `pnpm lint` and `pnpm format:check` in the pre-commit hook (`webui/.husky/pre-commit`). The hook only checks, so run `pnpm lint:fix && pnpm format` first.

Dev stack: `make dev`, `make down`, `make logs-backend`, `make clean` (also removes the named volumes). Start the stack only through `make`, as `.claude/skills/verify/SKILL.md` says.

## Hard rules

- **PikPak and production.** Follow `.claude/skills/verify/SKILL.md` before you start the dev stack. Dev and production share one paid PikPak account: a dev login logs production out, and repeated failed logins ban the account for 24 h. Dev downloads go only to `Bangumi-dev`, and with PikPak every download first to the file ledger's inbox, only `Bangumi-dev-inbox` (`docs/agents/episode-versions.md`). Touch the production container `ab` only as that skill allows.
- **Schema.** Change the database schema only with a new Alembic revision. The commands are in `backend/AGENTS.md`.
- **Mikan secrets.** The Mikan username, password, cookies and MyBangumi token live only in `data/mikan_session.enc`. Never put them in a log line, an API answer, `config.json`, the database (the feed URL aside, `docs/agents/mikan.md`), a test fixture or a commit; answers show the token's last 4 characters only. Never answer 401 for a Mikan problem: the WebUI logs out on any 401.
- **Changes wait in one queue.** Every write and every downloader change goes through `concurrency/mutation.py` (`docs/agents/locks.md`); a destructive request checks the versions its page showed (`docs/agents/stale-view.md`). Do not add per-row locks.
- **No network to Mikan from dev or tests.** Tests use `tests/fake_mikan.py`; never log in to or POST to the real Mikan.
- **Formal models.** When a change touches code that a TLA+ model covers, follow that model's skill before and after the change, and run `scripts/formal/check.sh <name>` (no argument runs all, about a minute). The models are `bangumi-lifecycle`, `rss-feed-recreate`, `torrent-download-locks`, `torrent-rename`, `mikan-resolution`, `mikan-intent`, `stale-view`, `pikpak-session`, `version-swap` and `file-ledger` (`.claude/skills/<name>/SKILL.md`); each skill names the code it covers. Known findings are expected failures in each model's `.expected` file.
- **Commits.** Write the subject as `type(scope): Capitalized imperative`, for example `fix(api): Count an episode only once its release finished downloading`.
- **Agent docs.** Keep this file under 16 KB. Put a rule that only one subsystem needs in that subsystem's doc below, and add one line here that says when to read it.

## Rule table

Each rule below is enforced by the checks beside it, and each check fails on the code from before the rule. When a check fails, fix the code and leave the check as it is. The details are in `docs/agents/episode-versions.md` under "One batch for every answer, and no dead ends".

| Rule | Enforced by |
|---|---|
| Deleting a torrent, member or rule never leaves an `official` `cloud_file` on a slot with no active member, and a release waiting for an episode with no official video can always be placed, as the very video the owner picked. | The `ledger_member_release` trigger and migration `0023_member_release`. `test_item27_version_center.py::TestNoOrphanOfficialVideo`, `TestPlaceAnEpisodeWithNoOfficialVideo`, `TestPlaceTheCutTheOwnerPicked` and `TestPlaceSurvivesACloudReadThatCannotTell`. `file-ledger` `LedgerOrphan` `NoOrphanOfficial` and `NoDeadEnd` (`OldCascade.cfg` fails them). |
| A PLACE of one episode that stopped `needs_owner` before its video became official (`name_taken`) offers `discard` beside `retry`, so a retry that only stops again is never the only answer. A PLACE of several episodes still offers `retry` alone. | `ledger_executor.discardable` and `LedgerOps.discard`. `TestEveryStoppedOpHasAWayOut` and `TestDiscardAStoppedPlace`. `file-ledger` `LedgerPlace` `NameTakenHasExit` (`NoDiscard.cfg` fails it) and `LedgerOrphan` `NeedsOwnerHasExit`. |
| Every standard version-center answer (fill, place, replace, shelve, reject, keep, and the Needs-you retry, rollback, restore, discard, recheck, abandon and subtitle retry) is a pick in `useLedgerBatch`, sent by `LedgerBatchBar` through `/ledger/decisions` or `/ledger/answers`. No component calls a single-answer client. | The `BatchLine` type (`webui/src/utils/ledger.ts`). `apiLedger`'s allowed set in `ledger-batch-contract.test.ts`, and `ledger-item27.test.ts`. |

## Read before you change

- `backend/AGENTS.md`: anything under `backend/`. It holds the layer rules, the write and lock rules, the torrent and bangumi types, and how to write tests.
- `docs/agents/locks.md`: code that writes a bangumi, series, feed, torrent row, pending item, merge record or version slot, calls the downloader to change tasks or files, or takes a feed reservation.
- `docs/agents/stale-view.md`: a route or service that deletes, re-creates, rebinds, collects or unsubscribes, the version triggers, or the WebUI requests that send `shown`.
- `docs/agents/bangumi-lifecycle.md`: disable, delete, enable, merge undo, bury or revive of a card, the pending resolve, or anything a subscribe creates.
- `docs/agents/mikan.md`: `mikan/`, `services/mikan_*.py`, `services/subscription.py`, `api/v1/mikan.py`, or the WebUI's Mikan page. It also lists the known gaps the owner accepted (I1–I10).
- `docs/agents/downloader.md`: `services/downloader/`, or code that gives the downloader save paths and folder ownership.
- `docs/agents/episode-versions.md`: renaming, episode slots, version swaps, the version center, the episode counts on a bangumi card, or the file ledger and its download inbox.

## Agent skills

- Issue tracker: local Markdown under `.scratch/`, not GitHub. See `docs/agents/issue-tracker.md`.
- Triage labels: the five default role labels, used as they are. See `docs/agents/triage-labels.md`.
- Domain docs: single context, root `GLOSSARY.md` and `docs/adr/` once they exist. See `docs/agents/domain.md`.
