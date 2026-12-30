# The version center's answers (legacy-fill, place, discard), offline

These answers (`docs/agents/episode-versions.md`) move files in PikPak, and the dev stack shares production's paid PikPak account. So they are verified **offline**: the real FastAPI app, routes, login, Alembic, SQLite and the built WebUI, with `FakeDrive` in place of PikPak. Do not run this against the dev stack.

Everything is in [`../offline/legacy-fill/`](../offline/legacy-fill/). The docstring of `serve.py` says what each flag seeds and what `/__verify/<action>/<n>` does; the probes hold the cases and their expected results.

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

Start each server in its own fresh, empty working directory that holds only `config/`. Start each one in the same shell command as its probe (a background server dies with the shell that started it). Wait for `fixture ready`. Use a fresh server for every probe.

```bash
PYTHONPATH=<copy>/backend/src python serve.py 31520              # API
PYTHONPATH=<copy>/backend/src python serve.py 31522 --qb         # qBittorrent: the ledger is off
python probe_api.py 31520 api.jsonl --qb 31522                   # ends "ALL API CHECKS PASSED"
PYTHONPATH=<copy>/backend/src python serve.py 31521 --ui <copy>/webui/dist
BROWSER=<confined agent-browser> ENDPOINT=http://127.0.0.1:31521 OUT=<dir> sh probe_ui.sh
```

The others run the same way, each ending with its own `ALL ... PASSED` line:

| `serve.py` flag | API probe | WebUI probe (server with `--ui`) |
|---|---|---|
| `--item25` | `probe_item25.py PORT OUT` | `item25_state.py PORT` first, then `probe_item25_ui.sh` |
| `--item27` | `probe_item27.py PORT OUT` | `probe_item27_ui.sh` |
| `--item31` | `probe_item31.py PORT OUT`, and again on a fresh server with `--gone 27` | `probe_item31_ui.sh` |
| `--unmatched` | none | `probe_unmatched_ui.sh` |
| `--removals` | none | `probe_removals_ui.sh`, and `probe_reject_ui.sh` on a fresh server |
| `--relocate` | none, see below | none, see below |

The confined browser is `agent-browser --session <fresh> --allowed-domains 127.0.0.1 --executable-path <Brave> --args ...` (Microsoft Edge, `/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge`, works the same; a path with spaces needs a wrapper script as `BROWSER`, since the probes split it on spaces) with `AGENT_BROWSER_SOCKET_DIR` in the scratch directory and no `--profile` (agent-browser refuses `--allowed-domains` with a profile; without one it starts a fresh profile). It needs local unix sockets (Brave binds its `SingletonSocket` under `/var/folders/.../T`): add `(allow network* (local unix-socket)) (allow network* (remote unix-socket))` and deny `/private/var/run/mDNSResponder`, pass `--args '--no-sandbox,--disable-background-networking'`, and restart the session's daemon (`<socket dir>/<session>.pid`) after a profile change, since it launches the browser. On mobile the tab bar scrolls sideways: scroll a tab into view before clicking it.

## A card edit that moves the files (no probe)

- `serve.py --relocate`: a `PATCH` of the card's season answers 202 and the card shows the move. With `/__verify/occupy-to/<n>` first, `/__verify/recover/0` stops the op `name_taken` under Needs you, with Retry and Move the files back.
- Without the flag, the same edit of the default fixture's card answers 422 `legacy_unbound`, and the popup names the old episodes with a button to the card's episode versions.

## Limits

- Known and not fixed: a video dropped into the Season folder just before the final move is neither overwritten nor deleted; both files stay and the op commits.
- Not covered offline: PikPak's real landing delay, a real `(1)` name, and Jellyfin's scan or a player's subtitle choice. A player that loads external subtitles by name would show an old `Show S01E0n.*.srt` beside the new video, which is why it blocks the fill.
