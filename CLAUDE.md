# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

AutoBangumi is an automated anime subscription and download management system. It monitors RSS feeds (primarily Mikan Project), auto-downloads via qBittorrent or PikPak, renames files to media-library-friendly format (S01E01), and provides a Vue web UI.

## Build & Run Commands

### Backend (Python 3.14 / FastAPI)

Python 3.14 (`backend/.python-version`), dependencies locked in `backend/uv.lock`. The dev tools (pytest, pytest-asyncio, ruff, ...) are the uv `[dependency-groups] dev` group, so a plain `uv sync` (or the first `uv run`) installs them; production installs with `uv sync --locked --no-dev`.

```bash
cd backend

# Full suite: unit, contract, migration and e2e (~4 min, ~2540 tests)
uv run python -m pytest src/tests -q

# Run all e2e tests (~3 min, 250 tests)
uv run python -m pytest src/tests/test_e2e/ -q

# Run a specific test module
uv run python -m pytest src/tests/test_repositories/test_torrent.py -q

# Run a single test
uv run python -m pytest src/tests/test_repositories/test_torrent.py::TestTorrentRepository::test_create_torrent_success -q

# Run unit tests (fast, no network)
uv run python -m pytest src/tests/test_repositories/ src/tests/test_domain/ src/tests/test_services/ -q

# Dev server (without Docker)
uv run uvicorn main:app --reload --port 7893 --app-dir src

# Lint
uv run ruff check src
```

### Database migrations (Alembic)

```bash
cd backend

# Show current revision
uv run alembic current

# Upgrade to latest
uv run alembic upgrade head

# Downgrade one step
uv run alembic downgrade -1

# Create new migration (after changing ORM models)
uv run alembic revision --autogenerate -m "describe the change"

# Stamp existing DB as baseline (manual recovery only)
uv run alembic stamp 0001_baseline

# Use alternate DB path (tests/scratch)
AB_ALEMBIC_DB_URL="sqlite+aiosqlite:////tmp/other.db" uv run alembic upgrade head
```

On first startup after upgrade, pre-Alembic DBs (with legacy schema, no `alembic_version` table) are auto-stamped to `0001_baseline` by `module.database.migrate.run_migrations()`. No manual intervention required.

### WebUI (Vue 3 + Vite 8)

Node 26 and pnpm 12 (`packageManager: pnpm@12.25.1`; Node 26 has no Corepack, install pnpm with `npm install -g pnpm@12.25.1`).

```bash
cd webui
pnpm install
pnpm dev          # dev server
pnpm build        # production build
pnpm test         # vitest
pnpm lint:fix     # oxlint + eslint
pnpm format       # prettier
```

### Docker development

```bash
make dev           # start dev environment (docker compose)
make down          # stop
make logs-backend  # follow backend logs
make clean         # stop + remove volumes
```

### Production image

The root `Dockerfile` has three stages: `webui-builder` (node:26-alpine, pnpm 12, `pnpm build`), `backend-builder` (python:3.14-slim-trixie with uv 0.13.10 pinned; `uv sync --locked --no-dev --no-install-project` from `pyproject.toml`, `uv.lock` and `.python-version` only, so a source change reuses the dependency layer; it declares no `VERSION` build arg because opencc's setup reads one) and `runtime` (python:3.14-slim-trixie with only tini, gosu and tzdata; the venv at `/app/.venv` on `PATH`, `backend/src`, `alembic`, `dist`; `ARG VERSION` is written to `module/__version__.py` last and `compileall` precompiles the code, which root owns and the app cannot write). `entrypoint.sh` maps `PUID`/`PGID` onto user `ab` and chowns only `/app/config`, `/app/data` and `/home/ab`. Keep `.dockerignore` excluding `node_modules`, `webui/dist`, `.venv` and `backend/src/tests`.

## Architecture

### Layered Backend (backend/src/)

```
API (api/v1/)  →  Services (services/)  →  Repositories (repositories/)  →  Domain Models (domain/models/)
                      ↓                         ↓
               Downloader (services/downloader/)  Database (database/engine.py)
```

- **Domain Models** (`domain/models/`): SQLAlchemy ORM models (Bangumi, Torrent, RSSItem, User). All inherit from `Base` + `TimestampMixin` + `VersionMixin`.
- **Repositories** (`repositories/`): Async data access, one per entity. Each takes `AsyncSession` in constructor.
- **Services** (`services/`): Business logic. Key services:
  - `rss_engine.py` — RSS feed parsing, torrent matching, filter logic
  - `collector.py` — Season subscription, bangumi creation, download orchestration
  - `renamer.py` — File rename to S01E01 format
  - `bangumi_rules.py` — Update, delete, disable and enable a saved bangumi, with the downloader moves and deletes that go with it; re-rename
  - `bangumi_download.py` — Re-download one torrent, activate a pending bangumi, backfill from its source feed
  - `rss_feeds.py` — Add a feed (and its bangumi), delete feeds with their files, preview a pending bangumi's torrents
  - `torrent_status.py` — Saved torrent rows joined with the downloader's live state (completion counts, per-bangumi and per-feed status)
  - `poster.py` — Poster fetch and refresh (`refresh_stale_posters`, `refresh_poster_of`)
  - `subscription.py` — Where a bangumi's episodes come from (`describe_source`) and stopping them (`unsubscribe_card`); Mikan subscribe/unsubscribe from the Mikan page
  - `mikan_account.py`, `mikan_catalog.py`, `mikan_poster.py` — The Mikan account panel, the Mikan page reads (catalog, search, details) and the poster proxy; see "Mikan account and subscriptions"
  - `downloader/` — Protocol-based abstraction. Factory creates qBittorrent or PikPak.
- **API** (`api/v1/`): FastAPI routers. Auth via OAuth2 form-data (username/password), JWT tokens. A route parses the request, calls one service function and maps its result to the response. Services return `ResponseModel` (the route sends it with `u_response`) or a small dataclass; they never import FastAPI. Keep the commit points inside the service where they are.
- **Scheduler** (`scheduler/engine.py`): a small asyncio scheduler (`AsyncScheduler`), one task per schedule on the app's loop. Three recurring jobs: `rss_refresh`, `rename` and `enrichment_retry` (`api/v1/program.py` `_add_all_schedules`). A schedule runs its job at once, then every N seconds; runs never overlap (missed grid points are skipped); `wake(id)` runs it now; `remove_schedule` lets a run in progress finish; `stop()` cancels and awaits every task.

### Database

SQLite via `aiosqlite` + SQLAlchemy async. Schema is managed by Alembic. On startup, `main.py` calls `module.database.migrate.run_migrations()`, which stamps pre-Alembic DBs to `0001_baseline` and then runs `alembic upgrade head`. See "Database migrations (Alembic)" above.

### Downloader Protocol

`services/downloader/interface.py` defines `DownloaderProtocol`. Implementations: `QBittorrentDownloader`, `PikPakDownloader`. `factory.py` creates a new instance per call. PikPak instances share one login through the module-level `_AccountAuth` in `pikpak/session.py` and the token file, so a new instance reuses the saved session.

The PikPak package `services/downloader/pikpak/` has one job per file. `session.py` holds the login, token file and `pikpak_retry_async`. `cloud_fs.py` (`CloudFs`) holds path lookup, listing and folder cleanup. `tasks.py` holds the offline task cache (`OfflineTasks`), `task_hash`, task states and the files each task resolves to. `adapter.py` (`PikPakDownloader`) implements the protocol by composing them.

pikpakapi's `path_to_id` strips every part of a path and, for a missing folder, returns its nearest existing parent. So `CloudFs` turns a path into a folder only through `folder_id` (it checks the whole path resolved), reads listings through `_children` (every page), and walks subfolders by ID. `folder_key` (`domain/value_objects.py`) is that naming rule (parts stripped, blank parts dropped); `TorrentRepository.path_shared_with_others` compares saved paths with it, so two paths PikPak reads as one folder share it, and so does a folder holding another torrent's saved folder. pikpakapi's `file_list` always lists complete entries only; a listing that decides a folder is empty uses `_children(..., every_phase=True)`, so a file or batch folder still downloading keeps it. Only a folder strictly below the base path (`folder_below`) is ever trashed.

Downloaders never read or write the database. Callers pass the save path of each torrent as `TrackedTorrent(hash, save_path)` (`domain/value_objects.py`), built by `TorrentRepository`:
- `TorrentRepository.tracked(rows)` from rows the caller already holds (renamer, torrent-status endpoints).
- `tracked_by_hashes(hashes)` when the caller only has hashes. It reads the row `get_by_hash` picks.
- `tracked_with_ownership(hashes)` for `torrents_delete` and `move_torrent`. It returns `OwnedTorrents(torrents, owns_folder)`. `await owns_folder(torrent)` is True only when the torrent belongs to a bangumi and no torrent outside `hashes` can have files in its folder, so PikPak may trash or move the whole folder. It queries when awaited, and PikPak awaits it right before it acts on a folder, so a torrent another subscription saves into the same Season folder meanwhile keeps the folder. Do not compute ownership before the downloader call.
- `deleted_with_ownership(hashes, tracked, series_id)` when the rows are already deleted (the recreate in `collector.subscribe`). Take `TorrentRepository.tracked(rows)` and the bangumi's `series_id` before the delete; without them PikPak cannot trash the files of a task that expired. The recreate locks the old and the new bangumi in one call and keeps every hash a new bangumi already recorded as downloaded (`get_hashes_downloaded_by`): a refresh may have submitted it for the new subscription in between.

`held_hashes(hashes)` says which of the given hashes the downloader already holds, in any state or category, and raises when it cannot tell. `submit(..., rollback=True)` asks it before adding, so `SubmitResult.added` lists only the hashes this call added (callers that never roll back skip the extra call and get `added=[]`); a rollback (`undo_submitted`, `tracked_for_rollback`) removes only those, never a task the user or an earlier run already had, and asks which of them another bangumi recorded, in the same queue turn as the delete, keeping those tasks (a season collect that fails goes through it too), and tracks them in the folder this call submitted them to (`{hash: save_path}`), not the folder a stored row names.

`move_torrent` returns the hashes it moved (None on failure). The caller records the new folder with `TorrentRepository.record_moved`. On None the bangumi update writes nothing and returns 502, so the same save names the new folder again and retries the move. PikPak `torrents_delete` matches tasks by hash across the whole account, so it skips a task whose file still exists outside the tracked folder of that hash (`_task_location`): the user, or another AutoBangumi on the same account, may hold the same torrent. A task it cannot locate is kept with its folder; a throttled or revoked-session lookup raises so the whole delete retries before anything is deleted (`_plan_delete`, the only retried part). After that (`_carry_out_delete`) nothing raises a PikPak error into a rerun: a rerun would find the tasks gone and take their folders for expired ones. When the batch task delete itself fails (PikPak may or may not have deleted them), the rest of the cleanup still runs and `torrents_delete` answers False, so the caller keeps its rows (`DownloaderRefused`) and the owner sees what is left. Each later call is retried a few times briefly where it failed (`retry_briefly`); then the folder is kept and logged. When none of a torrent's files is found to trash one by one (its task expired, or PikPak removed the files with the task), its whole save path is trashed with what is in it, only when `owns_folder` allows and it is below the base path: the user asked to delete this bangumi's files, and only its torrents can have files in a folder it owns. After a delete with files (only for a folder `owns_folder` allows) and after a move or a file move out of a folder, PikPak trashes the folder it emptied and then each parent left empty, through `CloudFs.remove_empty_folders`: it lists each folder right before it trashes it, and stops below `settings.downloader.path` (by `folder_key`), so the base path, the root and anything outside the base path stay. `move_torrent` cleans only a source folder it moved files out of, and only when `owns_folder` allows it for each torrent moved from it, asked after the move; a move only logs cleanup errors, because its files already moved and the caller must record that. `torrents_rename_file` takes the `TorrentInfo` from `torrents_info`. qBittorrent ignores `tracked`, because it knows its own paths.

### WebUI

Vue 3 + Vite 8 + UnoCSS. Pages in `webui/src/pages/`, API clients in `webui/src/api/`. i18n with `en.json`/`zh-CN.json`.

In production FastAPI serves the build (`module/api/static.py`, mounted by `create_app`). Responses of 1 KB or more are gzipped (`GZipMiddleware`; Starlette passes `text/event-stream`, the `/search` SSE stream, through uncompressed). `Cache-Control`: `/assets/*` and `/posters/*` are `public, max-age=31536000, immutable` (hashed or md5 file names), `/images/*` one day, `index.html` and `sw.js` `no-cache`. The SPA fallback reads the `dist` file list once at startup. `GET /posters/thumb/{name}` serves `data/posters/thumbs/{name}.webp` (at most 300 px wide, never enlarged, WebP q80), made on first request in a thread under a per-name lock and written through a temp file and `os.replace`; a poster Pillow cannot read falls back to the original; a name with a path part, `..` or NUL is 404. `save_image` makes the thumbnail right after it saves a poster (`module/utils/poster_thumbs.py`). The WebUI reads every feed's pending count in one call, `GET /api/v1/rss/pending-counts` (`{"counts": {"<rss_id>": n}}`, the rule of `/{rss_id}/pending-count`).

A bangumi card shows episodes, not torrents: `completed_count/episode_count`. An episode is a slot one of the bangumi's visible torrents has a file in, however many releases it holds (a retired v1, a held duplicate); a visible torrent in no slot (not renamed yet, a batch, a `path_override` rule) is an episode of its own. `GET /bangumi/get/all` returns `episode_count` (and `torrent_count`, the visible rows) from one `GROUP BY`; `GET /bangumi/completion-status` counts an episode downloaded when the torrent that stands for it is (the slot's active release, else the torrent itself; a slot with no active release is not), and asks the downloader only about those torrents.

## Key Patterns

### Filter Logic

Filters are **exclusion** patterns. Torrents matching the regex are **rejected**:
```python
if re.search(bangumi.filter, torrent.name):  # match = reject
```
Global filter applied at RSS fetch time. Per-bangumi filter applied at match time. Comma-separated, converted to `|` regex.
The rules live in `module/domain/filters.py` (`excludes_by_filter`, `matching_global_filters`); call them instead of inlining `re.search`. Global rules are matched one by one, so a torrent is globally filtered exactly when `matching_global_filters` is non-empty.

**Analysis ignores filters; download does not (by design).** `RSSAnalyser.link_to_data` only needs one torrent to identify the bangumi. It prefers single-episode torrents and falls back to an *unfiltered* fetch for batch-only feeds (e.g. one `[01-04 合集]` item). The new bangumi still copies the global filter (default contains `\d+-\d`, `合集`, `简`), so that batch torrent is parsed but **not downloaded**. This is intended: the user removes those rules from that bangumi's filter to download the batch. Do not "fix" this by skipping filters at download time.

### Bangumi types

One ORM row type and three wire shapes, with one conversion each way:
- ORM `domain/models/bangumi.py` `Bangumi`: title, season, year and poster live on its `Series`. Read them through the properties `title`, `season`, `year`, `poster` and `save_path` (`path_override`, else `<series.root_path>/Season N`). Every repository read loads `series` in the same SELECT (`_WITH_SERIES` = `joinedload(Bangumi.series, innerjoin=True)`, or `contains_eager` when the query already joins Series); the properties need it. Do not use `selectinload` for it: the second query can run after another request deleted the series, and the properties then raise.
- `models/bangumi.py` `BangumiRead`: one saved row as the API returns it. Build it only with `BangumiRead.from_row(row)`; never return an ORM row to a `response_model`.
- `BangumiCandidate`: a bangumi not in the database yet (parser and analyser output, search results, `/rss/subscribe` and `/rss/collect` bodies). It carries the flat fields (`official_title`, `season`, `poster_link`, `save_path`, ...) and shares its JSON shape with `BangumiRead`, because the WebUI reads both as one type and posts candidates back.
- `BangumiUpdate`: the PATCH `/bangumi/update/{id}` body. The route splits it into `BangumiPatch` (bangumi columns, `save_path` goes to `path_override`) and `SeriesPatch` (`canonical_title`, `season`, `year`, `poster_url`) from `repositories/bangumi.py`. `update_simple` / `update` write only the fields a patch was given.

`submit` (`services/download_submit.py`) takes the save path explicitly: `bangumi.save_path` for a row, the candidate's `save_path` or a generated path in `collect_season`.
Never await the downloader with a write pending: read, commit, `submit`, then a short write (`mark_submitted`) and commit. SQLite has one write lock, and a WebUI write that waits for it past `busy_timeout` fails with `database is locked`.
A loop of submits does this per item: read the row again, submit, write it and commit before the next submit (`_trigger_downloads` in `scheduler/jobs/rss_refresh.py`). Do not save all the writes for the end. Then the rest of the loop never sees what the WebUI changed meanwhile (disable, re-download, move), one failed write loses every row, and a second submit of the same hash finds no saved path. The write must only mark a row that is still downloadable and is the same row (id, hash and bangumi: SQLite reuses a deleted row's id), so it cannot overwrite such a change. A rollback expires every ORM object in the session, so copy the values the loop reads or read them again. A row whose `pikpak_cloud_path` names another folder than its bangumi's (a merge undo moved it back after a submit whose record write was lost) is not submitted blind: `_settle_other_folder` asks `held_hashes`, records that folder when the hash is held, and otherwise clears the folder in its own commit before the submit.
Every change waits in one queue: `concurrency/mutation.py` `mutation()`, one `asyncio.Lock` per event loop (the app and the scheduler run on one loop in one uvicorn worker). A change is anything that writes a bangumi rule, a series, a feed or its binding, a torrent row, a pending item or the merge history, or that adds, deletes, moves or renames a downloader task or file: every HTTP route, the scheduled refresh, the collector, merge and undo, enable and disable, subscribe and revive, unsubscribe and bury, the feed edit and the pending resolve. Its reads that decide, its write and its commit run in one `mutation()` turn; never check, leave and write later. Enter it through `serialized(session)`: it commits what the session read before it waits (no SQLite write may be pending while another change needs the write lock), and inside it every ORM SELECT refreshes the rows it returns (`populate_existing`, while nothing is pending), so a row loaded before the wait shows what is committed now. Network reads (an RSS feed, a Mikan page, the Mikan subscribe POST, the collector's search) run outside; inside, read again what they relied on and change nothing when it moved (answer 409 or report it). Downloader calls that add, delete, move or rename run inside: they are the change. `mutation()` is re-entrant within one asyncio task, so a service that holds it can call another that takes it; a task it spawns waits. A loop takes one turn per item (`_trigger_downloads`, the pipeline's `finalize`, the renamer per bangumi), so a WebUI change waits for at most the one submit in flight, never for a whole refresh (`tests/test_concurrency/test_queue_latency.py`: 20 feeds and 100 submits of 30 ms, the WebUI waited 25 ms at most). `install_mutation_guard()` (installed by `database/engine.py`) checks the rule: inside an HTTP request (`CheckedRequests` middleware in `main.py`) or a scheduled job (`checked_entry` in `scheduler/engine.py`), a flush or an ORM write of those tables outside `mutation()` raises `MutationOutsideLock` when `AB_STRICT_MUTATIONS` is set (the tests set it) and logs an error otherwise. Startup work before the scheduler (`episode_backfill`) runs outside it. Do not undo a submit after the fact instead: the downloader matches tasks by hash, so the undo also removes a task the user or another subscription added for that hash meanwhile.

A feed's in-memory lock in `concurrency/rss_lock.py` (`shared_rss_locks()`) is a reservation, not a guard for writes: `collector.subscribe` (a re-subscribe, which deletes and re-creates the feed's cards) holds it with `hold(rss_id)` to the end, and `RssPipeline.run_for_feed` and `drain_pending` (per row) `try_acquire` it and skip the feed or row while it is held, so a refresh never runs half of a recreate. Take it before `mutation()` and never wait for it inside (`try_acquire` is fine). The registry keeps a lock only while someone holds or waits for it (`KeyedLocks`, `concurrency/keyed_locks.py`), so no lock outlives its event loop. Nothing about a recreate is stored in the database (`last_status` is never `"Recreating"`), so a restart cannot leave a feed skipped. The other locks left are job dedupe (`rename_lock`, the refresh and enrichment locks: `try_acquire`) and the Mikan poster's per-file lock; the per-bangumi, per-hash, per-series and activation locks are gone, because the queue covers them.

A disabled rule (`deleted=True`) is a tombstone for the refresh: `finalize_resolved_item` skips an item when `BangumiRepository.has_disabled_for_series_and_subgroup` finds a disabled rule of its `(series_id, mikan_subgroup_id)`, instead of building a new enabled rule beside it. A hard-deleted rule leaves no row, so the refresh may build it again. Unsubscribing a Mikan aggregate card without keeping it (`bury_rule`) deletes its files and torrent rows but keeps the rule as a hidden tombstone (`deleted=True, active=False`, no new column): `get_listed`, the series list and every other list leave it out, and the same check stops the refresh from building it again from items MyBangumi still holds. A user's explicit subscribe always wins over a tombstone: `mikan_subscribe` (after Mikan accepted it), `add_feed` and `collector._insert_bangumi` call `bangumi_rules.revive_for_subscribe`, which turns the tombstone of the same series back into an enabled rule (same id and settings, its subgroup moved to the one subscribed when that subgroup has no rule) instead of creating a second card; only the scheduled refresh is stopped by a tombstone. It revives a disabled card the WebUI still lists before a hidden one (a merge undo can leave both), and a tombstone it moves to another subgroup leaves a hidden stop record (`deleted=True, active=False`) for the old subgroup, so that subgroup's items stay off. The pending-resolution resolve goes the same way (`pending_enrichment.resolve_with_mikan_url`): it reads the Mikan ids from the URL, then takes the card that already has that URL, an enabled card of the identity, a revived tombstone, and only then creates one. A merge undo refuses (409, `undo unavailable`) while another shown card, enabled or disabled, holds the loser's identity (`BangumiRepository.cards_of_identity`); the owner deletes or merges that card first. `enable_rule` refuses (409) the same way, so a buried card a stale page still offers cannot come back beside the show's card. Both check in the same queue turn as their write (`_enable_refused`, `_refuse_taken_show`), and so does `revive_for_subscribe` (it raises when called outside `mutation()`): a subscribe, unsubscribe, merge or undo of another request waits until the first one committed, and the first one wins (two sessions and two tasks in `test_wave3_round2.py` and `test_wave3_round3.py`). The resolve takes `expect_rss_id` and `expect_first_seen_at` (the queued row the owner looked at; the WebUI sends both) and answers 409 (`PendingChanged`) when another feed queued the same hash meanwhile. The `bangumi-lifecycle` model checks this (`DisabledShowStaysOff`, `UnsubscribedCardStaysHidden`, `ResubscribedShowComesBack`, `OneCardPerShow`).

### Mikan account and subscriptions

- The Mikan login (username, password, cookies, the MyBangumi URL) lives only in `data/mikan_session.enc` (`mikan/session_store.py`): Fernet with a key HKDF-derived from the JWT secret, mode 0600, written through a temp file and `os.replace`. Never put any of it in `Config`/`config.json` (`GET /config` returns it and Jellyfin mounts `ab-config`), the database or a log line. API answers show the MyBangumi token only as its last 4 characters (`mask_my_bangumi_url`, `token_tail`). `conf/log.py` `SecretMaskFilter` masks `token=`, `Password`, `.AspNetCore.*` cookies and `__RequestVerificationToken` on every handler, and `SecretMaskFormatter` masks the whole formatted line again, traceback included. A feed's `last_error` is masked before it is saved. `GET /rss` shows a MyBangumi URL and `last_error` masked; a PATCH that sends the masked URL back keeps the saved one, and any other masked URL answers 422. Every route that takes a feed URL back (`/rss/analysis`, `/rss/collect`, `/rss/subscribe`, ...) restores a masked one from the feed it names (`rss_feeds.restore_masked_urls`; 422 when no feed has it), and a recreate never answers the token (`mask_candidate_urls`, `mask_secrets`). The full URL stays in `rssitem.url` because the refresh needs it, so a backup of `data/` is as secret as `mikan_session.enc`. The JWT key file (`security/jwt.py`) is written 0600 and an older one is chmodded, because it derives the session key.
- `mikan/account_client.py` `MikanAccountClient` (one per process, `get_mikan_account()`; tests swap it with `set_mikan_account`) binds the login to the site's origin (scheme, host, port): once `settings.mikan.base_url` names another origin the state is `site_changed` and nothing (cookie, password, automatic login) goes to the new site until the user logs in there. A login needs HTTPS (loopback hosts aside: tests and the devstack). Redirects are followed only within the same site (`http://` to the same host is upgraded), a poster follows none, and every body is read streamed up to `MAX_PAGE_BYTES` / `MAX_POSTER_BYTES`. `_epoch` changes with every login and logout; a re-login, cookie refresh, verify result or learned MyBangumi URL is written back only while the epoch it started in is current, so a logout always wins and a request never repeats under another account. An explicit `login()` saves nothing when a logout or another login ended its epoch meanwhile (`mikan_login_required`), or when the site changed meanwhile (`mikan_site_changed`); every request of one login goes to the site it started on. Plain HTTP is allowed only for `localhost` and real loopback addresses (`ipaddress`), never for a name that merely starts with `127.`. `subscribe_bangumi` / `unsubscribe_bangumi` take the `epoch` the caller checked the account in and refuse to send under another one; the subscription service checks it again after Mikan answered and changes nothing local when the login changed (409 `local_changed`). It sends the saved cookies first; on a redirect to `/Account/Login` or a 401 it logs in again once under one `asyncio.Lock` and repeats the request once. A request, its re-login and its repeat all belong to the site the settings named when it began: its HTTP client is bound to that base (`_client(cookies, base)`), every URL is built from it, and every send checks the settings still name it (`_require_site`), so a site change during a re-login stops with `mikan_site_changed`, saves nothing and sends no cookie to the new site. Only Mikan refusing the credentials on the login POST (a 200 that shows the login form again) sets `auth_failed` (then nothing logs in again until the user does); a timeout, DNS failure, 5xx, Cloudflare 403/503 or a 200 without the login form never does. A subscribe or unsubscribe counts only when Mikan answers `{"success": true}` (the JSON value `true` under that exact key); anything else is `mikan_unexpected`. Its `generation` changes with every login, logout, cookie refresh and subscription change (after the POST finished, so a page read meanwhile is not cached under the new generation); `mikan_catalog` keys its page cache on it. Mikan serves public pages to a dead cookie too, only rendered logged out (`rendered_logged_out`: the header offers `#modal-login` or the login form and has no `id="logoutForm"`); `fetch_page` then logs in again once with the saved credentials and reads the page again, and returns the logged-out page when that login fails, so browsing keeps working. Measured on the real site (2026-12-01, a test account): a good login answers 302 to `/` with `.AspNetCore.Identity.Application` (about 150 days); a wrong password answers 200 with the login form; `/Home/SubscribeBangumi` and `/Home/UnsubscribeBangumi` take JSON without an anti-forgery token and answer `{"success":true}`, also for a show not subscribed; the MyBangumi token is on `/Home/MyBangumi` and `/` only while the account subscribes something (never on `/Account/Manage`), so `subscribe_bangumi` learns it after the first subscribe.
- Mikan errors reach the WebUI as `{status: false, error_code, msg_en, msg_zh}` (`services/mikan_errors.py`): `mikan_login_required`/`mikan_auth_failed`/`mikan_site_changed`/`mikan_account_mismatch`/`local_changed` are 409, `mikan_insecure_site` 422 and `mikan_unreachable`/`mikan_unexpected` 502. A subscription change Mikan did not answer or confirm (`remote_error(..., sent=True)`) says it may or may not have happened on Mikan and carries `remote_state: "unknown"`, which the WebUI words as such. Never answer 401 for a Mikan problem: the WebUI logs out of AutoBangumi on any 401.
- `unsubscribe_card` calls Mikan first, with no bangumi lock and no write pending, and changes nothing local when Mikan fails (Mikan answers success for a show it does not subscribe). It acts only for a card whose MyBangumi feed is the logged-in account's (`same_my_bangumi_account`, the same token; else 409 `mikan_account_mismatch`, also while the account's feed is not known), and `mikan_unsubscribe` only touches the cards of that account's feed (`bound_feed` never guesses), listing the rest as `skipped_bangumi_ids`. The local part runs in one queue turn after the feed is read again and still belongs to the account Mikan acted for (`_act_for_account`); a feed moved to another account meanwhile is left alone. `mikan_subscribe` picks the account's feed inside its queue turn, after Mikan answered, and detaches a revived card from another account's MyBangumi feed, so a feed an edit moved to another account meanwhile never feeds the card. After Mikan answered, the card is read again and must still be the same card (`CardIdentity`: id, creation time, series, subgroup, feed; SQLite reuses ids), else 409 `local_changed` and nothing local happens. A failure part way reports what is done and what is pending; no message claims nothing was removed. A merge loser answers 409 `merged_loser`; a disabled card with an enabled card of the same show answers 409 `enabled_duplicate` with that card's id. Only a `mikan_aggregate` source calls Mikan; a single or shared feed never does. `keep_bangumi=True` keeps the card and its files and stops it: the card loses its feed and is disabled (`BangumiRepository.stop_kept` / `stop_kept_many`, conditional on the version read), a tombstone the refresh respects, so another feed cannot keep downloading it; a feed goes through `RSSRepository.delete_keeping_bangumi`, never `cascade_delete`, which also deletes bangumi that match the feed only by `rss_link`. `keep_bangumi=False` uses `bury_rule` (aggregate, `expect=` the identity read before Mikan; 409 `card_changed` otherwise) / `delete_feed` (feeds) with files. A shared feed needs `confirm_shared_rss` and `confirmed_bangumi_keys`: each card of `shared_bangumis` carries a `key` (`CardIdentity.key`: id, creation time to the microsecond, series and subgroup, so a card that took a deleted card's id has another key), and in the delete's queue turn the feed's cards are read again and their keys must be exactly those, else 409 with the current `shared_bangumis` for the WebUI to ask again; the delete then removes only those cards (`delete_feed(..., only=)`, `RSSRepository.cascade_delete(..., only=)`) and detaches any card attached meanwhile. A downloader that answers a delete with False raises `DownloaderRefused` (`services/downloader/interface.py`), so no card, row or feed is removed for files that are still there.
- `GET /api/v1/mikan/poster?path=` fetches only `/images/Bangumi/<plain name>.(jpg|jpeg|png|webp|gif)` from `settings.mikan.base_url` and caches it under `data/posters/mikan/` (resolved path must stay inside). The route is behind the same `token` cookie as every other route, which `<img>` requests send. What it caches is public on purpose: `data/posters/` is the public `/posters` mount, and Mikan's posters are public images (`test_a_cached_mikan_poster_is_public_like_every_poster`).
- Mikan's HTML is parsed by `mikan/catalog_parser.py`, tested on pages trimmed from the real site (`tests/fixtures/mikan/`); `tests/fake_mikan.py` is an in-memory Mikan for the account, catalog and API tests.

### Episode versions

An official file name names an episode, never a release: v1, v2 and a silent repost of episode 6 all rename to `Title S01E06.*` (`generate_rename_path` drops `vN`; `episode_key_for_name` still reads legacy `S01E06v2` names as episode 6). Which release holds the name is the episode slot's job (`domain/models/episode_version.py`): `episode_slot` (one per series, season and `episode_key` such as `E06`, `SP01`, `MOVIE`) owns `active_member_id`, `pinned_member_id` and `lineage_member_id`; `slot_member` is one file of one torrent that fits the slot; `version_swap` is one switch and its step, at most one unfinished per slot (`uq_swap_inflight`).

The decisions are pure functions in `domain/episode_versions.py`: `decide` places a release in an empty slot, replaces the active one only with a newer release of its line (same group, shape, episode token and title, an explicit `vN` or a silent repost within 10% size, one candidate, not pinned) and otherwise holds it (`hold_reason`) without touching a file; `desired_member` names the member a slot should end with. A hold that looks like a misread episode (`multi_candidates`, `parse_disagree`, `token_mismatch`) never offers a file-removing action. `services/episode_backfill.py` fills the slots from renamed and conflicted torrents without the downloader; a newer release that already sat beside the active one is held as `pre_existing` for the owner to approve. An episode whose torrents are all conflicts gets no slot, so they stay in `GET /bangumi/rename-conflicts` for a retry. `main.py` runs it at startup after the migrations through `backfill_on_first_start`, only while no slot exists: later the renamer keeps the slots, and a rerun would add back a release the owner dismissed. Rules with `path_override` and batch torrents are not managed yet; `BangumiRead.custom_save_path` tells the WebUI which rules those are.

A switch is a `version_swap` run by `services/version_swap.py` (`VersionSwapService`), Download-Before-Delete: `requested -> fetching -> staged -> old_retired -> placed -> done`. The file in use is removed only in `staged`, by the downloader's `retire_file` (one file by its id, strictly below the base path, never a folder or a task; PikPak only through `CloudFs`); a release no longer in the Season folder is downloaded again into `<base>/.ab-staging/<slot_id>` with `stage_torrent` (a new task; never `add_torrents`, whose cleanup deletes same-hash tasks). Each step reads the cloud, commits, calls the downloader, then moves with `advance_swap` from the step it read, under the locks of every bangumi with a member in the slot (the caller holds the rename lock). A file belongs to a release only by evidence (`member_media`): it is the file AutoBangumi put under the official name for that member (`slot_member.cloud_file_id`, recorded by the renamer's `PLACE` and by a swap's `old_retired`, cleared when the file is retired), or the downloader says it is that torrent's download (`FileIdentity.owner_hash`, set by `list_folder`: the qBittorrent torrent, the PikPak offline task whose `file_id` it is, None once that task is gone). The swap takes the release's file from the Season folder only that way, and waits while it is not `complete` (still downloading, or downloading again after a qBittorrent recheck: its listed size is then only what the torrent announced). `staged` retires the file under the official name only when it is the replaced release's file and the release switched to is still there and complete (else `retire_refused` / `source_dead`, nothing removed); it records the retire action with the id, and a rerun uses the recorded action, never the current setting. With no release replaced (an assigned episode into an empty slot), any media file of any extension under the official name fails `name_taken`, and so does one that appears before `old_retired` places the file. A failure before `old_retired` only marks the swap `failed` and cleans what it staged; two failures can come after a file was retired and keep `retired_file_id`: `name_taken`, and `source_dead` when the release switched to vanished after it. PikPak still lists a file for a moment after it moved it to the recycle bin, so `old_retired` waits while only the retired file's id (`retired_file_id`) holds the name: it lists again after `RETIRED_SETTLE_DELAYS` (`sleep` is injected), then leaves the swap for the next run, and fails `name_taken` for it only past `RETIRED_SETTLE_TIMEOUT` after the retire (`deadline_at`). Any other file under the name, or one with no id, fails at once, and so does a `place_file` CONFLICT unless the listing right after it shows the retired file alone (a same-named folder or an entry with no id never lists). `source_dead` in `staged` keeps any `retired_file_id` it recorded: the listing cannot tell the old file still there from the retired one still listed. `old_retired` marks the torrent switched to renamed; `placed` retires the old release's subtitles (`<official>.<ext>` or `<official>.<lang>.<ext>` of the same episode only), commits `old_subtitles_retired`, and only then gives the new release's subtitles the official name (those named like its file before the switch, or its download), so a rerun never retires them. A swap fails `rule_disabled` before it removes anything when the rule of the release switched to or of the one it replaces is disabled. Only a `manual_assign` swap (the user assigned the episode) is not checked against the parser's reading of the file name; "use this one" (`conflict_resolve`) is. `reconcile_slots` starts a swap where `desired_member` differs from the active member, but never repeats one that failed or was cancelled, never for a disabled rule, never where the downloader cannot retire the way `replaced_file_action` asks, and never to a release no longer in the Season folder when it cannot stage (`DownloaderProtocol.capabilities`; the version center reads the same `can_stage` through `downloader_capabilities` for `can_switch`, switch, follow-latest and retry). Settings: `bangumi_manage.auto_upgrade_release`, `auto_upgrade_silent_repost`, `replaced_file_action` (`trash`/`delete`), `notify_version_conflict` (`version_policy`). The `version-swap` model checks it. The renamer plans each managed single-file torrent first (`services/episode_slots.py` `SlotPlanner`, one commit, file sizes read before it): an empty slot gets one `PLACE` per tick and its other new releases a `DEFER` (left as they are until the next tick compares them with the placed one), the active release is renamed as before, a `Replace` starts an `auto_upgrade` swap that the renamer never runs itself (its callers hold bangumi locks the swap takes; `rename_job` runs it right after the renamer, or the next tick does), a `Standby` leaves the file, a `Hold` (including P3 `parse_disagree`: torrent and file name read different episodes) renames nothing and marks the torrent CONFLICT. `rename_job` runs pending swaps, the renamer, `reconcile_slots` and the swaps again in one tick, converges lone legacy `S01E06v2` names once per process, and `wake_version_swaps()` runs them right after an API call. The WebUI reads and answers slots through `services/version_center.py` (routes at the end of `api/v1/bangumi.py`): a switch, follow-latest, retry or resolve writes only the intent (the pin, a requested swap) conditional on `slot_version` (409 when stale or a swap is in flight) and wakes the worker; a choice the hold's reason does not offer (`allowed_actions_for_hold_reason`) is 422. `keep_current` is the one choice that calls the downloader itself (`retire_member_file`, by id, under the slot's bangumi locks). `GET /bangumi/rename-conflicts` lists only conflicts with no slot member; held versions are in `GET /bangumi/version-conflicts`.

### TorrentState

The `state` field on Torrent has 10 enum values but only `EXCLUDED` is actively used. All normal torrents stay at `PENDING` (the default). Real-time download status comes from querying the downloader API directly via `downloader.torrents_info()`. **Any query returning user-visible torrents must filter `state != EXCLUDED`** — use `get_visible_by_bangumi()` or `get_visible_by_rss()` instead of `get_by_bangumi()` / `get_by_rss()`.

### Excluded Torrents

When users manually deselect torrents during RSS subscription, sentinel rows are inserted with `name=""`, `url=""`, `downloaded=True`, `state=EXCLUDED`. These prevent cronjob re-downloads via the `(hash, bangumi_id)` unique constraint. They must never appear in UI queries or enter the rename pipeline.

### Password hashing

bcrypt (`security/password.py`) is CPU-bound (about 180 ms at cost 12): call `verify_password`, `dummy_verify_password` and `hash_password` from async code only through `asyncio.to_thread`, or one login stalls every request. `_DUMMY_HASH` is a precomputed constant so importing the module spends no bcrypt round.

## Testing

- **Test isolation**: E2E tests use `_reset_database()` which disposes the engine and deletes the DB file per test.
- **Statement counts**: the home page reads (`/bangumi/get/all`, `/bangumi/completion-status`, `/rss/pending-counts`), the version center reads, the startup backfill and the Mikan page's local join are pinned to a fixed number of SQL statements (`test_api_contract/test_batched_counts.py`, `test_services/test_version_reads_query_count.py`, `test_services/test_mikan_catalog.py`). Read many rows with one `IN (...)` or `GROUP BY` query (`get_visible_units_by_bangumi_ids`, `visible_counts_by_bangumi`, `members_of_slots`, `get_by_ids`, ...), not one query per row.
- **RequestContent patching**: Must patch `RequestContent` in ALL consuming modules, not just the source module.
- **Patch where the name is looked up**: route bodies live in `services/`, so a test patches `module.services.<module>.BangumiRepository` / `.create_downloader`, not `module.api.v1.*`. A new module that calls `create_downloader` must also be added to the patch list in `tests/test_e2e/conftest.py`.
- **Fixtures**: `backend/src/tests/fixtures/` has sample RSS XML, config JSON, and HTML pages.
- **Auth in tests**: OAuth2 form-data: `POST /api/v1/auth/login` with `username=admin&password=adminadmin`.

## Configuration

Settings loaded from `config/config.json` (mounted volume in Docker). Key config paths:
- `downloader.type`: `"qbittorrent"` or `"pikpak"`
- `downloader.path`: Base save path for downloads
- `program.rss_time`: RSS refresh interval (seconds)
- `program.rename_time`: Rename check interval (seconds)

## Agent skills

### Issue tracker

Issues and specs are tracked locally as Markdown under `.scratch/` (not GitHub). See `docs/agents/issue-tracker.md`.

### Triage labels

The five default triage role labels, used as-is. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: root `GLOSSARY.md` and `docs/adr/`. See `docs/agents/domain.md`.

### Formal models

TLA+ models of the app's implicit state machines, one project skill each: `bangumi-lifecycle`, `rss-feed-recreate`, `torrent-download-locks`, `torrent-rename`, `mikan-resolution`, `pikpak-session`, `version-swap` (`.claude/skills/<name>/`). Each skill names the code it covers; when a change touches that code, follow the skill and run `scripts/formal/check.sh <name>` (or no argument for all, about a minute). Known findings are recorded as expected failures in each model's `.expected` file.
