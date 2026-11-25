# 單筆就是只有一筆的批次

Status: resolved
Blocked by: 03

來源：`spec.md` 發現 3、`review/02_download_paths_and_filters.md` 發現 5、`review/05_webui.md`。

- 後端：`subscribe_season` 和 `subscribe_batch` 合併成單一的 `subscribe(items)`。
- renamer：抽出 `_rename(torrents, infos)`，讓 `rename_all` 和 `rename_bangumi` 只負責挑出要改名的種子。
- 前端：`ab-rss-recreate.vue` 只保留 `bangumiList`，並抽出 `ab-rss-recreate-item.vue`，和 `ab-ar-manage.vue` 共用。

## Comments

## Answer

後端在 `ad03c85b`（subscribe）和 `6a927c87`（renamer）完成。前端那一項由同時進行的 webui 步驟處理，這裡沒有動 `webui/`。

**subscribe。** `SeasonCollectorService.subscribe(session, downloader, rss_id, items: list[SubscribeItem], *, delete_files, partial) -> list[SubscribeOutcome]` 是唯一的實作。它依序做這些事：把 RSS 標成 Recreating，刪掉這個 RSS 底下的番劇，用 `_insert` 逐筆寫入（批次內同一個 identity 只寫一次），commit，接著在不持有交易的情況下刪除舊的下載任務，再對每一部新番劇呼叫 `download_bangumi`，最後標成 Success。`SubscribeOutcome.kind` 是 `subscribed`、`duplicate` 或 `failed` 其中之一。`partial=True` 時，某一筆寫入或下載失敗會被記錄下來，其他筆照常進行；`partial=False` 時，第一個錯誤就中止整個呼叫，走 `_undo_submitted`、把 RSS 標成 Error，然後 raise。

- `subscribe_season` 是一筆、`partial=False` 的呼叫。它先用 `_resolve_rss_id` 找出或建立 RSS，並檢查 Mikan 衝突，有衝突就丟 `ValueError`，路由轉成 409。回傳的 `ResponseModel` 和原本一樣，是 `status=result.ok`、200 或 406、`msg=result.message`。原本非 Mikan 的衝突分支是死碼（`get_by_series_and_rss` 已經用 `rss_id` 篩選，所以 `existing_active.rss_id != data.rss_id` 永遠是假），這次刪掉了。
- `subscribe_batch` 是 `partial=True` 的呼叫。空清單回 400；全部成功、部分成功、全部失敗三種訊息都和原本一樣。重複的 identity 不計入成功，也不列入失敗，和原本相同。
- `api/v1/rss.py` 的兩條路由和它們的 request/response 都沒有改。

**renamer。** 抽出 `_rename(downloader, db_torrents, all_torrent_info, bangumi_by_id, *, retry_subtitles)`，負責第 2、3 階段：對每個還沒改名的已完成種子改名，然後把成功和衝突一次 commit。`rename_all` 只負責挑出未改名的種子和它們的番劇。`rename_bangumi` 先挑出這部番劇的種子，必要時搬到新的 Season 資料夾，再呼叫 `_rename`。`get_unrenamed` 已經只回傳 `renamed_at` 為空、而且有番劇的列，所以共用的檢查不會改變 `rename_all` 的結果。review 01 提到 `rename_bangumi` 少傳 `cloud_paths`，在 04 之後已經不存在了。

行為改變只有一項：批次中某部番劇的種子全部被過濾、因此進入 pending review 時，現在也會把 `data.filter` 寫進 `global_filter_matches`，和單筆一致，WebUI 會把這些規則顯示成「符合的規則」。批次原本傳的是 `bangumi.filter`，但那個 `bangumi` 是刪除迴圈留下的舊變數；`5c9ba644` 把它改成 `None`，是在修那個 bug，不是刻意不寫。另外，原本批次會用標題比對 `failed_titles` 來決定要不要下載；如果某部失敗的番劇和某部成功的同名，成功的那部也不會下載。現在改成每一部成功寫入的番劇都會下載。

證據：

- 等價 pin：新增的 `TestSubscribeInsertFailure` 兩個測試（批次某一筆寫入失敗時，回 `Subscribed 1/2 bangumi. Failed: Anime Bad`，並且只下載成功的那部；單筆寫入失敗時，整個 rollback、保留舊番劇、RSS 標成 Error、不碰下載器）在合併前（`3ee2cfd3`）和合併後都是 `19 passed`。
- renamer pin：`rename_bangumi` 跳過已改名種子的測試，以及衝突測試改成同時跑 `rename_all` 和 `rename_bangumi`。這些在抽出前就通過，抽出後仍然通過（`50 passed`）。
- 全套：`uv run python -m pytest src/tests -q -p no:cacheprovider` → `1709 passed, 2 skipped, 4 xfailed`（基準是 1701，多出的 8 個都是新測試：issue 10 三個、insert failure 兩個、pending review 一個、renamer 兩個）。
- `uvx ruff check --select F401,F841,F811,F821 src/module` → `Found 49 errors.`（和基準相同）。
- `wc -l`：`collector.py` 754 → 640，`renamer.py` 829 → 776。

### 2026-11-25 WebUI 部分（base 616a9b5d）

`ab-rss-recreate.vue` 只剩 `bangumiList`，單筆就是長度 1 的清單。`bangumi` ref、`torrents`/`loading.torrents`、`isAggregate` 和整塊單筆模板都已刪除。每一筆的編輯卡抽成 `ab-rss-recreate-item.vue`，用 `v-for` 渲染。保留／排除兩欄抽成 `ab-torrent-preview.vue`，`ab-ar-manage.vue` 也改用它。兩者真正共用的是種子預覽，規則欄位不共用，因為 `ab-ar-manage` 只編輯 filter，不用 `ab-rule`。

單筆和批次本來的差異都保留下來，改用資料和清單長度表達，不再分成兩份模板：

- 版面：item 的 `layout: 'full' | 'card'` 對應一張樣式表（寬度、間距、預覽高度 400/300、字級 12/11）。`card` 才有標題列、展開／收合和「需要檢查」標記。單筆的訂閱按鈕從 slot 傳進去。
- 預覽來源：`previewRequest`。單筆直接用 RSS 本身，不帶 `title_raw`；批次有 season RSS 就用它，否則用 RSS 加 `title_raw`。
- official_title：`officialTitleFor`。單筆取第一筆待審的標題；批次依 `title_raw` 比對。兩者在有待審時都設為唯讀。
- 載入：批次會等所有預覽載完才拿掉骨架，並預設展開第一筆；單筆不等。
- 送出：一筆走 `apiDownload.subscribe`（`/rss/subscribe`），多筆走 `subscribeBatch`（`/rss/subscribe/batch`），成功訊息也和以前一樣分開。

證據：

- 改結構前先對舊元件寫特徵測試（`ab-rss-recreate.test.ts` 6 個、`ab-ar-manage.test.ts` 1 個，jsdom + `@vue/test-utils`，mock API 模組），在 616a9b5d 上全部通過，重構後也全部通過。測試釘住的是每一次 `analysisTorrents` 的參數和次數、送出時呼叫哪個 API 和帶的 hash、唯讀旗標、解析失敗警告、展開狀態。變異檢查：把單筆送出改走 batch、或讓單筆預覽帶 `title_raw`，各有 2 個測試失敗。
- DOM 比對：重構前後各傾印 7 個狀態的 HTML，去掉 `data-v-*` 和註解後做 diff。差異只有兩種：(a) attributify 屬性改成同名 class（例如 `max-h-400=""` 變成 `class="max-h-400"`），build 出來的 CSS 確認兩者宣告相同；(b) 單筆模式多了 3 層沒有樣式的 `div` 包裝。卡片模式的層級完全相同。
- `pnpm vitest run` 27/27 通過（基準 16/16），`pnpm build`、`vue-tsc --noEmit` 通過，`pnpm lint` 的 9 個問題和基準逐行相同，都在沒動到的檔案裡。

已知差異：`rssItem` 為 null（RSS 清單裡找不到這個 id）時，批次不再用只有 `url` 的物件去打預覽 API。這時送出本來就會直接 return。批次和單筆送出失敗時都會 `console.error`（以前只有批次會），production build 會移除 console。

### 2026-11-25 審查（review_step06）後續修正

審查發現 06b 新增的回歸：關閉單筆視窗後開另一個 RSS 的批次視窗，舊的預覽回應晚到會寫進新清單 index 0，送出時新番劇帶著舊 RSS 的排除 hash。根因是 `loadPreview` 回來時沒確認這個請求還是不是該 index 最新的那個。修法：`previewRequests` 每個 index 記最新請求的 token，回應只在 token 仍是最新時才寫入；`resetBangumi` 一起清 token 和 `previewLoading`（原本只有 `cleanupState` 清 loading，晚到的回應會讓 loading 卡住）。

紅：`ab-rss-recreate.test.ts` 的 `keeps the new batch selections when a previous single preview arrives late` 在 `ba54d834` 失敗，送出 `excluded_hashes: ['h-ForeignExcluded']`。綠：28/28、vue-tsc、build 通過。

同一份審查另列 4 個基準版就有的問題（重建時刪到其他番劇共用的被排除 hash、送出後 DB 寫入失敗沒補償、批次遇下載例外仍回報成功、批次待審標題 `title_raw` 為空導致配錯），記在 issue 13。

### 2026-11-25 第二輪審查（review_step07_pre_issue11）

`b155789a` 的 token 讓「同一參數的第二次預覽」取代第一次：第一次成功回應被丟掉，第二次失敗或還在等時，畫面沒有預覽，送出空選擇。初次開啟本來就會發兩次相同預覽（直接呼叫一次、filter watcher debounce 一次）。修正：同 index 已有相同參數的請求在飛時直接沿用，不再發第二次；參數不同（改 filter、換視窗）仍以最新為準。紅：兩個新測試 `keeps the first preview when its identical duplicate fails/is pending` 失敗。綠：30/30、vue-tsc、build。突變檢查：拿掉 token 判斷時 `previous single preview arrives late` 失敗。舊測試刪掉一條依賴重複請求的 `escape-close` 斷言（父元件仍能透過 `show` 關閉視窗，過期保護仍被該測試覆蓋）。

### 2026-11-25 第三輪（recheck_0d6a3715）

`0d6a3715` 合併相同請求後，第一次失敗就沒有第二次機會（`edge-first-fails` 送出 `[[],[]]`，基準有預覽）。改成：請求照舊每次都發，回應只要「同一個清單世代（`previewGeneration`，每次 reset +1）且參數等於該 index 最新參數」就套用，loading 也只由這種回應解除。這樣任一個相同參數的請求成功就會顯示（同基準），換視窗或改 filter 的舊回應仍被擋下。新測試 `shows the identical duplicate preview when the first request fails` 先紅後綠；31/31、vue-tsc、build 通過。recheck 探針：`edge-first-fails` 與基準相同；`edge-filter` 送出目前 filter 的結果（基準送出舊結果）；`edge-reopen` 舊回應不再顯示，也不會提早解除新視窗 loading。

`edge-submit-pending`（新預覽未回來時按訂閱會帶舊選擇）是基準就有的，記到 issue 13。

### 2026-11-25 第四輪（review_step07）

`4a3f8a62` 讓任何相同參數的回應都能套用，結果較晚到的舊回應會蓋掉使用者在已套用預覽上做的保留／排除。修法：每個請求有遞增序號；一筆回應被套用時記下當下已發出的最大序號，之後只接受在那之後才發出的請求（例如展開卡片時的重新載入）。第一個失敗時第二個仍可套用。紅：`keeps a manual exclusion when an older identical preview arrives after it` 送出 `[['h-ep1'], []]`。綠：32/32、vue-tsc、build；兩位審查者的 5 個 edge 探針結果都符合預期（`choice-after-duplicate submitted [[],["h-ep1"]]`）。

### 2026-11-25 第五輪（recheck_4d2b76ef）

`4d2b76ef` 套用回應時把門檻設成「當下已發出的最大序號」，連使用者剛發出的展開重載、改回舊 filter 的請求都被丟掉（`audit-expand` 看不到第 2 集、`audit-cycle-pending` 只送第 1 集）。改成門檻是「已套用那筆回應自己的序號」：只丟比畫面上那份更早發出的回應。紅：`preview replies applied in request order` 兩個測試失敗。綠：34/34、vue-tsc、eslint、build；兩位審查者的 8 個探針全部符合預期。

已知剩下（同 `616a9b5d`，記在 issue 13）：初次開啟會發兩個相同預覽，若第一個先回、使用者改完選擇後第二個才回，第二個（較新的請求）會蓋掉選擇。
