---
name: pikpak-session
description: "Model-check (TLA+) the PikPak login that every PikPakSession in the process shares (token refresh, adopting the saved token, revoked-session recovery, login cooldown). Use before and after changing a file in its model/covers.txt: a wrong order of logins logs production out or gets the account banned."
---

# PikPak login session (TLA+)

A wrong order of logins here logs production out or gets the account rate-limited, then banned for 24 h.

## Keeping the model true

- Each `async with _ACCOUNT.lock` block is one step, except a login, which awaits PikPak and is two (`EnsureValid` or `Recover` starts it, `LoginEnds` ends it). A new await inside the lock that matters needs its own step.
- Set the three switches to match the code in both `model/` and `model/chart/`.
- A rule that newly fails is a bug until shown otherwise: replay the path in a unit test with a fake pikpakapi client. Never replay it against the real account (the `verify` skill's login rules).

## Not covered

- More than two instances in one process, or more than one outside login.
- Exact times: a token is fresh or expiring.
- Two AutoBangumi processes on one token file: each has its own `_ACCOUNT`.
- rclone's separate session.
- Which API calls fail on an expired but not revoked token.
