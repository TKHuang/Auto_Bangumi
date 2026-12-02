# Backend

Paths are under `backend/src/module/` unless they start with `tests/` (`backend/src/tests/`) or `backend/`. The test and lint commands are in the root `AGENTS.md`.

## Layers

API (`api/v1/`) calls services (`services/`), services call repositories (`repositories/`), and repositories read and write the ORM models (`domain/models/`). Services also call the downloader (`services/downloader/`).

- A route parses the request, calls one service function and maps its result to the response. Services return `ResponseModel` (the route sends it with `u_response`) or a small dataclass. Services never import FastAPI. Keep the commit points inside the service.
- A repository serves one entity and takes an `AsyncSession` in its constructor.
- Auth is OAuth2 form data (username and password) with JWT tokens.
- The scheduler is `scheduler/engine.py`. `api/v1/program.py` `_add_all_schedules` adds the three jobs: `rss_refresh`, `rename` and `enrichment_retry`.
- The database is SQLite through `aiosqlite` and async SQLAlchemy. At startup `main.py` calls `database.migrate.run_migrations()`. It stamps a database from before Alembic as `0001_baseline` and then runs `alembic upgrade head`.

Services whose file name does not say what they hold:

- `bangumi_rules.py`: update, delete, disable and enable a saved bangumi, with the downloader moves and deletes that go with them; re-rename.
- `bangumi_download.py`: re-download one torrent, activate a pending bangumi, backfill from its source feed.
- `rss_feeds.py`: add a feed and its bangumi, delete feeds with their files, preview a pending bangumi's torrents.
- `torrent_status.py`: saved torrent rows joined with the downloader's live state.
- `collector.py`: season subscription, bangumi creation, download orchestration.
- `subscription.py`: where a bangumi's episodes come from (`describe_source`) and stopping them (`unsubscribe_card`); Mikan subscribe and unsubscribe from the Mikan page.
- `mikan_account.py`, `mikan_catalog.py`, `mikan_poster.py`: the Mikan account panel, the Mikan page reads (catalog, search, details) and the poster proxy (`docs/agents/mikan.md`).
- `shown.py`: the page versions a destructive request sends back (`docs/agents/stale-view.md`).

## Writes and the downloader

- Never await the downloader with a write pending. Read, commit, call the downloader, then make a short write and commit. SQLite has one write lock, and a WebUI write that waits for it past `busy_timeout` fails with `database is locked`.
- Downloaders never read or write the database. The caller passes each torrent's save path as a `TrackedTorrent` built by `TorrentRepository` (see `docs/agents/downloader.md`).
- Every change waits in one queue (`concurrency/mutation.py` `serialized`), and every downloader change holds the downloader lane. Read `docs/agents/locks.md` first.

## Torrents

- Of the 10 `TorrentState` values only `EXCLUDED` is used. Other rows stay `PENDING`; the download state comes from `downloader.torrents_info()`.
- A query that returns torrents the user sees must leave out `state == EXCLUDED`. Use `get_visible_by_bangumi()` or `get_visible_by_rss()`, not `get_by_bangumi()` or `get_by_rss()`.
- When the user deselects torrents during an RSS subscribe, sentinel rows are saved with `name=""`, `url=""`, `downloaded=True` and `state=EXCLUDED`. The `(hash, bangumi_id)` unique constraint then stops the refresh from downloading them. They never appear in UI queries and never enter the rename pipeline.

## Filters

A filter excludes: a torrent whose name matches it is rejected. The global filter applies when the RSS feed is fetched, a bangumi's filter when a torrent is matched. A filter is a comma-separated list that becomes one `|` regex. Call `domain/filters.py` (`excludes_by_filter`, `matching_global_filters`) instead of writing `re.search`. A torrent is globally filtered exactly when `matching_global_filters` returns something.

Analysis ignores filters and download does not, on purpose. `RSSAnalyser.link_to_data` needs only one torrent to identify the bangumi. It prefers single-episode torrents and, for a feed with only batches (such as one `[01-04 合集]` item), fetches the feed again without filters. The new bangumi still copies the global filter (by default `\d+-\d`, `合集`, `简`), so that batch is parsed but not downloaded. To download it, the user removes those rules from the bangumi's filter. Keep the filters at download time.

## Bangumi types

One ORM row type and three wire shapes, with one conversion each way:

- ORM `domain/models/bangumi.py` `Bangumi`. Title, season, year and poster live on its `Series`. Read them through the properties `title`, `season`, `year`, `poster` and `save_path` (`path_override`, else `<series.root_path>/Season N`). The properties need `series` loaded in the same SELECT: every repository read uses `_WITH_SERIES` (`joinedload(Bangumi.series, innerjoin=True)`), or `contains_eager` when the query already joins `Series`. Do not use `selectinload` for it. Its second query can run after another request deleted the series, and the properties then raise.
- `models/bangumi.py` `BangumiRead`: one saved row as the API returns it. Build it only with `BangumiRead.from_row(row)`. Never return an ORM row to a `response_model`.
- `BangumiCandidate`: a bangumi not in the database yet (parser and analyser output, search results, the `/rss/subscribe` and `/rss/collect` bodies). It has the flat fields (`official_title`, `season`, `poster_link`, `save_path`, and more) and the same JSON shape as `BangumiRead`, because the WebUI reads both as one type and posts candidates back.
- `BangumiUpdate`: the PATCH `/bangumi/update/{id}` body. The route splits it into `BangumiPatch` (bangumi columns; `save_path` goes to `path_override`) and `SeriesPatch` (`canonical_title`, `season`, `year`, `poster_url`) from `repositories/bangumi.py`. `update_simple` and `update` write only the fields a patch has.

`submit` (`services/download_submit.py`) takes the save path explicitly: `bangumi.save_path` for a row, and the candidate's `save_path` or a generated path in `collect_season`.

## Passwords

bcrypt (`security/password.py`) takes about 180 ms of CPU at cost 12. Call `verify_password`, `dummy_verify_password` and `hash_password` from async code only through `asyncio.to_thread`, or one login stalls every request.

## Migrations

```bash
cd backend
uv run alembic current
uv run alembic upgrade head
uv run alembic downgrade -1
uv run alembic revision --autogenerate -m "describe the change"    # after you change the ORM models
uv run alembic stamp 0001_baseline    # manual recovery only
AB_ALEMBIC_DB_URL="sqlite+aiosqlite:////tmp/other.db" uv run alembic upgrade head    # another database
```

## Writing tests

- The home page reads (`/bangumi/get/all`, `/bangumi/completion-status`, `/rss/pending-counts`), the version center reads, the startup backfill and the Mikan page's local join run a fixed number of SQL statements (`tests/test_api_contract/test_batched_counts.py`, `tests/test_services/test_version_reads_query_count.py`, `tests/test_services/test_mikan_catalog.py`). Read many rows with one `IN (...)` or `GROUP BY` query (`get_visible_units_by_bangumi_ids`, `visible_counts_by_bangumi`, `members_of_slots`, `get_by_ids`), not one query per row.
- Patch a name where it is looked up. Route bodies live in `services/`, so patch `module.services.<module>.BangumiRepository` or `.create_downloader`, not `module.api.v1.*`. Patch `RequestContent` in every module that imports it.
- A new module that calls `create_downloader` must also go into the patch list in `tests/test_e2e/conftest.py`.
