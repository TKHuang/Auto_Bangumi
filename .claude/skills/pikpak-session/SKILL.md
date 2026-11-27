---
name: pikpak-session
description: Model-check (TLA+) the PikPak login shared by every PikPakSession in the process (token refresh, adopting the saved token, revoked-session recovery, login cooldown) against PikPak keeping one pikpakapi session per account. Use before and after changing services/downloader/pikpak/session.py (ensure_valid_token, recover_revoked_session, _login_locked, _adopt_saved_session, pikpak_retry_async, retry_briefly) or how services/downloader/factory.py creates PikPak downloaders.
---

# PikPak login session (TLA+)

PikPak keeps one pikpakapi session per account: each login revokes the one before it (see the `verify` skill, rule 2). `factory.py` creates a new PikPak downloader per call, so several sessions in one process share one login through `_ACCOUNT` and the token file. A wrong order of logins here logs production out or gets the account rate-limited.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `OneLoginAtATime` | At most one login to PikPak is in flight in the process. | The second login revokes the first; calls fail with `invalid refresh token`. |
| `LoginOnlyReplacesRevoked` | AutoBangumi logs in only to replace a session PikPak revoked, never to replace a live session one of its own instances saved. | Extra logins log production out and lead to `Your operation is too frequent` and a 24 h ban. |

## Run

```sh
scripts/formal/check.sh pikpak-session
```

About 3 seconds. Exit 0 means every rule ended as `model/PikPakSession.expected` says (both rules hold today). Read every result with the `/statechart` skill: give it `model/PikPakSession.tla`, `model/chart/PikPakSession.cfg` (one instance, small enough to draw) and `model/view.mjs`.

## What the model covers

| Model action | Code (`services/downloader/pikpak/session.py`) |
|---|---|
| `StartCall`, `Call`, `Retry` | a call decorated by `pikpak_retry_async` (one recovery, then retry) |
| `EnsureValid` (`UseAccountLock`, `EnsureAdoptsSaved`) | `ensure_valid_token`: fresh -> skip; under `_ACCOUNT.lock` `_adopt_saved_session`, `refresh_access_token`, else `_login_locked` |
| `Recover` (`RecoverAdoptsSaved`) | `recover_revoked_session`: adopt, else `RECOVERY_LOGIN_MIN_INTERVAL`, else login |
| `LoginEnds` | `_login_locked`: `client.login` + `_save_token`; failure sets `LOGIN_COOLDOWN_SECONDS` |
| `TokenExpires`, `Tick` | time: the 7200 s token, the 600 s and 120 s windows |
| `ExternalLogin` | another client with the same account (production, the dev stack) |

Sync commit: `a7a0c3767aa137121c224aaa9f07241fb0c3dde4` (2026-11-27).

## Does my change touch this?

```sh
git diff --stat a7a0c3767aa137121c224aaa9f07241fb0c3dde4 -- \
  backend/src/module/services/downloader/pikpak/session.py \
  backend/src/module/services/downloader/factory.py
```

## Keeping the model true

- Each `async with _ACCOUNT.lock` block is one step, except a login, which awaits PikPak and is two (`EnsureValid` or `Recover` starts it, `LoginEnds` ends it). A new await inside the lock that matters needs its own step.
- The three constants mirror the lock and the two `_adopt_saved_session` calls. Set them to match the code in both configs.
- A rule that newly fails is a bug until shown otherwise: read the path with `/statechart`, then replay it in a unit test with a fake pikpakapi client. Never replay it against the real account: see the `verify` skill's login rules.
- After you confirm the model describes the code at a new commit, write that commit as the sync commit above.

## Not covered

Two instances in one process; at most one outside login; tokens are fresh or expiring, without exact times. Not modeled: two AutoBangumi processes on one token file (each has its own `_ACCOUNT`), rclone's separate session, and which API calls fail on an expired but not revoked token.
