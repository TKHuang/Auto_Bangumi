# Collections (packs) in the version center, offline

A pack (one torrent with videos of two or more episodes) is one card with its own answers (`docs/agents/episode-versions.md`, "Collections"). Its answers trash, move and re-download files in PikPak, and the dev stack shares production's paid PikPak account, so verify it **offline** with `FakeDrive`. Do not run it against the dev stack.

Isolation, the sandbox profile and the server command line are as in [legacy-fill.md](legacy-fill.md). The fixture is the same [`../offline/legacy-fill/serve.py`](../offline/legacy-fill/serve.py), with `--packs`:

| Mode | Seeds |
|---|---|
| `--packs incomplete` | twelve playing episodes (AVC 8-bit) and a pack (HEVC 10-bit) of which PikPak handed over one hash-named file the size of E07 (the real case) |
| `--packs complete` | the same, every file arrived; all twelve wait |
| `--packs gap` | `complete` without old E03 and E08, which the tidy fills |
| `--packs two` | two incomplete packs |
| `--packs lost` | `complete` with old E02's video gone from the Season folder (looked at: `no_file`) |
| `--packs lost-two` | two such packs |
| `--packs lost-incomplete` | `incomplete` with old E02's video gone and nobody having looked |

```bash
PYTHONPATH=<copy>/backend/src python serve.py 31801 --packs incomplete --ui <copy>/webui/dist
curl -X POST http://127.0.0.1:31801/__verify/pack-finish/partial   # the pack's live task ends with one file again ("full": all)
curl -X POST http://127.0.0.1:31801/__verify/recover/0             # one ledger pass
curl -X POST http://127.0.0.1:31801/__verify/refuse-send/0         # PikPak refuses the next send
curl -X POST http://127.0.0.1:31801/__verify/lose-record/7         # SQLite drops E07's new record with no error, until keep-records/0
curl -X POST http://127.0.0.1:31801/__verify/lose-shelf/7          # the same for its old video on the shelf; lose-end: only the end of the op; lose-back: the old video put back; lose-rename, lose-move: a sent mark on the way through prepared/
```

Log in as `admin` / `adminadmin`, open `#/version-center`. A first redownload is sent by the wake of the answer; no scheduler runs.

## Handles

`pack-<torrent_id>` (card), `pack-table`, `pack-episode-<key>`, `pack-tick-<key>`, `pack-trash`, `pack-recheck`, `pack-running`, `confirm-pack-table`, `confirm-bind`, `confirm-skip`, `confirm-lost`, `confirm-trashed`, `confirm-stays`, `stopped-packs`, `bulk-drop-packs`, `processing`, `unwanted-packs`, `unwanted-<torrent_id>`, and the version center's own `ledger-batch-bar`, `ledger-batch-apply`, `ledger-confirm`, `ledger-confirm-send`, `ledger-results`.

## Cases

Drive each in the WebUI at 1440×900 and 390×844, and look at the screenshot: nothing may scroll sideways, and no column may clip.

| Case | Expected |
|---|---|
| `incomplete`: Needs you | One card: "Episodes 1–12 pack: PikPak gave only 1 of 12 files"; whether the videos are still there was not checked, and no text promises that no episode is lost; keep-mine suggested, download again beside it, E07 "Arrived" (size guess). Diagnostics lists the hash file and the manifest. |
| Keep mine, drop this pack | The bar says `1 pack picked`; the confirmation names the trash of 1 file; the result says nothing changed for the 12 episodes and 1 file trashed; the card moves to Shelf, "Collections you dropped", with Download again. |
| Download again | Processing card "downloading again, nothing to do"; after `pack-finish/partial` and `recover/0` it is back under Needs you with the download history. If the first download was trashed, the trash checkbox counts 1 file (only what is in the inbox now) while the history shows each download's "1 of 12". |
| Download again, PikPak refuses (`refuse-send/0` first) | Needs you: "Episodes 1–12 pack: PikPak refused the download", "not sent again by itself"; the history says each try; `recover/0` sends nothing; Download again sends it. |
| Homepage | With the pack pending or stopped short the card reads `12/12`, not `12/13`. |
| `complete`: New | One card, no per-episode cards; every episode has a video and none is lost; keep-mine suggested, "Replace all 12". Tick E01, E07, E12: the card leads with those three and "9 files to the trash"; the bar says `1 pack picked` and `3 changed, 9 kept`; the confirmation lists each file it binds. After sending, the three old videos are `.versions/… - Previous.mkv`, switchable from the shelf, the three new ones play, and the other nine pack videos are in the trash. |
| `complete`, a record the database drops: `/__verify/lose-record/7`, tick E01, E07, E12 and replace; `recover/0`; then `keep-records/0` and Retry | E01 and E12 finish. The result names episode 7: the record was not saved, it is not finished, no video was lost, press Retry under Needs you. Its card (`op-write-lost`) says the same, the new video "in place, only not recorded yet", the old one safe in the holding folder, and offers only Retry. `/__verify/state`: op `needs_owner` `ledger_write_lost`, and `recover/0` adds no write. Retry: `committed`, the new video never moved again, the old one at `.versions/Show S01E07 - Previous.mkv`. |
| `complete`, the old video's place dropped: `lose-shelf/7`, then `lose-back/7` on a fresh server (the new video vanishes and the op rolls back); E01, E07, E12 replaced | The card never says the old video is in the holding folder: its row reads "in place (`.versions/`)", or "in place (official place in the Season folder)" and the episode plays. After `keep-records/0`, Retry ends `committed`, or `rolled_back`. |
| `complete`, a sent mark dropped on the way: `lose-rename/7`, or `lose-move/7`, with E01, E07, E12 replaced; `refuse-move/7` then `lose-move/7` with E07 alone (it rolls back). A fresh server each | `/__verify/state`: the old video (in the rollback, the new one) is in `ops/<op>/prepared/`. The card says that file's place cannot be confirmed and Retry reads it again, names no folder for it, and does not say the old video is in the holding folder; in the rollback the old video really is there and the card says so, and whether the episode plays is unknown. After `keep-records/0`, Retry ends `committed`, or `rolled_back`. |
| `complete`, only the end dropped: `lose-end/7`, the same replace | The hint beside Retry says every step is verified, only the closing record is added and no file is read or moved. Retry: `calls` of `/__verify/state` does not grow. |
| The collection's row in `torrents` of `/__verify/state`, in every case above that drops a record | `pending` while E07 is stopped, however many others finished; `done` with 3 after the retry, 2 after the rollback. |
| `gap`: New | "Filled episodes 3, 8 … Replace the other 10 too?"; E03 and E08 read "In use" and cannot be ticked. |
| `complete`: keep mine with the trash unticked; Shelf, Download again; `pack-finish/full`, `recover/0`; New: tick E01 only and replace | The card, the confirmation and the result all say the same 11 files and size; the confirmation says 12 files are left alone. `/__verify/state`: the first download's twelve files are still in their inbox folder, no write names a folder. |
| `gap`, then downloaded again: the card's Torrents list, Download on the pack; `pack-finish/full`, `recover/0`; New: tick E01 only and replace | The card's checkbox says 22 files before a tick, 11 once E01 is ticked and 22 again when it is unticked; with "Keep the other 10" picked it says 22 whatever is ticked, with "Replace the other 10 too" and no tick 2. With E01 ticked that button reads "Replace the 1 ticked". The confirmation says 11 files go and 10 stay, and the result says 11 went. `/__verify/state`: the second download's E03 and E08 are in the trash too, the first download's E03 and E08 still play in the Season folder and its other ten files are still in their inbox folder. New shows no card for E03 or E08. |
| `two`: Needs you | Two compact cards, each with its torrent's name and its trash checkbox outside the folded part, and one button that keeps mine for both and says some videos were not checked; the bar says `2 packs picked`. Untick one: its confirmation says 1 file stays, the other's says 1 file goes, and the drive shows just that. |
| `lost`: New | E02 "Not found" and no tick; no promise, no suggestion; the checkbox counts 11 files. Each answer (keep mine; tick E01 and replace; replace all 11) names E02 in the confirmation, leaves its file in the inbox and trashes 11, 10 and 0 files. The card goes; Shelf, E02, "Fill with this" puts it at `Show/Season 1/Show S01E02.mp4`. |
| `lost`, answered by a page from before this (all twelve `episodes` in one `pack_replace`) | The card stays: "Filled episodes 1, 3–12 from the pack; the video of episode 2 is not found", no trash checkbox, one button that keeps its file; then the Shelf as above. |
| `lost-two`: New | No button that keeps mine for both; each confirmation names E02, 11 files go of each. |
| `lost-incomplete`: Needs you, then look at the folder under Old videos | As `incomplete`; after the look E02 is not found and Download again is suggested. |

Covered by the tests, not by this drive: a stopped pack that got the file of a not-found episode, a pack that itself played before the ledger, a failed or unread trash, a folder that cannot be proven, an owner's file under the download's root (kept, `files_left`), a known file or task a list leaves out (`file_unlisted`, `task_unlisted`), a file that arrived after the page was read (kept), a counted file set aside or put to use in another tab (`not_trashed`), a drop that keeps the files while the task list cannot be read, two cuts and subtitles in the counts, a task still running, a `v2` inside a pack waiting on the card, a bind that fails for one episode (`backend/src/tests/test_ledger/test_pack_actions.py`, `webui/src/components/ledger/ledger-packs.test.ts`) and the `file-ledger` `model-pack/` rules.
