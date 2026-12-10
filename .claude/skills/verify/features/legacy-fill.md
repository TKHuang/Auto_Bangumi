# The version center's answers (legacy-fill, place, discard), offline

The owner's `legacy-fill` (`docs/agents/episode-versions.md`) moves files in PikPak, and the dev stack shares production's paid PikPak account. So this feature is verified **offline**: the real FastAPI app, routes, login, middleware, Alembic, SQLite and the built WebUI, with `FakeDrive` in place of PikPak. Do not run it against the dev stack.

Files in [`../offline/legacy-fill/`](../offline/legacy-fill/):

- `serve.py`: the fixture server. E01–E11 each have an old version with no file ID and a TV and an uncensored cut waiting, each with an `.eng.srt`. E03 also has an old `Show S01E03.eng.srt` in the Season folder. E06's old video is still in place (the bound case). It fakes both downloader entry points: the ledger's drive and the general `create_downloader` that the cards' `cloud_status` scan calls. The real PikPak downloader and session constructors raise. `/__verify/<action>/<n>` controls the fake drive: `refuse-move`, `swap-seasons` (the Season folder renamed, another folder at its path), `occupy`, `subtitle`, `unreadable`, `late-occupy`, `refuse-folder` (the next `ensure_folder` refused: the op stays `planned`), `recover` (one scheduled ledger pass, `ledger_tick`) and `drop-scope/<op>` (the op's `season_scope` cleared, as the unreleased 9c184671 left a fill).
- `probe_api.py PORT OUT [--qb PORT]`: the HTTP cases. Each case checks the answer, the drive's write calls and the SQLite rows.
- `probe_ui.sh`: the WebUI cases at desktop (1440×950) and mobile (390×844) sizes, with `agent-browser`.
- Item 27 (`serve.py --item27` adds E13–E15, each a download whose official name a file the ledger does not know holds, so the tidy's PLACE stopped `name_taken` (prod ops 24–31); E16, whose ledger video's torrent was deleted while another group's release waited, the old file no longer in PikPak (prod slot 923); E17 and E18, an old version with no file, looked at, with one release waiting; E19, the same orphan as E16 whose waiting download brings a TV and an uncensored cut): `probe_item27.py PORT OUT` (the HTTP cases) and `probe_item27_ui.sh` (New and Needs you in English and Chinese, desktop 1440×900 and mobile 390×844).
- Hash-named single files (`serve.py --unmatched` adds E20 and E21, each a single-file download PikPak saved under its 40-character info-hash with no extension and left `inventorying` `unmatched_files` as prod left attempts 1014 and 1015: E20 an `.mp4` of the manifest's size, due for its next check; E21 one byte short with a long name, its checks stopped): `probe_unmatched_ui.sh` (Needs you in English and Chinese, desktop 1440×900 and mobile 390×844: the promised files beside what PikPak shows with sizes in bytes, no name overflowing its column, what to do and the stopped checks; then one ledger pass, `recover`, completes E20, places it as `Show S01E20.mp4` and it leaves Needs you, while E21 stays).
- Item 31 (`serve.py --item31` adds prod series 105 as an earlier build left it: one card of ten downloads, E22 placed, E23–E31 each held under its official name by a file the ledger did not know, each PLACE stopped `name_taken` and discarded by the owner with a build that never took the kept file, so the card reads 1/10): `probe_item31.py PORT OUT [--gone N]` (the HTTP cases; `--gone` deletes one kept file before the pass) and `probe_item31_ui.sh` (the card and its episode versions in English and Chinese, desktop 1440×900 and mobile 390×844).
- A card edit that moves the files (Wave 2 RELOCATE: `serve.py --relocate` seeds one card of four placed episodes, E01–E04 in `Show/Season 1`, and no scheduler): a `PATCH` of its season answers 202 and the card shows the move; `/__verify/occupy-to/<n>` puts a file the ledger does not know at `Show S02E<n>.mkv` and `/__verify/recover/0` runs one ledger pass, so the op stops `name_taken` under Needs you with Retry and Move the files back. Without the flag, the same edit of the default fixture's card answers 422 `legacy_unbound`, and the popup names the old episodes with a button to the card's episode versions.
- Item 25 (`serve.py --item25` adds E12 and two swaps from before the ledger on E06: `#1` failed and superseded by `#2`, `#3` failed holding a trashed file): `probe_item25.py PORT OUT` (the HTTP cases), `item25_state.py PORT` (puts the server in prod's state: E09 and E10 filled through a refused move and the owner's retry, each TV cut still waiting; E01 and E12 looked at) and `probe_item25_ui.sh` (New, Needs you and History in English and Chinese, desktop and mobile).

Every standard answer in the WebUI is a pick (Item 27): a button such as `pick-fill`, `pick-place`, `op-retry` or `op-discard` only toggles it into the batch bar, `ledger-batch-apply` opens one confirmation (`ledger-confirm`) and `ledger-confirm-send` sends all picks; each answer then shows in `ledger-results`. The probes drive that path for one pick and for many.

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
PYTHONPATH=<copy>/backend/src python serve.py 31523 --item25
python probe_item25.py 31523 item25.jsonl                        # ALL ITEM 25 API CHECKS PASSED
PYTHONPATH=<copy>/backend/src python serve.py 31525 --item25 --ui <copy>/webui/dist
python item25_state.py 31525                                    # item25 state ready
BROWSER=<confined agent-browser> ENDPOINT=http://127.0.0.1:31525 OUT=<dir> sh probe_item25_ui.sh   # ALL ITEM 25 UI CHECKS PASSED
PYTHONPATH=<copy>/backend/src python serve.py 31627 --item27
python probe_item27.py 31627 item27.jsonl                        # ALL ITEM 27 API CHECKS PASSED
PYTHONPATH=<copy>/backend/src python serve.py 31640 --item27 --ui <copy>/webui/dist
BROWSER=<confined agent-browser> ENDPOINT=http://127.0.0.1:31640 OUT=<dir> sh probe_item27_ui.sh   # ALL ITEM 27 UI CHECKS PASSED
PYTHONPATH=<copy>/backend/src python serve.py 31683 --item31
python probe_item31.py 31683 item31.jsonl                        # ALL ITEM 31 API CHECKS PASSED (10/10)
PYTHONPATH=<copy>/backend/src python serve.py 31684 --item31
python probe_item31.py 31684 item31-gone.jsonl --gone 27         # ALL ITEM 31 API CHECKS PASSED (9/10)
PYTHONPATH=<copy>/backend/src python serve.py 31690 --item31 --ui <copy>/webui/dist
BROWSER=<confined agent-browser> ENDPOINT=http://127.0.0.1:31690 OUT=<dir> sh probe_item31_ui.sh   # ALL ITEM 31 UI CHECKS PASSED
PYTHONPATH=<copy>/backend/src python serve.py 31660 --unmatched --ui <copy>/webui/dist
BROWSER=<confined agent-browser> ENDPOINT=http://127.0.0.1:31660 OUT=<dir> sh probe_unmatched_ui.sh   # ALL UNMATCHED UI CHECKS PASSED
```

The confined browser is `agent-browser --session <fresh> --allowed-domains 127.0.0.1 --executable-path <Brave> --args ...` (Microsoft Edge, `/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge`, works the same; a path with spaces needs a wrapper script as `BROWSER`, since the probes split it on spaces) with `AGENT_BROWSER_SOCKET_DIR` in the scratch directory and no `--profile` (agent-browser refuses `--allowed-domains` with a profile; without one it starts a fresh profile). It needs local unix sockets (Brave binds its `SingletonSocket` under `/var/folders/.../T`): add `(allow network* (local unix-socket)) (allow network* (remote unix-socket))` and deny `/private/var/run/mDNSResponder`, pass `--args '--no-sandbox,--disable-background-networking'`, and restart the session's daemon (`<socket dir>/<session>.pid`) after a profile change, since it launches the browser. On mobile the tab bar scrolls sideways: scroll a tab into view before clicking it.

## Cases

| Case | Expected |
|---|---|
| `get/all` | 200 with each enabled card's `completed_count`, and no `create_downloader` call: the card list never asks the downloader |
| E01 TV, E02 uncensored, E07 after a wait | The WebUI asks once in the batch confirmation ("Put … under the official name …"). 200 `done`. The fill op moves the picked file ID alone, and a `stat` of it follows its last move. It ends at `Season 1/Show S01E0n.mkv`, and the op keeps `season_scope`. Then a second op (`followups`: one `shelve`, no scope) puts the other cut in `Season 1/.versions/Show S01E0n - <label>.mkv`; both release subtitles stay in the inbox. The episode leaves New. The old member and its audit row stay. Filling again answers 422 `not_legacy`. |
| E03, an old subtitle of the official name | 422 `old_subtitle_present` naming the file, with no write. The subtitle stays at its path and is not in the ledger. The WebUI names it, says it is never moved or deleted, and disables "Fill with this". A fillable episode shows no Replace button. |
| E04, refused, renamed, then retried | 202 `write_refused`. After `swap-seasons`, the retry answers 202 `fill_season_changed` with no write: the video stays in `ops/<op>/prepared/`, the old record and the other cut stay, and the op card says why it paused. Once the folder is put back, the same-season retry answers 200 `done`. |
| E05, refused, then a `.mp4` already there | The retry answers 202 `name_taken` with no write, and the `.mp4` is untouched. |
| E07, unreadable | 202 `waiting` `listing_incomplete` with no write |
| E09, refused, then retried in the same season | 200 `done`. Only the picked video moves. |
| E10, planned, then unreadable, then renamed | The fill's first `ensure_folder` is refused (500, the op stays `planned` with no folder). While the Season folder cannot be listed in full, a recovery pass leaves it `planned` with no call to `ensure_folder` and no write. After `swap-seasons`, the pass stops it `needs_owner` `fill_season_changed` with no folder made, nothing written and the video in the inbox. Once the folder is put back, the retry makes `ops/<op>/prepared` once and answers 200 `done`. The WebUI says why it paused. |
| E11, refused, scope dropped, renamed | 202 `fill_scope_missing` on every retry, with no write: the video stays in `ops/<op>/prepared/` and nothing goes into the renamed folder. The WebUI says it stopped for good. |
| E06, a bound old video | The fill answers 422 `not_audited`. Bind, then Replace, as before: the old video goes to `.versions/` and the new one takes the official name. |
| E08 (known limit, not fixed) | A `.mp4` dropped just before the final move is neither overwritten nor deleted. Both files stay, and the op commits. |
| qBittorrent | 409 `ledger_disabled`, no write, no op |
| Item 25: Needs you, swaps | Needs you lists the waiting old episodes and swap `#3` only; `#1` is in History with `superseded_by` and no action, and its probe and restore answer `superseded` with no drive call. `dismiss` of `#3` writes only its row (no drive call; the retired file stays) and it leaves Needs you; a second dismiss answers 422 `nothing_to_dismiss`. |
| Item 25: E09 after a retried fill (prod's 令和 E01) | The TV cut waits with `extra_cut`; one `shelve` moves only it into `.versions/`, the official video stays, and the episode leaves New. The same shelve from the stale page answers 409 `version_conflict` with no write. |
| Item 25: E12 and E02 under Needs you | Keep current over both cuts: `kept` twice, no write, the episode leaves Needs you. Reject both: `done` twice, it leaves Needs you. |
| Item 25: WebUI | New marks each extra cut "Other cut" with a plain note and "Keep on .versions/"; "Shelve 2 extra cuts" sends both in one batch. Needs you shows each old episode's card with a plain note of what Fill, Reject and Keep current do, Fill done there shelves the other cut ("Filled. The other cuts of the same download went to .versions/."), and "Leave it" on swap `#3` asks once, then the card leaves. History shows `#1` "Settled". |
| Item 27: E13–E15 under Needs you | `/ledger/attention` lists each stopped PLACE with `actions` `["retry", "discard"]` and `name_taken` `Show S01E1n.mkv`. The card says a file of that name already exists in the season folder and nothing was overwritten or deleted; the PikPak IDs stay under Diagnostics. |
| Item 27: discard E13 and E14 in one Apply (`POST /ledger/answers`) | 200 `done` twice. Each PLACE op ends `rolled_back` and one REJECT op `committed` trashes the download; the files that hold the names stay at `Season 1/Show S01E1n.mkv`, never moved, renamed or trashed, and each is now the episode's official video (`active` with `torrent_id` null, Item 31); the release is under Rejected with `can_take_back`, and both leave Needs you. A second discard answers `refused`. A retry of E15 stops `name_taken` again with no write. |
| Item 27: E16, the orphan (prod slot 923) | `active` is null with one release waiting; Replace answers `no_official_video`, and the WebUI shows no Replace button, only "Place this" with a plain note. Place answers 200 `done` and the release lands at `Season 1/Show S01E16.mkv`. |
| Item 27: E19, two cuts of one download | Place this on the TV cut: the confirmation names `[B] Show - 19 [TV].mkv` under "Confirm 1 decision", the answer is `done`, the TV cut is at `Season 1/Show S01E19.mkv` and the uncensored cut on `Season 1/.versions/`. The tidy's uncensored-first pick never overrides the owner's. |
| Item 27: Fill all | `Fill 3 empty episodes` picks E17 and E18 (`fill`, one release each) and E16 (`place`); the bar reads `fill 2, place 1`, Apply asks once for all three, one send answers `done` three times, and they leave New. A `fill` sent without `fingerprint` is 422. |
| Item 31: series 105 as prod left it | E22 plays; E23–E31 have no official video though their files hold the names, nothing of them waits under Needs you, and `get/all` reads 1/10. |
| Item 31: one ledger pass (`/__verify/recover/0`) | Each kept file is read once by `stat` and none is written; each of E23–E31 plays its file (`active.torrent_id` null, `torrent_name` empty, the file `official` at `Season 1/Show S01E2n.mkv`), its download stays Rejected with `can_take_back`, and the card reads 10/10. With `--gone 27` that file is not taken (E27 keeps no official video) and the card reads 9/10. Two more passes read none of the kept files again. A take back of E23's download waits beside the kept file, which keeps playing. |
| Item 31: WebUI | The card reads 1/10 (yellow), then 10/10 (green) after the pass; its episode versions show each kept file "In use", tagged "Existing file" (原有文件) and named by its file, with no `undefined`, `#null` or empty tag. |
| Item 27: one pick or many | `op-retry` on one card puts `retry 1` in the same bar; `Keep existing files for 3 name conflicts` picks every discard, and one send answers all of them. The confirmation names each download, never the file that holds the name. |

Not covered offline: PikPak's real landing delay, a real `(1)` name, and Jellyfin's scan or a player's subtitle choice. A player that loads external subtitles by name would show an old `Show S01E0n.*.srt` beside the new video, which is why it blocks the fill.
