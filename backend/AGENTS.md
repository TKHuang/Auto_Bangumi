# Backend

Paths are under `backend/src/module/` unless they start with `tests/` (`backend/src/tests/`) or `backend/`.

- A route parses the request, calls one service function and maps its result to the response. Keep the commit points inside the service.
- In a test, patch a name where it is looked up. Route bodies live in `services/`, so patch `module.services.<module>.BangumiRepository`, not `module.api.v1.*`.

## Migrations

After you change the ORM models, from `backend/`:

```bash
uv run alembic revision --autogenerate -m "describe the change"
AB_ALEMBIC_DB_URL="sqlite+aiosqlite:////tmp/other.db" uv run alembic upgrade head    # try it on another database
```

Keep only your change in the generated revision: on SQLite, autogenerate at head with no model change still emits about 200 `alter_column`, foreign-key and constraint operations.
