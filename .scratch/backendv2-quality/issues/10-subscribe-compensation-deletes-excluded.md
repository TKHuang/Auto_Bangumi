# 訂閱失敗補償會連被排除的 hash 一起刪

Status: resolved

來源：03 的獨立審查（gpt-6.2-astra）。`f207e6b3` 之前就有這個問題，03 沒有改變它。

`subscribe_season`（`services/collector.py:~415`）和 `subscribe_batch`（`~656`）在後續的狀態寫入失敗時，會用「資料庫裡 `downloaded=True` 的列」組出補償清單，然後呼叫 `torrents_delete(..., delete_files=True)`。被使用者排除的 sentinel 列也是 `downloaded=True`，所以會被算進清單，但它們從來沒有送進下載器。審查者的重現結果：只送出了 `b`，補償卻刪了 `['c', 'b']`，其中 `c` 是被排除的那一筆。如果同一個 hash 是另一部番劇共用的下載任務，那一部的檔案也會被刪掉。

建議：補償清單直接用 `BackfillResult` 帶回這次實際送出的 hash（`SubmitResult.submitted`），不要回頭查資料庫。06 合併 `subscribe_season` 和 `subscribe_batch` 時順便處理，並補回歸測試。

另一個同樣是既有的問題：重新下載一個尚未綁定的種子時，如果目標番劇已經有同一個 hash 的列，會先刪掉下載任務和檔案，然後在 commit 時因為 `(hash, bangumi_id)` 唯一鍵衝突而失敗（審查重現 `collision`，基準版行為相同）。

## Comments

## Answer

`3ee2cfd3`（`fix(subscribe)`）。`BackfillResult` 多了 `submitted: list[str]`，`download_bangumi` 把 `SubmitResult.submitted` 原樣帶回來。補償不再回頭查資料庫，改用新的 `_undo_submitted(session, downloader, submitted, owner_ids)`（`services/collector.py`）：

1. 先 `session.rollback()`。原本是先補償再 rollback，但交易失敗後讀取會被拒絕，`_tracked_for_rollback` 幾乎總是拿到 `[]`，資料夾也就清不掉。先 rollback 之後，讀取就能正常進行。
2. 用 `get_hashes_owned_elsewhere(submitted, owner_ids)` 拿掉其他番劇也擁有的 hash。`owner_ids` 是這次呼叫建立的番劇。sentinel 列本來就不在 `submitted` 裡。
3. 只對剩下的 hash 呼叫 `torrents_delete(..., delete_files=True)`。如果讀不到擁有者，就什麼都不刪，只記錯誤。寧可在下載器裡留下孤兒任務，也不冒險刪掉別人的檔案。

證據（`test_services/test_collector.py::TestSubscribeCompensation`，讓最後的 `set_status(..., "Success")` 失敗來觸發補償）：

- 紅燈（在 `616a9b5d` 上只加測試）：`3 failed`。單筆和批次都是 `assert [['c', 'b']] == [['b']]`，和審查者的重現結果一致；共用 hash 的案例是 `assert [['b', 'd']] == [['d']]`。
- 綠燈：修正後 `3 passed`，全套 `1704 passed, 2 skipped, 4 xfailed`。

沒有處理的部分：

- 「重新下載撞到唯一鍵」那個既有問題（`collision`）不在這次範圍內，仍然存在。
- 重建訂閱時，舊番劇的下載任務清單來自 `get_by_bangumi`，裡面包含舊的 sentinel 列，所以被排除的 hash 也會被 `torrents_delete`。如果那個 hash 是另一部番劇的任務，一樣會被刪掉。這和本 ticket 是同一類問題，但發生在刪除舊任務那一步，不在補償裡。
- 如果 `download_bangumi` 在送出之後、自己 commit 時失敗，它會直接 raise，`submitted` 帶不回來，所以這些送出的種子不會被補償。這個行為和基準版相同。
