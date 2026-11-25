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
- 2026-11-25 後端項目實作（基準 `81b48321`；4、6、11 由另一個 agent 處理，Status 不動）：
  1. 紅 `assert [['a', 's', 'c']] == [['a']]`（`TestRecreateRemovesOldTasks`）→ 綠 passed；06 審查探針改成 `torrents_delete` 完全沒被呼叫（基準 `[['c']]`）。舊任務改用 `get_visible_by_bangumi`，commit 後再用 `get_hashes_owned_elsewhere` 去掉別的番劇擁有的 hash。`fd1cf6bf`
  2. 紅單筆與批次都 `assert [] == [['d']]`（`TestWriteFailsAfterSubmit`）→ 綠 2 passed；探針 `after submit 1 compensated [['b']]`。`download_bangumi` 第三階段失敗時自己 rollback，刪掉這次送出、別的番劇沒擁有的 hash（補償邏輯從 collector 搬到 `download_submit.undo_submitted`，兩邊共用）。`b1eaaab1`
  3. 紅 `'Successfully subscribed 2 bangumi.' == 'Subscribed 1/2 bangumi. Failed: Anime Bad'`、`(True, 200) == (False, 500)`（`TestBatchDownloadError`）→ 綠 2 passed。下載丟例外的項目標成 `download_failed`，沿用既有的部分成功訊息；全部失敗就是既有的 500「未能订阅任何番剧」，和單筆訂閱報錯一致（番劇列仍已存檔，下次 RSS 更新會補下載）。`7b767401`
  5. 紅 `sqlite3.IntegrityError: UNIQUE constraint failed: torrent.hash, torrent.bangumi_id`（先刪任務再送出才撞）→ 綠：回 409 `Old Show already has this torrent. Re-download it from that bangumi.`，下載器零呼叫。`91f85e85`
  7. 紅 `{'rss_id': None} != {'rss_id': 1}`、`{'rss_link': ''} != {...}` 等（`test_partial_patch_writes_only_the_fields_sent`）→ 綠 passed。只寫 `model_fields_set` 裡的欄位；沒送標題、季、年份時不搬檔也不改 `path_override`。WebUI 送整個物件，行為不變（既有 update 測試全過）。`8af132a9`
  8. 紅 `assert 500 == 422`（`test_invalid_year_is_rejected_before_moving_files`）→ 綠 passed：`BangumiUpdate.year` 驗證器只接受 `int()` 能轉的字串，回 FastAPI 預設 422 `detail[0].loc == ["body","year"]`，`move_torrent` 沒被呼叫。`f08f4e79`
  9. 紅 vitest `expected "spy" to be called with ... + id: 7`（`webui/src/api/download.test.ts`）→ 綠 1 passed。修在 WebUI：後端 `collect_season` 的契約本來就是「已存番劇帶 id」（`_posted` 測試 helper），用 rss/標題反查在聚合 RSS 和同名多季時會猜錯；而且 `collection()` 目前沒有任何呼叫者（收集按鈕已移除，見 `collect-button-removal.test.ts`）。`1665ea26`
  10. 紅 `TypeError: too many positional arguments`（`autospec` 的 `create_downloader`）→ 綠 passed；空 DB 上實跑 `--execute` 輸出 `"executed": 0` 不再崩潰。`0589396a`
  12. 紅兩種 PATCH（`poster_url`、`canonical_title`）都 `assert 500 == 404`（`test_series_edit_during_delete.py`，改自 `route.sh`）→ 綠 2 passed。`refresh` 找不到資料列時回既有的 404 `series not found`。`87fb780b`
  13. （來自 08）紅 `assert 500 == 200` → 綠：`GET /rss/torrent` 回每筆 `downloader_unreachable`，內容和 `/bangumi/torrent/{id}` 完全相同。`4fd53b14`
  驗證：後端全套 1743 → 1755 passed / 2 skipped / 4 xfailed（+12 是上面的回歸測試：1、5、7、8、10、13 各一個，2、3、12 各兩個）；WebUI vitest 35 passed；ruff F401/F841/F811/F821 維持 49。
- 2026-11-25 合併後（主 checkout）：item 8 的驗證把清空年份（WebUI 文字框送 `""`）也擋成 422，而 item 7 送 `year: null` 時路徑去掉年份、資料庫卻留著舊年份。改成空白年份視為 `None`，有送 `year` 就照寫（含清空）。紅：`test_clearing_the_year_stores_no_year` 三個案例（`""`、`"  "`、`None`）失敗（422、422、`'2023' is None`）。綠：完整後端 1758 passed。step 07 釘住舊行為的 `test_update_without_year_keeps_series_year` 改名為 `test_update_with_null_year_clears_series_year`，期望年份為 null（那是 07 作者記下的既有 bug 2）。
- 2026-11-25 合併後：item 13 讓 `GET /rss/torrent` 在下載器離線時回 DB 資料列，但 `ab-rss-torrents.vue` 沒處理 `downloader_unreachable`，會顯示綠色原字串和 0.0%。比照 `ab-bangumi-torrents.vue` 跳警告、標籤改 warning、隱藏進度。紅：新測試 `ab-rss-torrents.test.ts` 沒有警告。綠：42/42、vue-tsc、build。
- 2026-11-25 review_issue13_backend 後續：
  - **新回歸（item 2）**：下載器已有使用者自己加的任務，回補又送同一個 hash，DB 寫入失敗時補償用 `delete_files=True` 把那個原有任務和檔案也刪了。`submit` 把整批都當成「這次新增」。collector 的回滾（基準就有）同樣會刪。
  - 修法：下載器協定把沒人用、而且失敗時默默回空集合的 `get_existing_hashes` 換成 `held_hashes(hashes)`（只問這幾個 hash、不分 category、查不到就丟例外）。`submit` 送出前先問，`SubmitResult.added` 只列這次真的新增的；查不到就當作 `added=[]`，回滾什麼都不刪（留下孤兒任務可見又無害，刪掉使用者的檔案救不回來）。`download_bangumi` 與 collector 的回滾都改用 `added`。
  - 同時修了審查列出的 baseline：`download_bangumi` 補償前讀已失效的 `bangumi.id` 拋 `PendingRollbackError`，補償根本沒跑；改用參數 `bangumi_id`。
  - 紅：`test_e2e/test_submit_compensation.py` 三個階段（種子列、番劇 `eps_collect`、collector 的 RSS 狀態）在修正前都失敗（原有任務被刪／新任務留著）。綠：3 passed；另加 `submit` 的 `added` 單元測試與 qBittorrent `held_hashes` 測試；完整後端 1765 passed，ruff 49。step 08 的特徵測試多了一次 `held_hashes` 呼叫（送出前、交易外的唯讀查詢），已更新期望順序。
- 2026-11-25 recheck_62a4ad39 後續：
  - **新回歸（已修）**：`held_hashes` 讓每次 `submit` 多一個下載器呼叫。RSS 更新在一個寫入交易裡逐筆 submit、最後才 commit，下載器慢時 WebUI 編輯等 31.8 秒後 `database is locked` 500。改成 `submit(..., rollback=True)` 才查，只有會回滾的 `download_bangumi`、`collect_season` 傳；RSS 更新與重新下載的下載器呼叫次數回到基準。審查者 `lock.py` 探針在主 checkout：`refresh=200 edit=200 seconds=0.0 lookups=0`（同基準）。完整後端 1766 passed。
  - **接受的剩餘風險（記錄、不修）**：
    - 查詢與送出之間，使用者剛好從別的用戶端加入同一個 hash，而且之後 DB 寫入又失敗，回滾仍會刪掉它。兩個罕見事件要在同一個幾毫秒內發生；要完全關掉得跨下載器與資料庫加鎖，做不到。
    - PikPak 任務清單有 60 秒快取，或錯誤任務被同 hash 的新任務取代時，回滾可能把剛加的任務當成「本來就有」而留下。結果是留下孤兒任務，不會刪檔，符合「寧可留下、不要誤刪」。
  - **仍在的 baseline（兩版相同，未修）**：
    14. collector 預讀 PikPak 快取的空清單時，使用者剛從別處加入同一筆，DB 寫入失敗會刪掉它（`collector.py:~244`）。
    15. RSS 更新在一個寫入交易裡逐筆呼叫下載器，下載器慢時其他寫入會等待（`rss_refresh.py:~168`、`:~392`）。
    16. （step 08 審查）PATCH `/bangumi/update` 送過期 `version` 不會回 409，直接覆蓋（`bangumi_rules.py:~116` 走 `update_simple`）。
    17. 改 filter 後新預覽明確失敗時，訂閱仍送出舊預覽的選擇（WebUI）。
- 2026-11-25 item 14 修正：PikPak 的 `held_hashes` 改讀即時任務清單（`OfflineTasks.get_all(fresh=True)`），不再用 60 秒快取，回滾判斷「本來就有」不會因舊快取而把使用者剛加的任務當成這次新增而刪掉，也不會把剛刪掉的任務當成還在而留下。紅：`test_held_hashes_reads_past_the_task_cache` 回 `set()`。綠：完整後端 1767 passed。仍剩「查詢到送出之間的極短空檔」，未量測，記為已知風險。
- 2026-11-25 review_item1_and_2e72a88f 後續：`OfflineTasks.get_all` 只讀 PikPak 任務清單的第一頁，忽略 `next_page_token`。使用者的原任務被擠到第二頁時，`held_hashes` 看不到它，回滾就連檔案一起刪（審查者 `collector-page-return`）。改成讀完每一頁，同一個 page token 出現兩次就丟例外（回滾因此什麼都不刪）。紅：`test_held_hashes_reads_every_page_of_tasks` 回 `set()`。綠：完整後端 1768 passed，ruff 49。同一修正也讓其他讀任務清單的地方（狀態、檔案定位）看到第二頁以後的任務。
- 2026-11-25 item 15 修正：`_trigger_downloads`（`rss_refresh.py`）送下載器時不再寫 DB，先把每筆接受的結果記下，全部送完後才一次 `mark_submitted`，由呼叫端馬上 commit。下載器回應期間不持有 SQLite 寫鎖。被拒的列照舊保持未下載，下次更新再試。eps 補完（`download_bangumi`）本來就是先讀、送出、再短寫，沒有改。紅（4a974369）：`test_no_write_lock_held_while_downloader_answers` → `assert ['ok', 'database is locked'] == ['ok', 'ok', 'ok']`；探針（第 2 筆 `add_torrents` 起每筆慢 3 秒，送到一半時改 filter）→ `edit= 500 reason= (sqlite3.OperationalError) database is locked seconds= 32.2`。綠：`test_rss_refresh.py` 11 passed；同一探針 → `edit= 200 seconds= 0.0 adds= 12 downloaded_rows= 12`。
- 2026-11-25 item 15 審查後續：a8040830 把寫入全延到最後，造成四個退化（送出中停用並刪檔後仍加回 11 個任務；重新下載＋改年份後路徑被寫回舊值；最後一次寫入被鎖時 12 列全沒記錄；同 hash 第二個訂閱拿不到第一個的路徑，PikPak 不清舊任務）。改成每筆重新讀取 torrent 與 bangumi → 送出（不持有寫入）→ 只在列仍可下載時寫入並 commit；送出期間 bangumi 被停用就把這次新增的任務刪掉（每次更新先查一次 `held_hashes`）；寫入失敗只回滾那一列。紅（98dad8d4）：`test_rss_refresh_concurrent_writes.py` 7 failed。綠：7 passed，完整後端 1776 passed, 2 skipped, 4 xfailed，ruff 49；審查者探針 disable remaining=0、move/redownload_move mismatched_paths=0、write_busy first=(11, 'Success') ok=True、same_hash_pikpak inspected=1 cleared=1。
  18. （item 15 作者回報，推論未測）`RssPipeline.run_for_feed` 在等 Mikan 網路回應時也留著未提交的寫入，WebUI 寫入可能同樣要等。
- 2026-11-25 item 16 修正：`BangumiRead` 多回 `version`（bangumi 列）與 `series_version`（標題、季、年、海報存在 Series，只改海報不會動 bangumi 的版本）。WebUI 本來就原樣送回整個 rule，所以會帶上這兩個值。`PATCH /bangumi/update` 收到過期版本時回 409 `error_type: version_conflict`，在 rename 鎖與任何搬檔之前就擋下，什麼都不寫；沒送版本照舊（舊分頁、其他用戶端）。WebUI 收到這種 409 顯示「已在別處被修改，請重新載入」，對話框不關；rename 忙碌的 409 照舊。紅：`TestUpdateVersionConflict` 4 個、合約 7 個、`store/bangumi.test.ts` 與 `utils/axios.test.ts` 各 1 個。剩餘風險（推論，未量測）：版本比對在 Python 讀完後做，不是 `UPDATE ... WHERE version=?`，背景工作（RSS 設 `eps_collect`、海報刷新）剛好在讀與寫之間改同一列時仍可能覆蓋；背景工作改過的列，使用者存檔會得到 409（正確，否則會用舊值蓋掉）。
- 2026-11-25 item 17（WebUI）：後端 `included_hashes`／`excluded_hashes` 給空陣列和不給完全一樣（WebUI 把空陣列送成 `undefined`，`collector.py:533`、`:572` 再轉成 `[]`）：只照 filter 下載（`rss_engine.py` `excludes_by_filter`），不寫 EXCLUDED 列。所以目前參數的預覽失敗時，丟掉別的參數留下的預覽、卡片顯示失敗訊息和「重新加載預覽」按鈕；這時按訂閱送出空選擇，下載的就是新 filter 會下載的內容。唯一差別是不替被 filter 擋下的種子寫 EXCLUDED 列（之後放寬 filter 時它們會被下載），這和使用者沒看到預覽相符。相同參數的預覽已經顯示時，後到的失敗不動它（既有 `keeps an earlier reply ... fails` 測試）。紅（4a974369）：單筆改 `1080` 後送出 `included ['h-ep1','h-ep2']`；批次 B 卡送出舊的 `h-b1`；重試按鈕不存在。綠：45/45。突變：不刪舊預覽時 2 個新測試失敗。
- 2026-11-25 卡住的視窗（推翻上面 `first-pending` 的取捨）：只有訂閱送出中才擋關窗（關窗會回報 cancelled，`autoDeleteOnCancel` 會刪 RSS）；預覽或解析中隨時可關，`autoDeleteOnCancel` 照舊發 `cancelled`。關窗會讓清單世代 +1，晚到的預覽照舊被丟；`loadBangumi` 也改成每個 await 後檢查世代，晚到的解析結果不寫進新視窗、`finally` 不解除新視窗的載入。不關窗的出路：預覽載入中或失敗時卡片有「重新加載預覽」；批次骨架在等預覽時也有同一個按鈕（重送所有還在等的預覽），骨架改成等到「沒有預覽在載入」而不是等原本那批 promise，所以重送成功就能離開骨架。訂閱在預覽載入中維持擋住（item 6：使用者該看到新預覽再決定），預覽明確失敗後才放行並送空選擇（item 17）。沒有加全域逾時。紅（f7a8dc51）5 個：關閉鈕停用（`escape-close` 為 `false`）×3、沒有重試鈕、重開後舊批次晚到讓新視窗骨架消失。綠：50/50。突變：拿掉 `finally` 或 recreate 後的世代檢查，各有 1 個測試失敗。
- 2026-11-25 review_029156cf 後續（WebUI，三項）：
  - 相同參數的晚到回覆蓋掉手動選擇（重試、連按重試、filter 改了又改回）：使用者在已顯示的預覽點過種子後，同一組參數的回覆一律丟掉（內容相同，只會把點選還原）；換參數的回覆照舊取代。不採「同參數請求去重」，因為重試按鈕本來就是為了重送沒回應的請求，去重會讓它什麼都不送；也不採「同參數只收第一個」，因為展開卡片的重新載入要能顯示。紅：3 個新測試送出 `[['h-ep1'],[]]`；綠：`[[],['h-ep1']]`。連按重試仍送 4 個請求（每次都是使用者要求的重送），但不再覆蓋。
  - `loadBangumi` 在 `getPendingBangumi` 之後沒檢查視窗世代：關窗後仍呼叫 `recreate(7)`，關窗改開 RSS 8 時 `recreate(8)` 被呼叫兩次。補上檢查。紅：`recreate` 被呼叫、`[[8],[8]]`；綠：沒呼叫、`[[8]]`。
  - 訂閱改成同時只跑一個：送出中再按訂閱（或再開刪檔對話框）都不理，所以關窗鎖一直維持到唯一的那次訂閱回應。紅：連按送 2 次、刪檔對話框重開；綠：1 次、不重開。審查者探針 `subscribing` 從 `calls:2 … subscribed:[[]]` 變成 `calls:1`，第一次失敗後關窗只發 `cancelled`。
- 2026-11-25 review_items45b 後續（root 自修）：a1b9bdff 的「點過就丟同參數回覆」連點選之後才發的展開重載、改回原 filter 的新請求也丟掉，新集數看不到。改成記下點選當下的請求序號，只丟點選前就已發出的同參數回覆。另修兩個基準問題：舊訂閱在 `open()` 換 RSS 後回覆，不再關掉新視窗、不再解開新訂閱的關窗鎖；元件卸載後，等待中的待審標題回來不再呼叫解析。紅（a1b9bdff）：5 個新測試失敗。綠：vitest 66 passed，vue-tsc 0，build 通過。
- 2026-11-25 item 16 審查 A（自己擋自己）：`PATCH /bangumi/update` 成功時多回 `data`（`BangumiRead.from_row` 存好的那列，`msg_en`/`msg_zh` 不變），WebUI store 在清單重新載入前就用它換掉那張卡（數量欄保留舊值），再開編輯拿到的是新版本。紅（029156cf）：`test_saved_row_comes_back_so_the_next_save_is_not_stale` `KeyError: 'data'`、`holds the saved row before the list reload answers`、`returns the saved row in the shape the store keeps`；審查者 replay `OBS UI statuses 200,409` → `200,200`。
- 2026-11-25 item 16 審查 B（同 Series 兩個字幕組）：只寫值真的不同的 Series／bangumi 欄位，`series_version` 只在這次真的改到 Series 欄位時才比對；`before_update` 版本監聽器改成沒有實際變更就不 +1（寫回同值的 ORM 寫入不再動版本）。兩組都改共用海報時第二個仍 409（`test_subgroups_both_changing_the_shared_poster_still_conflict`）。紅（029156cf）：`test_subgroups_of_one_series_edit_their_own_filters` `(200, 409)`、`test_writing_the_stored_value_does_not_bump_version` `(2, 2)`；replay `independent filters 200 409` → `200 200`、series version `1 -> 1`。
- 2026-11-25 item 16 審查 C（批次 SQL UPDATE 不升版）：Bangumi／Series 的 Core UPDATE 只有三處，都改成 `version = version + 1`：`disable_many`（`DELETE /bangumi/disable`）、`reset_all`、`deactivate_siblings_in_series`（後兩者目前只有測試在呼叫）；`eps_collect`、海報刷新、單筆停用/啟用走 ORM，本來就升版。紅（029156cf）：`test_bulk_disable_stops_a_save_loaded_before_it` 200、`test_bulk_updates_bump_version` `(1, 1)`；replay `stale save 200 deleted True -> False` → `409 deleted True -> True`。
- 2026-11-25 item 16 審查 D（搬檔期間被別人寫入）：最後一次寫入改成 `UPDATE bangumi ... WHERE id=? AND version=? [AND (SELECT version FROM series ...)=?]`（只有改到 Series 時才帶 Series 條件，一個敘述同時檢查並拿到 SQLite 寫鎖，接著的 Series UPDATE 不會失手），用的是這次請求開頭讀到的版本。條件不成立時：檔案若已搬走，只記下新路徑（`path_override`＋torrent 路徑，和實際一致，並升版），其他欄位一律不寫、不重新命名，回 409 `version_conflict` 並在訊息寫出檔案搬到哪；沒搬檔就什麼都不寫回 409。取捨：標題可能維持舊的而資料夾已是新標題名，使用者重新載入再存一次同樣的標題時路徑相同、不會再搬，就會收斂。紅（029156cf）：`test_poster_refresh_during_a_slow_save_is_kept` 200；replay `poster from-refresh.jpg -> from-slow-save.jpg` → `-> from-refresh.jpg`、slow 409。`test_slow_filter_save_keeps_a_poster_refresh_made_meanwhile` 在 base 本來就綠（SQLAlchemy 寫回同值不進 UPDATE），留作護欄。綠：後端 1782 passed、2 skipped、4 xfailed，ruff 49，vitest 57，vue-tsc 0，build 過。
- 2026-11-25 review_e9b529de 後續（root 自修）：(1) 同參數重載（展開卡片、重試、改回原 filter）改成按 hash 保留使用者點過的勾選，新集數照常顯示，取代「丟掉點選前的回覆」規則；(2) `subscribed` 事件帶上訂閱成功的 RSS id，視窗換成別的 RSS 後舊訂閱成功仍會發出，頂欄只在 id 相符時清掉待刪的 `pendingRssId`，RSS 清單照常刷新；(3) 卸載時清空 `previewLoading`，批次 `open()` 不再永遠等待。紅（e9b529de 元件）：3 個測試失敗。綠：vitest 70 passed，vue-tsc 0，eslint 0，build 通過；審查者 27 個探針全過（`refresh-after-touch` 保留 `h-Aone` 排除並顯示 `h-Anew3`，`parent-replace-cancel` 只刪 8、rssList [8,7]）。基準問題（未修）：父元件在訂閱中強制 `show=false` 時會先刪舊 RSS。
- 2026-11-25 rss-rereview P1a：RSS 更新的回滾（送出期間番劇被停用或刪除）改成只刪任務、不刪檔（`undo_submitted(..., delete_files=False)`，其他呼叫端明寫 `delete_files=True`，行為不變）；「本來就有」改在每次送出前一刻查（`submit(..., rollback=True)`），不再用整輪開頭的清單，所以使用者在更新途中手動加的同 hash 任務不會被刪。保留回滾而不整個拿掉，因為 `file=true` 停用時要讓下載器裡不留這次加的任務（`test_disable_with_files_...`）。紅（e9b529de）：真實 PikPak adapter 送 `task_ids=user-task,job-1&delete_files=true`、自己的任務送 `delete_files=true`（4 個測試）。綠：手動任務 `requests=[] trash=[]`，自己的任務只送 `job-1&delete_files=false`。剩「查詢到送出之間」的極短空檔（推論，未量測）。
- 2026-11-25 rss-rereview P1b：送出後的條件寫入改成同時比對 id、hash、bangumi_id（`mark_downloaded_if_downloadable`、`is_downloaded`），SQLite 重用已刪列的 id 時不再把新列記成已下載。紅（e9b529de）：`(1, 1, '<舊番劇資料夾>') == (1, 0, None)`。綠：探針 `id_reuse after=(1, 0, None)`。
- 2026-11-25 rss-rereview P2：拿掉每個 feed 開頭的 `held_hashes`，只在真的要送出時、每筆送出前查一次；沒有要送的就 0 次。紅（e9b529de）：4 個 feed 全被排除 `held=4`。綠：`held=0 pages=0`，`idle_refresh_ui second=200`（原 409）。真實 PikPak adapter 送 12 筆時，16cc24a1、e9b529de、本版都是 24 頁（add 用剛查到的清單快取）；qBittorrent 每筆多一次 `torrents_info(hashes=[h])`（推論，未量測）。完整後端 1787 passed, 2 skipped, 4 xfailed，ruff 49。
- 2026-11-25 review_90ff9d62 後續（root 自修）：(1) 勾選只按 hash 帶到重載，沒有 hash 的種子不帶（同 url 兩集曾共用勾選）；(2) 頂欄取消後刪掉孤兒 RSS 時重新讀 RSS 清單和待審數（舊訂閱成功時讀進的 RSS 8 會殘留在畫面）。紅（90ff9d62 元件）：hashless 測試失敗。綠：vitest 71 passed，vue-tsc 0，eslint 0，build 通過；審查者探針 `after-cancel-visible` table 只剩 7、badge off，`null-hash-*` ep2Excluded false。
- 2026-11-25 review_b48a93f6 後續（root 自修）：RSS store 的 `getAll` 只採用最新一次請求的回覆，取消後重讀的舊回覆不再蓋掉剛訂閱的 RSS 8（也修掉基準就有的「舊訂閱成功回覆讓已刪 RSS 重現」）；頂欄取消後的重讀包在 try/catch，讀取失敗不再丟到 Vue 錯誤處理器。紅（b48a93f6）：`store/rss.test.ts` 舊回覆測試失敗；審查者 `slow cancel read`、`delete-and-read-fail` 2 failed。綠：vitest 73 passed，vue-tsc 0，eslint 0，build 通過，審查者兩項 2 passed、cancel-regression 9/9。
