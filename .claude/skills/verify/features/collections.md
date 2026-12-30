# Collections (packs) in the version center, offline

The rules are in `docs/agents/episode-versions.md`, "Collections". The answers trash, move and re-download files in PikPak, and the dev stack shares production's paid PikPak account, so verify them **offline** with `FakeDrive`. Do not run this against the dev stack.

Isolation and the server command line are as in [legacy-fill.md](legacy-fill.md), with `--packs <mode>`. The docstring of [`../offline/legacy-fill/serve.py`](../offline/legacy-fill/serve.py) lists the modes and the `/__verify` controls used below.

```bash
PYTHONPATH=<copy>/backend/src python serve.py 31801 --packs incomplete --ui <copy>/webui/dist
curl -X POST http://127.0.0.1:31801/__verify/pack-finish/partial
curl -X POST http://127.0.0.1:31801/__verify/recover/0             # one ledger pass; no scheduler runs
curl http://127.0.0.1:31801/__verify/state
```

Log in as `admin` / `adminadmin`, open `#/version-center`. No probe script exists: drive each case in the WebUI at 1440×900 and 390×844, and look at the screenshot. Nothing may scroll sideways, and no column may clip. In every case the card, the confirmation, the result and `/__verify/state` must agree on the number of files and which episodes change. Use a fresh server for each case.

| Mode | Drive | Check |
|---|---|---|
| `incomplete` | Needs you → keep mine, drop the pack → Shelf → Download again → `pack-finish/partial`, `recover/0` | One card, no promise that no episode is lost; 1 file trashed; the pack comes back under Needs you with its download history, and the trash counts only what is in the inbox now. The homepage card reads `12/12` throughout, never `12/13`. |
| `incomplete` | `refuse-send/0`, then Download again, `recover/0`, Download again | The refusal waits for the owner: `recover/0` sends nothing, the second Download sends it. |
| `complete` | New: tick E01, E07, E12 and replace | One card, none per episode. 9 files trashed; the three old videos are `.versions/… - Previous.mkv` and can be switched back from the Shelf. |
| `complete` | `lose-record/7`, the same replace, `recover/0`, `keep-records/0`, Retry | Only E07 stops, with only Retry offered; `recover/0` adds no write; after Retry it is `committed` and the new video was not moved again. |
| `complete` | The same with `lose-shelf/7`, `lose-back/7`, `lose-rename/7` or `lose-move/7`; and `refuse-move/7` then `lose-move/7` with E07 alone (it rolls back) | The card never names a place for a file that `/__verify/state` contradicts. Retry ends `committed`, or `rolled_back`. |
| `complete` | The same with `lose-end/7` | Retry adds no entry to `calls` of `/__verify/state`. |
| every `lose-*` | `torrents` of `/__verify/state` | The pack is `pending` while E07 is stopped; `done` with 3 after the retry, 2 after a rollback. |
| `complete` | Keep mine with the trash unticked; Shelf, Download again; `pack-finish/full`, `recover/0`; tick E01 and replace | 11 files go, 12 are left alone: the first download's files are still in their inbox folder. |
| `gap` | New | E03 and E08, which the pack filled, are in use and cannot be ticked. |
| `gap` | The homepage card's Torrents list → Download on the pack; `pack-finish/full`, `recover/0`; tick E01 and replace | The count follows the ticks (22, 11 with E01, 22 again). The second download's E03 and E08 go to the trash too; the first download's still play. |
| `two` | Needs you: the one button that keeps mine for both; untick one pack's trash | Each confirmation says its own count, and the drive shows just that. |
| `lost` | On a fresh server each: keep mine; replace E01; replace all | E02 "Not found", with no tick, promise or suggestion. Its file stays in the inbox while 11, 10 and 0 are trashed; then Shelf → E02 → "Fill with this" places it. |
| `lost` | One `pack_replace` that names all twelve `episodes`, as an old page sends | The card stays for E02 with one button that keeps its file; then the Shelf as above. |
| `lost-two` | New | No button that keeps mine for both. |
| `held` | Look at the folder under Old videos, then Needs you → keep mine, drop the pack → Shelf | The file of E07 is under "Left in the inbox" with its size, folder, episode and "May be the only copy". It is still there after Shelf → Download again. "Move to trash" warns; then `/__verify/state` has one `trash` of that file under `writes` and its `purge` op `committed`, and the file leaves the list. |
| `held` | The same look and drop, then delete the 12/12 card on the homepage and keep its files; Shelf | The delete answers 200. The file is still listed, under the release's name and without "May be the only copy" (no episode is left to tell it by), and "Move to trash" takes it. |
| `incomplete` | Needs you → keep mine with the trash unticked → Shelf | Every file that stays is under "Left in the inbox"; "Move all … to the trash" takes them all, and the section goes. |
| `lost-incomplete` | Needs you, then look at the folder under Old videos | As `incomplete`; after the look E02 is not found and Download again is suggested. |
