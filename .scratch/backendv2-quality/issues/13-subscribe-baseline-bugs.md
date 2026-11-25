# 訂閱流程裡基準版就有的使用者可見問題

Status: ready-for-agent
Blocked by: 07

來源：03 審查（review_step03）、06 審查（review_step06）、06a 作者回報。以下在重構前後兩版都能重現，不是這次重構造成的。

1. **重建訂閱並勾選刪檔，會刪到別的番劇還在用的任務。** 舊訂閱的被排除 hash 也在刪除清單裡。`collector.py:~433`。06 審查輸出 `old excluded shared [['c']] {'delete_files': True}`。修法同 issue 10/12：排除 EXCLUDED，並用 `get_hashes_owned_elsewhere` 去掉其他番劇擁有的 hash。
2. **下載器接受後，資料庫寫入失敗不補償。** 單筆訂閱報錯，任務留在下載器。`rss_engine.py:~273`，輸出 `after submit 1 compensated []`。
3. **批次訂閱遇到下載例外仍回報全部成功。** `collector.py:~505`，輸出 `200 Successfully subscribed 1 bangumi.`。
4. **批次待審標題配錯。** 待審 API 回傳的 `title_raw` 都是空字串（`models/bangumi.py:59` 序列化），WebUI 用 `title_raw` 配對（`ab-rss-recreate.vue:~286`），顯示 `Parsed B` 而非儲存的 `Stored B`。
5. **重新下載撞 `(hash, bangumi_id)` 唯一鍵**：目標番劇已有同 hash 時，先刪掉下載任務和檔案再因 IntegrityError 中止（03 審查 `collision`，`api/v1/bangumi.py:~602`）。

重現：06 審查的後端測試是 `/tmp/auto-step06-review.2PxqqT/backend_checks.py`（副本在 `ba54d834/backend/src/tests/test_services/test_review06.py`，`pytest -s -k test_review_...`），WebUI 是 `ba54d834/webui/src/components/check-step06.test.ts`。03 審查在 `/tmp/ab-review03.lqTICJ/probe.py`。

每一項先寫失敗的回歸測試再修。

## Comments
- 2026-11-25 recheck：6. **新預覽還沒回來就按訂閱，會送出舊選擇配新規則**（`ab-rss-recreate.vue:~395`，`edge-submit-pending` 兩版都送出 `h-ep`）。
- 2026-11-25 review_step07（兩版相同）：
  7. **只 PATCH `{"filter":"1080"}` 會把標題改成 `official_title` 預設值、`rss_id` 變 null**（`models/bangumi.py:94` 欄位預設值被當成「有給」）。
  8. **編輯時 `year="2023年"` 先搬檔再回 500**（`api/v1/bangumi.py:212` 搬檔在 `:241` 年份轉換之前）。
  9. **`/rss/collect` 用 WebUI 格式送出時，新種子 `bangumi_id=NULL`、`eps_collect` 不變**（`webui/src/api/download.ts:53` 拿掉 id）。
  10. **稽核工具 `--execute` 呼叫 `create_downloader()` 參數數量錯誤，TypeError**（`backend/scripts/audit_source_backfill.py:138`）。
  重現：`/tmp/ab-step07-review-3y553A/flow.sh`、`integrity.sh`。
- 2026-11-25 recheck_4d2b76ef（兩版相同）：
  11. **初次開啟重建視窗會發兩個相同預覽**（直接呼叫 + filter watcher 在清單初始化時也觸發）。第二個較晚回來時會蓋掉使用者在第一份預覽上的保留／排除。根治方式是讓 watcher 只回應使用者改 filter，但會少掉一次「意外的重試」，需要一起決定。
  12. **編輯系列時另一個請求刪掉最後一筆訂閱和系列，`PATCH /api/v1/series/{id}` 回 500**（`api/v1/series.py:96`，`refresh(s)` 二次讀取）。重現：`/tmp/ab-recheck-do5rwn/route.sh`。
- 2026-11-25 item 4（WebUI）：資料庫自 alembic 0008 起沒有 `title_raw`，改用 `rss_link`（帶 Mikan bangumiId/subgroupid 的 season feed，後端也用它判定身分）配對；等於 RSS 本身網址的不配對。後端未改。紅（81b48321）：`matches each pending bangumi by its season feed` → `expected '' to be 'Stored B'`。綠：35/35。commit `e38dfa15`。
- 2026-11-25 item 11（WebUI）：watcher 改成和「清單填入時的 filter」比，只有使用者改 filter 才重載；初次開啟每項一個請求。紅（81b48321）：`sends one preview on open, so no later reply overwrites a choice made on it` → `expected [ [ 'h-ep1' ], [] ] to deeply equal [ [], [ 'h-ep1' ] ]`，兩個請求次數測試收到 2/4 筆而非 1/2 筆。綠：37/37（依賴重複請求的 6 個測試改成用「快速改 filter 再改回」或「重複展開卡片」製造同參數請求，另加重開同一 RSS 的舊回覆測試）。commit `7dcfc707`。
- 2026-11-25 item 6（WebUI）：任何預覽載入中或改 filter 後還在 300ms 防抖時，訂閱按鈕轉圈且點擊不送出。紅（7dcfc707）：`does not subscribe with an edited filter until its preview has loaded` → 送出 `[ [ '1080' ], [ 'h-ep1' ], [ 'h-ep2' ] ]`。綠：38/38。commit `a582f8c7`。
- 2026-11-25 review_issue13_webui 後續：
  - item 4 回歸：兩筆待審存同一個季網址時 `.find()` 取第一筆，A、B 都顯示 A。改成只有恰好一筆待審符合時才採用它的標題，否則顯示解析出來的標題（同基準）。紅 `expected [['A','true'],…]`（B 顯示 A），綠。
  - item 11 回歸：舊視窗改 filter 後 300ms 內關窗再開，舊 debounce 計時器在新視窗又發請求，訂閱卡住、選擇被蓋。debounce 建立時記下 `previewGeneration`，觸發時世代不同就不做事。紅 `expected 2 to be 1`，綠。審查探針 `reopen-orphan` 現在 `newCalls 1`、可關窗、送出 `excluded ['h-new']`（基準是 3 次請求、不能關窗）。
  - 接受的取捨（不修）：單筆第一次預覽若永遠沒回應，訂閱與關窗都會卡住，要改 filter 或展開卡片重試（`first-pending`）。基準靠的是那個「意外的第二個請求」，item 11 已決定移除；前端加逾時會讓慢的 RSS 分析誤判失敗。
  - 剩下的 baseline：改 filter 後新預覽明確失敗時，會送出舊預覽的選擇（兩版相同）。
