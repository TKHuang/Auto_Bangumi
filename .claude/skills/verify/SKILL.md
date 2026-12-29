---
name: verify
description: Drive the real AutoBangumi dev stack (Vue WebUI on :5173, FastAPI on :7893, PikPak downloader) the way a user does, and capture proof that a change works. Use after any backend or WebUI change that a user can see or that touches RSS, subscribe, download, rename, or delete; and when asked to "verify", "run the app", or "prove it works".
---

# Verify AutoBangumi in the real dev stack

The dev stack uses the user's **one paid PikPak account. Production uses the same account.** Three rules come before everything else:

1. **At most one PikPak login per run. Never retry a failed login.** Repeated failed logins ban the account for 24 h and break production. If the guard fires, or you see `PikPak login failed`, stop all work, do not relaunch, and tell the user.
2. **A successful dev login logs production out.** PikPak keeps one pikpakapi session per account, so borrow production's session (below) instead of logging in. Tell the user when you cannot borrow and a run would log in.
   - `preflight.sh` reads only the saved token. When production logged in after the last dev run, that token is already revoked: expect one login in dev, and one more in production when it restarts.
   - Too many logins get `Your operation is too frequent` (seen after about six in 90 minutes, dev and production together). Batch changes into as few runs as possible, at most two or three a day.
   - PikPak also keeps one rclone session per account. Any `rclone config create ... pikpak` with this account, even a scratch config, revokes Jellyfin's production mount at once. Test rclone with a copy of `/config/rclone/rclone.conf`, never with a new login.
3. **Downloads go only to `Bangumi-dev` and its inbox `Bangumi-dev-inbox`.** `preflight.sh` refuses any other. Never get around it.

### Zero-login runs: borrow production's session (default; standing approval)

The user gave standing approval to stop `ab` and copy its token without asking, and not to ask before a run. Two pikpakapi clients cannot share the account, but one session can move between them while only one runs. Never do a dev login when this works:

1. `docker stop ab` (production off for the whole run).
2. Back up both token files to the scratchpad: `/Users/tk/autobangumi/ab-config/pikpak_token.json` and `dev-config/backend/pikpak_token.json`.
3. `cp /Users/tk/autobangumi/ab-config/pikpak_token.json dev-config/backend/pikpak_token.json`, then Launch. A refresh of an expired access token is not a login.
4. After Cleanup, compare the two files with `shasum`. If dev refreshed the token, copy `dev-config/backend/pikpak_token.json` back over `ab-config/pikpak_token.json`: the old refresh token no longer works.
5. `docker start ab`; within 30 s `docker logs --since 1m ab` must show `Loaded valid PikPak token` and no `Performing full` or `invalid refresh token`.

If production still reports `invalid refresh token`, a build with the session-recovery fix logs in again by itself within 10 minutes. An older build needs `ab-config/pikpak_token.json` moved aside and `docker restart ab`, which the user must approve.

Apart from these steps, do not read or touch the `ab` container.

To look at folders in `Bangumi-dev` without AB, list them read-only inside the backend container with pikpakapi built from an `encoded_token` that holds the saved `access_token` and a fake `refresh_token`. pikpakapi refreshes on error code 16 and never logs in by itself, so a stale session then fails instead of rotating the real refresh token.

## Launch

Run every helper from the repo root; each script's header says what it does.

```bash
S=.claude/skills/verify/scripts
make dev                             # runs preflight.sh and starts guard.sh; never run uvicorn/vite/docker compose by hand
$S/wait-ready.sh
$S/doctor.sh                         # again whenever anything looks wrong
```

- If the guard ends while the stack is up (`doctor.sh` says so; its log is `dev-config/verify-evidence/guard.log`), run `make down` at once.
- A login failure leaves the stop marker `dev-config/verify-evidence/PIKPAK_LOGIN_FAILED`. Only the user deletes it. Do not delete it yourself.
- Do not edit backend code while the stack runs. uvicorn reloads on every change under `backend/src` (`git stash`/`pop` counts as two), and a reload has been followed by a revoked session and an extra login. Note the bug, stop the run, fix it with the stack down, relaunch.
- Do not use `GET /api/v1/check/downloader` as a health check. It calls PikPak auth.
- After editing `guard.sh` or `_common.sh`, run `guard-selftest.sh` with the stack down.

## Drive

Use the WebUI for user journeys and the API helper for setup, cleanup, and side-effect checks.

**WebUI — agent-browser**, in its own session so it does not touch the user's browser:

```bash
export AGENT_BROWSER_SESSION=ab-verify
agent-browser open "http://localhost:5173/#/login"      # hash history: every route is /#/...
agent-browser wait 'input[placeholder="username"]'
agent-browser fill 'input[placeholder="username"]' admin
agent-browser fill 'input[placeholder="password"]' adminadmin
agent-browser find role button click --name Login      # CSS :has-text() does not work here
agent-browser snapshot -i                               # refs for the next click
agent-browser screenshot "$RUN/NN-name.png"
```

- The top-bar "Add RSS" icon has no name: `agent-browser click '.i-icon-add-one'`.
- Text matches: `agent-browser find text "<substring>" click`.

**API and DB:** `$S/api.sh "$RUN" <METHOD> <path> [json]` logs every call to `$RUN/api.log`; `$S/db.sh "<sql>"` is read-only.

**Logs:** `docker logs --since 5m ab-backend-dev 2>&1 | grep -v health`.

`ERROR HTTP Error on attempt 1/3:` with an empty message is a timeout reading the account's whole offline task list, production's tasks included. The next `Refreshed offline task cache: N tasks` shows it recovered.

The feature map is in [`features/README.md`](features/README.md). Drive every entry point it lists for the feature you changed.

## Evidence

`RUN=$($S/new-run.sh <short-name>)`. Put everything for one run in `$RUN`: numbered screenshots, `api.log`, DB query output (`| tee "$RUN/db-*.txt"`), and the PikPak auth log lines (`| tee "$RUN/pikpak-auth.log"`).

Proof standards:

- Use the real user path: the WebUI, or the same API calls the WebUI makes. Do not call internal functions or set DB rows by hand.
- Capture the action and the result: a screenshot before and after, plus the API response.
- Check side effects, not only the screen: the log line and the DB rows the feature guide names. Keep `log.debug_enable: true` in `dev-config/backend/config_dev.json`; some of those lines are DEBUG.
- Record how many PikPak logins the run did (`Performing full PikPak authentication`). The answer must be 0 or 1.
- Keep PikPak usage small: every subscribe downloads real files into the user's paid storage. Keep one episode and exclude the rest (see `features/rss-subscribe.md`).

## Cleanup

1. Delete every bangumi and RSS the run created, through the API, after their downloads completed: a delete with files trashes only files the ledger recorded, and a download still running may have none recorded. A delete without the `shown` versions answers 409 `stale_view`.
   ```bash
   $S/api.sh "$RUN" GET    "/api/v1/bangumi/get/<id>"       # version
   $S/api.sh "$RUN" DELETE "/api/v1/bangumi/delete/<id>?file=true" '{"shown":{"cards":{"<id>":<version>}}}'
   $S/api.sh "$RUN" GET    "/api/v1/rss/targets?rss_id=<rss_id>&change=delete"   # shown
   $S/api.sh "$RUN" DELETE "/api/v1/rss/delete/<rss_id>" '{"shown":<shown>}'
   $S/db.sh "select (select count(*) from bangumi) b, (select count(*) from torrent) t, (select count(*) from rssitem) r"
   ```
   Check that only files this run created were trashed (`features/bangumi-delete.md`).
2. `$S/cleanup.sh`

Do not use `make clean`: it removes the WebUI node_modules volume. Do not delete `dev-config/` files. Apart from `ab` in the borrow steps, never stop containers by name except through `make`.
