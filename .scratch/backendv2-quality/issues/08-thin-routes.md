# 讓路由變薄

Status: resolved
Blocked by: 07

來源：`spec.md` 發現 7、`review/04_dead_code_and_size.md`。

把 `add_rss`、`download_torrent`、`_activate_pending_bangumi_locked` 等路由的主體搬到 services 層，路由只負責解析請求、組回應。

## Comments
- 2026-11-25（08 實作）：**`GET /rss/torrent` 在下載器連不上時回 500。** `/bangumi/torrent/{id}` 同樣情況會回每筆 `status: "downloader_unreachable"`，RSS 這條沒有 try/except。基準版（`2f7ea91b`）和搬移後都重現：探針讓 `torrents_info` 丟 `ConnectionError`，`rss/torrent -> 500`，`bangumi/torrent -> 200 downloader_unreachable`。程式碼現在在 `services/torrent_status.py` 的 `rss_torrent_status`。沒有修。
- 2026-11-25（08 實作）：commit 位置的觀察，照原樣保留，沒有修：`disable_rule?file=true` 先 commit `deleted=True` 再刪下載器檔案，下載器丟例外時規則已停用、檔案還在、回 500；`delete_rule` 反過來先刪檔再刪資料列。另外番劇的刪檔遇到下載器例外會直接 500，RSS 的 cascade 刪檔則記 log 後繼續。兩種做法不一致，但都是基準行為。

## Answer

八個 heavy route 群組搬到 services，路由只剩「解析請求 → 呼叫一個服務函式 → 把結果轉成回應」。純搬移，HTTP 狀態碼、JSON 內容、DB 寫入和 commit 位置、下載器呼叫順序、鎖都沒變。

新的服務模組（各自一件事）：
- `services/bangumi_rules.py`：`update_rule`、`delete_rule`/`delete_rules`、`disable_rule`/`disable_rules`、`enable_rule`、`retrigger_rename`、`owned_hashes`（原 `_match_torrents_list`）。重新命名鎖在服務裡取得。
- `services/bangumi_download.py`：`redownload_torrent`（原 `download_torrent` 主體）、`activate_pending`（含啟用鎖）與 `_activate_pending_locked`（原 `_activate_pending_bangumi_locked`）、`backfill_from_source`。
- `services/rss_feeds.py`：`add_feed`（原 `add_rss` 主體，回傳 `FeedAdded` 或拒絕用的 `ResponseModel`，`BangumiParsingError` 往上丟給路由轉 422）、`delete_feed`/`delete_feeds`（含 cascade 刪檔）、`pending_torrent_preview`（回傳 list 或 `PreviewRejected`）。
- `services/torrent_status.py`：`completion_counts`（下載器失敗回 `None`，路由轉 503）、`bangumi_torrent_status`、`rss_torrent_status`。
- `services/poster.py` 加上 `poster_needs_refresh`（原 `_poster_needs_refresh`）、`refresh_stale_posters`、`refresh_poster_of`。

服務回傳 `ResponseModel`，路由用既有的 `u_response`；`u_response` 只輸出 `msg_en`/`msg_zh`，和原本的 `JSONResponse` 內容逐位元相同。`analyser` 仍由 `rss.py` 持有並傳進 `add_feed`，所以 patch `module.api.v1.rss.analyser` 的測試不用改。

| 檔案 | 指標 | 前（`994f2f5a`） | 後 |
|---|---|---|---|
| `api/v1/bangumi.py` | `wc -l` | 902 | 320 |
| | `Repository(` | 28 | 7 |
| | `session.commit(` | 13 | 2 |
| | `create_downloader\|downloader.` | 23 | 0 |
| `api/v1/rss.py` | `wc -l` | 797 | 559 |
| | `Repository(` | 21 | 11 |
| | `session.commit(` | 12 | 4 |
| | `create_downloader\|downloader.` | 9 | 4 |

刻意留在路由的：單一 repository 呼叫加 commit 的 CRUD（`reset_all`、`retry_rename_conflict`、RSS 的 enable/disable/update）、純讀取（`get_all_data`、`get_data`、`list_rename_conflicts`、pending 清單與計數）、`recreate_rss_rules`（只呼叫 analyser 並對應錯誤，不寫 DB），以及 `collect`/`subscribe`/`subscribe_batch` 建立下載器再交給 collector 的既有寫法（`rss.py` 剩下的 4 個下載器引用就是這些）。

驗證：
- 先加 8 個走真 SQLite 的特徵測試（`tests/test_api_contract/test_route_db_characterization.py`），在基準上通過，鎖住重新下載、更新規則、新增 RSS 寫進資料庫的欄位和下載器呼叫順序。
- 全套：基準 1733 passed / 2 skipped / 4 xfailed；搬完 1741 passed / 2 skipped / 4 xfailed。+8 就是上面的特徵測試。每個 commit 都在獨立 checkout 上單獨跑過全套。
- patch 改指向：用一個記錄每個 `patch()` 的 mock 有沒有被呼叫、被讀了哪些屬性的 pytest 外掛，在基準和每一步各跑一次全套。基準上 463 筆指向 `module.api.v1.bangumi`/`rss` 的 patch 紀錄，每一筆在搬移後都能在新的查找位置找到用法相同的紀錄（0 筆遺失）。過程中抓到 `test_pikpak_folder_ownership.py` 用 `patch.object(bangumi_api, "create_downloader")`，搬移後變成空打、改去連真的下載器，已改指向 `bangumi_rules`。
- 字串：基準兩個路由檔的每個字串常量都還在新程式碼裡（0 個遺失）。這個檢查抓到我手打錯的一個字（「规則」寫成「規則」），已修正。
- `uvx ruff check --select F401,F841,F811,F821 src/module`：49，和基準相同。

