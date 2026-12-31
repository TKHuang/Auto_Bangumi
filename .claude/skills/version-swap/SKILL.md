---
name: version-swap
description: "Model-check (TLA+) one version swap of an episode slot, with a crash between any cloud change and the write that records it, a pinned slot and files that vanish or take the official name; and (model-keep) \"keep the current one\", which puts the other release away. Use before and after changing a file in either covers.txt."
---

# Version swap (TLA+)

Only qBittorrent runs swaps. It switches only to a release whose file is in the Season folder, and it deletes for good, so the recycle-bin path (`trash`) runs only against the tests' fake cloud today. The code as it is runs in `VersionSwap.cfg`; each other config turns off one rule by one constant and shows what it is for.

Past `requested` a swap locks its show, so `AlwaysEnds` says it can always go on or end; a new wait past `requested` needs its own end there. What the downloader cannot do at all is an answer, not a wait (`VersionSwap_unsupported.cfg`). `InUseIsThere` says an episode never calls a deleted file the one in use.

Whether the new file is there is what the disk shows: qBittorrent goes on listing one it lost as whole. `VersionSwap_torrentsword.cfg` is the code that believed it and deleted the last copy, `VersionSwap_unseen.cfg` what believing a qBittorrent that cannot list a folder would do, and `VersionSwap_nolastlook.cfg` the code that wrote in use without a look after the rename. A disk that is away is no such answer: every step waits for it, past its time limit too (`VersionSwap_diskaway.cfg` ended the swap). A new file another torrent may have written as well fails the swap while the old file is there (`same_file`; `VersionSwap_sharedfile.cfg` deleted the old one). A delete that got no answer may still land, and takes the file that has the name by then: the adapter waits it out before it gives the name again (`VersionSwap_latedelete.cfg` did not).

`model-keep/` (`KeepCurrent.tla`) is the owner's "keep the current one": the turn that puts the other release away and writes its delete, then the finisher. `OldKeep.cfg` is the code that deleted first, `Blind.cfg` the code that did not ask whether the file in use is there, `TorrentsWord.cfg` the code that asked its torrent and not the disk, `AwayIsGone.cfg` the code that sent a delete to a qBittorrent whose disk was away and forgot the file.

A switch nobody asked for is only a plan until the id of the old file is written: `VersionSwap_asked.cfg` is the code that looked at the pin alone, and deleted a file the owner was being asked about. `VersionSwap_unsaid.cfg` is the code that named the subtitles itself and wrote one it could not name to the log only.

## Keeping the model true

- A new step, or a new cloud call inside a step, needs its own action: one per cloud change and one per database write, so a crash can fall between them.
- A rule that newly fails is a bug until shown otherwise: replay the trace with `backend/src/tests/fake_cloud.py` and its `crash_on(n)` in `backend/src/tests/test_services/test_version_swap.py`.

## Not covered

- Several slots or swaps at once: `uq_swap_inflight` keeps one per slot.
- The retry of a failed swap: it is a new swap, which `StNotOwner` covers.
- How the settle moves and names the files after an edit (`torrent-rename`); here it is one step, `Settles`.
- A merge or undo during a swap: it is refused past `requested`, as an edit is.
- A release switched to whose torrent the owner took over: it counts as gone (`_held`, `test_whose_torrent.py`).
- A qBittorrent that does not answer: it ends no swap (`test_swap_ends.py`).
- What an episode uses after its card went with the files, and a card that comes back: `test_removal_identity.py`.
- Which files are a release's subtitles: those of its torrent (`test_swap_ends.py`). Here a release has some or none, and the owner has one or none. How the settle names them after a swap: `test_slot_decisions.py`; here it is one step, `SettleNames`.
- Which question stops which switch (`SlotView.auto_paused`, a hold on the release itself): here one question stops every automatic one. That an edit which makes two episodes one keeps a switch the owner asked for: `test_slot_decisions.py`.
- A setting turned off before a planned switch began: `test_slot_decisions.py`.
- A file in use that is gone from the disk before the swap retires it, or before another release is decided about, which then takes the episode without a swap: `test_lost_on_disk.py`. That the look at the new file is the adapter's last call before the delete is tested there too; here the two are one step, and nothing can close the moment between them.
- Which release's line an episode follows, which is what plans an automatic switch: `test_lost_on_disk.py`. Here B is planned or not.
- A delete of the owner's own, and how long the adapter waits for one to land: `test_lost_on_disk.py`, `test_qbittorrent_contract.py`.
- Covered by `test_version_swap.py` instead: a release gone from the Season folder before the swap starts, rows left `fetching` or `staged` outside the Season folder, a disabled rule of either release, and a file of another extension under the official name.
- Covered by `test_qbittorrent_single_files.py` instead: the delete-for-good branch of `retire_file`.
