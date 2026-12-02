---
name: mikan-intent
description: Model-check (TLA+) the owner's subscribe and unsubscribe of one Mikan show from the WebUI against the login epoch, the order Mikan answers in, newer requests of the same show (intent versions) and a card replaced under another id. Use before and after changing services/subscription.py (_Intent, _one_show, _still_yours, _act_for_account, unsubscribe_card, mikan_subscribe, mikan_unsubscribe), services/mikan_account.py bind_rss, mikan/account_client.py epochs, or migration 0017 (ids never reused).
---

# Mikan subscribe and unsubscribe order (TLA+)

A WebUI request to subscribe or unsubscribe a Mikan show takes the login's epoch and a new intent version when it arrives (`subscription._Ticket`, `_Intent.new`), goes to Mikan, and then takes its local step in one queue turn: an unsubscribe buries the card and deletes its files (`_act_for_account`), a subscribe revives it (`mikan_subscribe`). The model checks every order of two requests, Mikan's answers, logins and logouts, and the card being replaced by another one.

## Rules

| Rule | Plain sentence | Harm when broken |
|---|---|---|
| `NoStaleDelete` | Files are deleted only for an unsubscribe Mikan still holds, under the login that sent it. | You subscribe again and Mikan has it, but the old unsubscribe's answer deletes the files anyway; or you logged out and an old request still deletes. |
| `NoWrongCardDeleted` | Files are deleted only of the card the request was about. | A card made after the old one was deleted takes its id; the old request deletes the new show's files. |
| `LastClickHonored` | Files never go for an unsubscribe the owner followed with a subscribe. | You click unsubscribe, then subscribe; the subscribe got the older intent version, so the unsubscribe counts as the latest and deletes the files. |

## Run

```sh
scripts/formal/check.sh mikan-intent
```

About 5 seconds. Each config has a `.expected` file. `MikanIntent.cfg` is the code now (every rule passes). The `Before*.cfg` configs turn one round-4 fix off and must fail the rule that fix protects:

| Config | Fix turned off | Fails |
|---|---|---|
| `BeforeTargetOrder.cfg` | `TargetSerialized`, `IntentVersion`: the requests of one show ran at once and an old answer still acted | `NoStaleDelete` (G3: late unsubscribe answer after a resubscribe) |
| `BeforeEpochRecheck.cfg` | `EpochRecheckInQueue`: the login was checked when Mikan answered, not in the queue turn | `NoStaleDelete` (G3: logout while the local step waited) |
| `BeforeIdsNeverReused.cfg` | `IdsReused = TRUE`: SQLite reused a deleted card's id (before migration 0017) | `NoWrongCardDeleted` (G1/G4/G5) |
| `BeforeArrivalOrder.cfg` | `IntentAtArrival = FALSE`: the intent version was handed out after the request's first await (round 5 takes it on the first line, `_arrived()`) | `LastClickHonored` (H3) |

`BeforeTargetOrder.cfg` also fails `LastClickHonored`: without intent versions an old unsubscribe acts after a later subscribe.

Read any result with `/statechart`: `model/MikanIntent.tla`, `model/chart/MikanIntent.cfg`, `model/view.mjs`.

## What the model covers

| Model action | Code |
|---|---|
| `Ask` | a WebUI request: `_arrived()` on its first line, `_Ticket.now(account)` and `_Intent.new(show, arrived)` before anything waits |
| `Take` | only with `IntentAtArrival = FALSE`: the version handed out after an await, the code before round 5 |
| `Send` | `async with _one_show(show)` (`TargetSerialized`), `intent.latest()` (`IntentVersion`), then `account.unsubscribe_bangumi` / `subscribe_bangumi(epoch=...)`, which refuses under another epoch |
| `Local` | `_act_for_account` / the `mikan_subscribe` queue turn: `_still_yours` (epoch: `EpochRecheckInQueue`; intent: `IntentVersion`), the card read again by id (`CardIdentity`) |
| `Logout` / `Login` | `MikanAccountClient.logout` / `login` change `_epoch` |
| `Replace` | the card is deleted and a pending resolve or subscribe makes another; with migration 0017 it gets a new id |

Sync commit: the round-4 commit that adds this skill; round 5 adds `IntentAtArrival` and `LastClickHonored`.

## Keeping the model true

- A request that waits, sends, then acts locally is three steps. If a new path sends a Mikan command, give it its own `_Intent` and `_one_show` turn and add it here.
- A rule that newly fails is a bug until shown otherwise: read the path with `/statechart`, then replay it as a test in `backend/src/tests/test_services/test_wave3_round4.py` (two sessions, separate tasks). Never weaken a rule.

## Not covered

One show, at most two requests, two epoch changes and one card replacement. Not modeled: the downloader lane and file moves (`torrent-download-locks`), tombstones and merges (`bangumi-lifecycle`), and Mikan failing to answer (`remote_error(sent=True)` keeps everything local).
