# 訂閱失敗補償會連被排除的 hash 一起刪

Status: ready-for-agent

來源：03 的獨立審查（gpt-6.2-astra）。`f207e6b3` 之前就有這個問題，03 沒有改變它。

`subscribe_season`（`services/collector.py:~415`）和 `subscribe_batch`（`~656`）在後續的狀態寫入失敗時，會用「資料庫裡 `downloaded=True` 的列」組出補償清單，然後呼叫 `torrents_delete(..., delete_files=True)`。被使用者排除的 sentinel 列也是 `downloaded=True`，所以會被算進清單，但它們從來沒有送進下載器。審查者的重現結果：只送出了 `b`，補償卻刪了 `['c', 'b']`，其中 `c` 是被排除的那一筆。如果同一個 hash 是另一部番劇共用的下載任務，那一部的檔案也會被刪掉。

建議：補償清單直接用 `BackfillResult` 帶回這次實際送出的 hash（`SubmitResult.submitted`），不要回頭查資料庫。06 合併 `subscribe_season` 和 `subscribe_batch` 時順便處理，並補回歸測試。

另一個同樣是既有的問題：重新下載一個尚未綁定的種子時，如果目標番劇已經有同一個 hash 的列，會先刪掉下載任務和檔案，然後在 commit 時因為 `(hash, bangumi_id)` 唯一鍵衝突而失敗（審查重現 `collision`，基準版行為相同）。

## Comments
