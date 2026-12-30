# Mikan account and subscriptions

Paths are under `backend/src/module/`. The login and site rules are in the docstring of `mikan/account_client.py`; the subscribe and unsubscribe rules are in the one of `services/subscription.py`; the `mikan-intent` skill checks them.

## Subscribe and unsubscribe

- Never ask Mikan for a change before its `mikan_command` is committed (`subscription._ask`). Every check that can refuse runs in that turn, and again in the turn of the local half, which also deletes the command.
- An answer that is not Mikan's `{"success": true}` leaves the change unknown, not undone: the error says `remote_state: "unknown"` and the command stays. Say "nothing was changed" only when Mikan surely did nothing.
- `finish_commands` runs every minute and trusts only a page Mikan rendered for that login now (`MikanAccountClient.subscription_of`). Mikan's old state proves that Mikan never did it only `NEVER_DONE_AFTER` the send.
- What is open is in `open_commands` of `GET /mikan/account/status`; the WebUI shows it on the Mikan page, in the show's panel and on the card.
- Mikan and a card may still end up different where the rules themselves say so: the card or the login changed meanwhile, or Mikan did an older choice and never the newer one. The Mikan page marks such a show as out of sync.

## Secrets

- The Mikan login (username, password, cookies, the MyBangumi URL) lives only in `data/mikan_session.enc`. Never put any of it in `Config`/`config.json` (`GET /config` returns it and Jellyfin mounts `ab-config`), the database or a log line.
- Exception: the full MyBangumi URL stays in `rssitem.url`, because the refresh needs it. A backup of `data/` is therefore as secret as the login; it also holds the JWT key that decrypts it.
- The JWT key file stays mode 0600: the session key derives from it.
- API answers show the MyBangumi token only as its last 4 characters (`mask_my_bangumi_url`, `token_tail`).
- The `login_id` of a session (`mikan/session_store.py`) is also in `mikan_command.login_id`. It opens nothing on Mikan, but never put it in an answer or a log line.
- Every route that answers a feed, a candidate or an error text masks it (`mask_my_bangumi_url`, `mask_candidate_urls`, `mask_secrets`).
- A feed edit keeps the saved URL when the masked one is its own and answers 422 for any other.
- Mask a feed's `last_error` before you save it (`feed_error_text`).
- Every log handler gets both `SecretMaskFilter` and `secret_formatter` (`conf/log.py`); only the formatter masks tracebacks.

## What the real site does

Measured on 2026-12-01 with a test account; `mikan/account_client.py` notes the rest.

- A good login answers 302 to `/` with the cookie `.AspNetCore.Identity.Application`, valid for about 150 days.
- The MyBangumi token is never on `/Account/Manage`.

## Known gaps the owner accepted (not fixed)

Owner's decision of 2026-12-02: do not fix these. They need two tabs, millisecond timing or a tab kept open across an upgrade, on a one-person install.

- I1 (P1): a season collect can bind feed A's torrents to a card rebound to feed B between its version check and `look` (`services/collector.py` `collect_season`).
- I2 (P1): the unsubscribe dialog's source and its `shown` come from two reads, so a rebind in between lets the unsubscribe remove the new feed (`api/v1/bangumi.py` subscription GET, `subscription.unsubscribe_shown`).
- I3: closed. The local half of an unsubscribe checks the card's identity and version again (`subscription._as_the_owner_saw`).
- I4 (P1): an old RSS edit form restores the old URL: it sends the whole feed back, with no version (`webui/src/components/ab-add-rss.vue`, `PATCH /rss/update`).
- I6 (P1): cancelling a new feed's review deletes the feed with a card and rows the refresh added meanwhile; no files go (`webui/src/components/layout/ab-topbar.vue`, which reads `GET /rss/targets` right before the delete).
- I7 (P1): re-download names the torrent by id only; a tab open across the upgrade to 0017 can delete another episode's task (`POST /bangumi/torrent/download`).
- I8 (P2): a collect started before a series rename records the old folder (`collect_season` checks cards, not the series).
- I9 (P1): removing pending cards does not check their versions; a card another tab edited meanwhile goes with its torrent rows (`DELETE /rss/aggregate/pending/{rss_id}`, `rss_feeds.remove_pending`).
- I10 (P2): "reset all" shows no list of what it removes; it is global by name (`DELETE /bangumi/reset/all`).
