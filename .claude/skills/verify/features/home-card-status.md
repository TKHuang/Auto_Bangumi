# The homepage card's X/Y, offline

The card's `X/Y` is how the owner sees at a glance that PikPak failed or lost an episode, the moment the homepage opens, and sees a re-download at once (`docs/agents/card-status.md`). Proving it needs PikPak errors on demand and a scan that hangs or fails, so it is verified **offline**, on the legacy-fill harness: the real app, routes, scheduler and built WebUI on `FakeDrive`, with the general downloader answering the scan from the fixture. Do not run it against the dev stack.

Files in [`../offline/legacy-fill/`](../offline/legacy-fill/):

- `serve.py --card-status`: one card of three placed episodes (E01–E03, 3/3). The scheduler starts with the app's own schedules (`program._add_all_schedules`; every job but `cloud_status` idles), so the scan warms up at once. `/__verify/cloud/state/<n>/<state>` sets E<n>'s task state, `answer`, `hang` (until `release`) and `fail` set how the scan answers, and `scan` wakes `cloud_status` and waits for that run. `/__verify/cloud` shows the snapshot: each hash's state (`published`) and when the scan that saw it started (`seen_at`). `/__verify/cloud/finish/<n>` finishes E<n>'s live download; `/__verify/recover/0` then completes it. A re-download's wake sends through `FakeDrive`.
- `probe_card_status.py PORT OUT`: the HTTP cases.
- `probe_card_status_ui.sh`: the WebUI cases, one size and language per server (`VIEW=desktop|mobile`, `LANG_CODE=en|zh-CN`, `FULL=1` adds the open-page cases).

## Cases

| Case | Expected |
|---|---|
| Startup | The `cloud_status` run at startup publishes every done hash; `get/all` reads 3/3 |
| A scan hangs | `get/all` answers 3/3 within 300 ms and asks the downloader nothing (no call of any kind) |
| E02's task in error, scan | 2/3 |
| The next scan fails | Still 2/3: the snapshot and its start time are unchanged, `last_error` names the failure |
| Disable the card keeping its files, scan, enable | The scan asks the downloader nothing and keeps E02's error and its time; right after enable, `get/all` reads 2/3 with no downloader call |
| Download on E03 | 1/3 in the same read, no scan in between |
| E03's old task in error in a scan while E03 downloads again, then its new download completes | The scan does not read E03 (not done), so its old task's error is never published: still 1/3, then 2/3 |
| WebUI entry | The first frame shows `3/3`, green (`active`), and no spinner |
| WebUI colours | 2/3 yellow (`notify`), 0/3 grey (`inactive`) |
| WebUI Download in the Torrents window | The card behind the open window reads 1/3 at once |
| WebUI, page left open (`FULL=1`) | E03 completes in the background: the card reads 2/3 within a poll (60 s), every card in place. A poll while the rule window is open changes nothing; the next one after it closes catches up |

## Run

Isolate and copy the checkout as in [legacy-fill.md](legacy-fill.md) (loopback-only Seatbelt profile, a copy outside the checkout, a fresh working directory per server).

```bash
PYTHONPATH=<copy>/backend/src python serve.py 31700 --card-status
python probe_card_status.py 31700 card.jsonl                     # ALL CARD STATUS API CHECKS PASSED
PYTHONPATH=<copy>/backend/src python serve.py 31710 --card-status --ui <copy>/webui/dist
BROWSER=<confined agent-browser> ENDPOINT=http://127.0.0.1:31710 OUT=<dir> LANG_CODE=en VIEW=desktop FULL=1 sh probe_card_status_ui.sh
# ALL CARD STATUS UI CHECKS PASSED (desktop en); again with a fresh server for desktop zh-CN, mobile en (FULL=1) and mobile zh-CN
```

Close the rule and Torrents windows with their close buttons: in this run a second `Escape` did not close the rule window.
