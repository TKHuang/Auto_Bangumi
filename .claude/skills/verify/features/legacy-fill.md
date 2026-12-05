# Fill an empty official place (legacy-fill), offline

The owner's `legacy-fill` (`docs/agents/episode-versions.md`) moves files in PikPak, and the dev stack shares production's paid PikPak account. So this feature is verified **offline**: the real FastAPI app, routes, login, middleware, Alembic, SQLite and the built WebUI, with `FakeDrive` in place of PikPak. Do not run it against the dev stack.

Files in [`../offline/legacy-fill/`](../offline/legacy-fill/):

- `serve.py`: the fixture server. E01–E11 each have an old version with no file ID and a TV and an uncensored cut waiting, each with an `.eng.srt`. E03 also has an old `Show S01E03.eng.srt` in the Season folder. E06's old video is still in place (the bound case). It fakes both downloader entry points: the ledger's drive and the general `create_downloader` that `/bangumi/completion-status` calls. The real PikPak downloader and session constructors raise. `/__verify/<action>/<n>` controls the fake drive: `refuse-move`, `swap-seasons` (the Season folder renamed, another folder at its path), `occupy`, `subtitle`, `unreadable`, `late-occupy`, `refuse-folder` (the next `ensure_folder` refused: the op stays `planned`), `recover` (one scheduled ledger pass, `ledger_tick`) and `drop-scope/<op>` (the op's `season_scope` cleared, as the unreleased 9c184671 left a fill).
- `probe_api.py PORT OUT [--qb PORT]`: the HTTP cases. Each case checks the answer, the drive's write calls and the SQLite rows.
- `probe_ui.sh`: the WebUI cases at desktop (1440×950) and mobile (390×844) sizes, with `agent-browser`.

## Isolation first

Run every server, probe, build and test inside a macOS Seatbelt profile that denies non-loopback network at the process level. Prove the profile before each run.

```scheme
(version 1)
(allow default)
(deny network*)
(allow network-bind (local ip "localhost:*"))
(allow network-inbound (local ip "localhost:*"))
(allow network-outbound (remote ip "localhost:*"))
(deny mach-lookup (global-name "com.apple.mDNSResponder") (global-name "com.apple.networkd")
    (global-name "com.apple.nsurlsessiond"))
(deny file-write* (subpath "<checkout>"))
(deny file-read* (subpath "/Users/tk/autobangumi") (subpath "<checkout>/dev-config")
    (subpath "<checkout>/backend/config") (subpath "<checkout>/backend/data")
    (subpath "/Users/tk/.ssh") (subpath "/Users/tk/.docker"))
```

Run commands as `sandbox-exec -f loopback.sb env -i HOME=<scratch>/home TMPDIR=<scratch>/tmp PATH="$PATH" AB_STRICT_MUTATIONS=1 UV_OFFLINE=1 ...`. Prove the profile with negative controls: TCP and UDP to `192.0.2.1` and `2001:db8::1` (documentation addresses routed off `lo0`) must fail in `connect()` with `EPERM`, and a Unix socket outside the profile must be refused. As positive controls, `127.0.0.1` and `::1` must connect. Do not use an outside service as a control. For the browser, add `(allow network-* (local|remote unix-socket (path-regex "^<scratch>/ipc/")))`, set `AGENT_BROWSER_SOCKET_DIR=<scratch>/ipc`, pass `--allowed-domains 127.0.0.1`, use a fresh profile, and deny reads of the real browser profiles.

Because the profile denies writes to the checkout, copy it to the scratch directory (`rsync`, without `.git`, `node_modules` or `backend/config`). Use the checkout's `backend/.venv/bin/python`, and clone `webui/node_modules` with `cp -cR`.

## Run

Start each server in its own fresh, empty working directory that holds only `config/`. Start each one in the same shell command as its probe (a background server dies with the shell that started it). Wait for `fixture ready`.

```bash
PYTHONPATH=<copy>/backend/src python serve.py 31520              # API
PYTHONPATH=<copy>/backend/src python serve.py 31522 --qb         # qBittorrent: the ledger is off
python probe_api.py 31520 api.jsonl --qb 31522                   # ALL API CHECKS PASSED
PYTHONPATH=<copy>/backend/src python serve.py 31521 --ui <copy>/webui/dist
BROWSER=<confined agent-browser> ENDPOINT=http://127.0.0.1:31521 OUT=<dir> sh probe_ui.sh   # ALL UI CHECKS PASSED
```

## Cases

| Case | Expected |
|---|---|
| `completion-status` | 200 through the fake general downloader (`create_downloader`, `get_hash_status_map`) |
| E01 TV, E02 uncensored, E07 after a wait | 200 `done`. Only the picked file ID is moved, and a `stat` of it follows the last move. It ends at `Season 1/Show S01E0n.mkv`, and the op keeps `season_scope`. The other cut and both release subtitles stay in the inbox. The old member and its audit row stay. Filling again answers 422 `not_legacy`. |
| E03, an old subtitle of the official name | 422 `old_subtitle_present` naming the file, with no write. The subtitle stays at its path and is not in the ledger. The WebUI names it, says it is never moved or deleted, and disables "Fill with this". |
| E04, refused, renamed, then retried | 202 `write_refused`. After `swap-seasons`, the retry answers 202 `fill_season_changed` with no write: the video stays in `ops/<op>/prepared/`, the old record and the other cut stay, and the op card says why it paused. Once the folder is put back, the same-season retry answers 200 `done`. |
| E05, refused, then a `.mp4` already there | The retry answers 202 `name_taken` with no write, and the `.mp4` is untouched. |
| E07, unreadable | 202 `waiting` `listing_incomplete` with no write |
| E09, refused, then retried in the same season | 200 `done`. Only the picked video moves. |
| E10, planned, then unreadable, then renamed | The fill's first `ensure_folder` is refused (500, the op stays `planned` with no folder). While the Season folder cannot be listed in full, a recovery pass leaves it `planned` with no call to `ensure_folder` and no write. After `swap-seasons`, the pass stops it `needs_owner` `fill_season_changed` with no folder made, nothing written and the video in the inbox. Once the folder is put back, the retry makes `ops/<op>/prepared` once and answers 200 `done`. The WebUI says why it paused. |
| E11, refused, scope dropped, renamed | 202 `fill_scope_missing` on every retry, with no write: the video stays in `ops/<op>/prepared/` and nothing goes into the renamed folder. The WebUI says it stopped for good. |
| E06, a bound old video | The fill answers 422 `not_audited`. Bind, then Replace, as before: the old video goes to `.versions/` and the new one takes the official name. |
| E08 (known limit, not fixed) | A `.mp4` dropped just before the final move is neither overwritten nor deleted. Both files stay, and the op commits. |
| qBittorrent | 409 `ledger_disabled`, no write, no op |

Not covered offline: PikPak's real landing delay, a real `(1)` name, and Jellyfin's scan or a player's subtitle choice. A player that loads external subtitles by name would show an old `Show S01E0n.*.srt` beside the new video, which is why it blocks the fill.
