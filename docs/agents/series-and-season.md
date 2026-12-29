# Series and season

Paths are under `backend/src/module/`.

- A series is one Mikan show page, which is one season or part of one: `第二季` and `第二季 后半部分` are two series.
- The card (`PATCH /api/v1/bangumi/update/{id}`, the WebUI's Edit Rule popup) is the one place a user edits a show. No page or route edits a series directly.
- Production has one card per series. Nothing sets `default_filter` or `default_offset`.
- `第2期`, `II-` and `R` in a Mikan title are deliberately not read as a season.
- Every path that creates a series passes the Mikan title (or the one the owner typed) unchanged to `gen_root_path`, so one show gets one folder name.
- Root paths stored before the full-width replacements (spaces instead, such as `乱马1 2 第三季`) are not rewritten.
- The offset is never guessed: it changes only when the owner types it.

With the file ledger, a card edit of title, season, year or offset is a RELOCATE op: `docs/agents/episode-versions.md` and the docstring of `services/relocate.py`.
