# A pending rule disabled through the API is in no list

Status: resolved
Blocked by: 03 (same file)

Rule: `NoInvisibleRule` (bangumi-lifecycle).

Path: `_disable_rule` accepts a `pending_review` row and writes `deleted=True`. `get_listed` drops pending rows and `get_pending_review` drops deleted ones, so the rule is on no screen. The WebUI never offers disable on a pending rule; only a direct API call gets here.

## Decision for the owner

- **A (recommended): refuse.** `_disable_rule` / `_disable_rules` return 409 for a pending row ("activate or delete it instead"). Pending rules keep their own two exits.
- B: list it. `get_pending_review` also returns deleted pending rows. This needs a WebUI state for "pending and disabled", which no screen has.

## Change (A)

- [x] `_disable_rule`: 409 for `pending_review`. `_disable_rules`: skip pending ids and report them (match its current per-item reporting).

## Observable result

The API answers 409 instead of hiding the rule. No WebUI change.

## Verify

- [x] Regression test (fails before): disable a pending row through the service; assert 409 and that the row is still in `get_pending_review`.
- [x] Model: guard `Disable` on `~pending`; `NoInvisibleRule` -> `pass`.
- [x] `scripts/formal/check.sh` exit 0; full backend suite green.
- [x] Live: not needed (no WebUI path reaches it).

## Answer

Option A. `_disable_rule` answers 409 for a pending-review rule; `_disable_rules` skips it. Tests `TestDisablePendingRule` (single and batch) failed before and pass. Model: `Disable` requires `~pending`; `NoInvisibleRule` pass.
