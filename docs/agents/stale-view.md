# Page versions and `stale_view`

Paths are under `backend/src/module/`. The rule and its reasons are in the docstrings of `services/shown.py` and `domain/models/versioning.py`.

- Every request that deletes, re-creates, collects or unsubscribes sends back what its page showed (`shown`, or the card's `version`), and so does a card edit that rebinds the card or moves its folder. The server checks it (`shown_check.require`) in the request's queue turn, before any downloader or Mikan call. A delete, a disable and a re-create change the rows in that same turn. An unsubscribe on Mikan writes the cards and their versions into its command in that turn, and compares them again in the later turn that changes them. The accepted exceptions are in `docs/agents/mikan.md` (I4, I7, I9, I10).
- A dialog that lists what a feed change touches reads `GET /rss/targets` with the same `change` (`delete` or `recreate`) as the request it sends.
- A page or dialog that sent a request refused as `stale_view` reads its data again or closes (`onStaleView` in `webui/src/utils/stale-view.ts`).
