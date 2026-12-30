---
name: version-swap
description: "Model-check (TLA+) one version swap of an episode slot, from request to placed or failed, with a crash between any cloud change and the write that records it, a file still being checked, a pinned slot and files that vanish or take the official name. Use before and after changing a file in its model/covers.txt."
---

# Version swap (TLA+)

Only qBittorrent runs swaps. It switches only to a release whose file is in the Season folder, and it deletes for good, so the recycle-bin path (`trash`) runs only against the tests' fake cloud today. The code as it is runs in `VersionSwap.cfg`; the other configs replay an old bug by one constant.

## Keeping the model true

- A new step, or a new cloud call inside a step, needs its own action: one per cloud change and one per database write, so a crash can fall between them.
- A rule that newly fails is a bug until shown otherwise: replay the trace with `backend/src/tests/fake_cloud.py` and its `crash_on(n)` in `backend/src/tests/test_services/test_version_swap.py`.

## Not covered

- Several slots or swaps at once: `uq_swap_inflight` keeps one per slot.
- The retry of a failed swap: it is a new swap, which `StNotOwner` covers.
- A card edit that moves the show's files (`file-ledger`, `LedgerRelocate`).
- Covered by `test_version_swap.py` instead: subtitles, a release gone from the Season folder before the swap starts, rows left `fetching` or `staged` outside the Season folder, a disabled rule of either release, and a file of another extension under the official name.
- Covered by `test_qbittorrent_single_files.py` instead: the delete-for-good branch of `retire_file`.
