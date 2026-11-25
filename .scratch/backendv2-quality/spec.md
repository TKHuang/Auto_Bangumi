# Thermo-nuclear 程式品質審查：`refactor/backendv2`

**基準：** `main...refactor/backendv2`，HEAD `37596518`。分支領先 `main` 345 個 commit，改了 466 個檔案，+73,629 / −4,535 行。去掉測試和 lock 檔後，正式程式碼是 220 個檔案，+23,703 / −4,016 行。這次只審正式程式碼。測試檔沒有審，但有跑完整測試當作重構前的基準（結果見最後一節）。

**結論：要求修改（Request changes）。** 這個重寫的大方向是對的：分層成 API、Services、Repositories、Domain，下載器用協定抽象，改名結果用三態 `RenameOutcome`，並且有明確的「讀取、網路、短寫入」三階段。真正的問題是重寫只做到一半：新架構的「骨架」已經在，但舊形狀（扁平 DTO、同步的 mixin、PikPak 專屬的路徑概念）還沒有被淘汰，於是新舊之間長出了好幾層轉接、重複和分歧。好消息是，大部分問題都可以用「刪掉」來解決，不需要再加新的東西。

---

## 發現（依嚴重度排序）

### 1. 下載器回頭查資料庫，同一件事有三種做法（結構退化）

`PikPakDownloader` 拿著一個可有可無的資料庫 session，在 5 個地方建立 `TorrentRepository` 查「這個種子存在哪個雲端資料夾」。同一件事因此有三種取得方式：呼叫端傳入的 `cloud_paths`、`self.session` 查資料庫，以及 `get_torrent_path` 那條照設計就找不到東西的退路。三個呼叫端（`renamer.py:159`、`rss.py:476`、`bangumi.py:504`）各自組同一份對照表；`rename_all` 有傳，`rename_bangumi` 沒傳，所以兩個看起來一樣的流程走了不同的路。最明顯的證據是 renamer 手上已經有 `torrent_info.save_path`，卻只傳 `hash` 給 `torrents_rename_file`，PikPak 再回資料庫查一次。`cloud_paths` 這個 PikPak 專屬的參數也滲進了共用協定，qBittorrent 只能忽略它。

**Code judo：** 下載器不碰資料庫，呼叫端傳入 `TrackedTorrent(hash, save_path)`，`torrents_rename_file` 直接收 `TorrentInfo`。這樣 `self.session`、`_get_cloud_paths`、`get_torrent_path` 的資料庫分支、`create_downloader` 的 `session` 參數，以及三份 `cloud_paths` 對照表都可以刪掉。→ 詳見 `review/01_downloader_pikpak.md` 發現 1。

### 2. 送種子給下載器有 4 個入口、3 種規則（行為分歧）

`add_torrents` 有 4 個呼叫點，各自計算存檔路徑、決定要不要檢查成功、決定怎麼寫回資料庫。`rss_engine.download_bangumi` 自己重寫了一遍存檔路徑的計算，而且**不看 `add_torrents` 是否成功就把種子標成已下載**；collector 和 rss_refresh 都會檢查。API 的重新下載沒有 `gen_save_path` 退路，還有一段條件永遠為假的死碼（`if not save_path_before and _redl_sp`，兩個變數是同一個值）。番劇層級的過濾規則，`RSSEngine.torrent_excluded_by_filter` 的 docstring 自稱是「共用規則」，但 `rss_refresh.py:193` 和 `bangumi.py:594` 都各自內聯了一份。

**Code judo：** 在 services 層建唯一的 `submit(session, downloader, bangumi, torrents) -> SubmitResult` 和 `resolve_save_path(bangumi)`，四個呼叫點都改用它們。`download_bangumi` 改回傳有型別的結果，呼叫端那 5 個 `isinstance(result, dict)` 檢查就可以刪掉。→ `review/02_download_paths_and_filters.md` 發現 1、2。

### 3. 單筆和批次各寫一套，前後端都是（錯過的大幅簡化）

`subscribe_season`（275 行）和 `subscribe_batch`（257 行）去掉空行和註解後有 96 行完全相同；`rename_all` 和 `rename_bangumi` 有 59 行相同。前端 `ab-rss-recreate.vue` 用 `bangumi` 和 `bangumiList` 兩個 ref，再用 `isAggregate = length > 1` 切換，模板裡有兩大塊平行的分支。這三組都是同一個想法：**單筆就是只有一筆的批次**。後端只留 `subscribe(items)` 一個實作，renamer 抽出共用的 `_rename(torrents, infos)`，前端只留清單，加上一個 item 元件。這樣三對重複都會消失，`ab-rss-recreate.vue` 也會降到 1000 行以下。→ `02` 發現 5、`review/05_webui.md`。

### 4. Bangumi 有兩套模型，中間靠鴨子型別手寫翻譯（型別邊界）

ORM 已經把標題、季數、年份、海報搬到 `Series`，但舊的扁平 DTO 還是整個系統的共通語言，因此長出了三層翻譯：`_orm_bangumi_to_flat`（17 次 `getattr` 加上重複的預設值）、吃 `Any` 的 `effective_*` 函式（用 `getattr(data, "series")` 判斷手上是哪一種），以及 `_apply_update_dict`（series 沒載入時會靜默丟掉標題和季數）。DTO 驗證器的 docstring 甚至寫了「so MagicMock objects in tests are not affected」，代表正式程式碼的形狀在配合測試替身。每加一個欄位要同時改三層，漏改也不會報錯。

**做法：** ORM 直接提供 `title`、`season`、`save_path` 等 property；`series` 沒載入就報錯，不要退回預設值。輸出用明確的 `BangumiRead.from_row`，輸入用有型別的 `BangumiPatch` 和 `SeriesPatch`。還沒存進資料庫的候選番劇改用獨立的 `BangumiCandidate`。這是範圍最大的一項，排在 1–3 之後做。→ `review/03_bangumi_model_boundary.md`。

### 5. 全域過濾規則有兩種組法，`_is_regex` 已證明沒有作用（神奇程式碼）

`request_contents.py` 直接用 `|` 接起所有規則；`rss_refresh.py` 先用 `_is_regex` 猜一條規則是不是正規表示式，不是的話就 `re.escape`。我用 12 萬 5828 組隨機樣本實測：只要規則裡沒有特殊字元，跳脫和不跳脫的比對結果**完全一樣（0 個差異）**，所以這層猜測只增加閱讀負擔，沒有效果。`_is_mikan_season_rss` 有三份，而且行為不同：一份只看第一個連結，兩份看整串字；後兩份實際上都沒人用。兩個問題都收斂成單一 helper，其餘刪掉即可。→ `02` 發現 3、4。

### 6. 三個檔案在這個分支裡從 0 行長到超過 1000 行（檔案大小）

`pikpak.py` 有 2273 行，是單一 2113 行的類別，混了登入、任務快取、雲端檔案樹、集數解析、協定操作五種職責。應該拆成 `pikpak/` 套件，內含 `session.py`、`cloud_fs.py`、`tasks.py`、`adapter.py`。同一個 150 行的 `torrents_rename_file` 裡，「用路徑找檔 → 用名字找 → 確認是檔案」這段一模一樣寫了三次；取任務網址的寫法則在檔內重複了 12 次。`bangumi_parser.py`（1537 行）是內聚的解析器，可以考慮豁免，但 239 行的 `__init__` 每次都要編譯 71 個正規表示式。實測建立實例 8.8 µs、解析一次 40.4 µs，效能影響很小；這些常數應該移到 module 層。`ab-rss-recreate.vue`（1004 行）會在發現 3 修完後自然變小。→ `01` 發現 2、3，`review/04_dead_code_and_size.md`。

### 7. 路由層塞了業務邏輯

`api/v1/bangumi.py`（900 行）檔內建立 repository 28 次、`commit` 13 次、呼叫下載器 13 次；`rss.py` 的 `add_rss` 一個路由函式就有 174 行；`_activate_pending_bangumi_locked` 也放在路由檔裡。發現 1、2 完成後，這些主體應該搬到 services 層，路由只負責解析請求和組回應。→ `04`。

### 8. 約 300 行死碼

包括：兩個下載器裡共 131 行沒人呼叫的 stub 方法、`AsyncSearchAdapter`、`_needs_season_rss_update`、collector 的 `_is_mikan_season_rss`、只剩一行 docstring 的 `domain/state_machine/`、只有測試在用的 `domain/events/`，以及前面提到的幾個永遠成立或永遠不成立的分支。完整清單和每一項的查證方式見 `review/04_dead_code_and_size.md`。另外 `CLAUDE.md` 寫「PikPak instances are cached」，但 `factory.py` 現在是每次呼叫都建立新實例，文件需要更新。

---

## 建議修改順序

每一步完成時，都應該能通過完整測試，單獨合併。

1. **刪死碼**（發現 8）。純刪除，沒有行為改變，先把基礎縮小。
2. **收斂小 helper**：唯一的 `excludes_by_filter`、`compile_global_filter`（同時刪掉 `_is_regex`）、`is_mikan_season_rss`，放到 `domain/` 或 `conf/const.py`（發現 5、2 的過濾部分）。
3. **唯一的送出入口** `submit()` 和 `resolve_save_path()`，加上有型別的 `SubmitResult`（發現 2）。這一步會刻意改變 `rss_engine` 「不看結果就標記」的行為，需要先補一個測試，鎖住「下載器拒絕時不標記」。
4. **下載器和資料庫脫鉤**：`TrackedTorrent`、`torrents_rename_file(TorrentInfo, …)`，刪掉 `session`（發現 1）。
5. **拆 `pikpak.py`** 成套件，順手抽出 `_resolve_file_id` 和 `task_hash`（發現 6）。第 4 步之後再拆，搬動的程式碼會少很多。
6. **單筆等於只有一筆的批次**：後端 `subscribe(items)`、renamer 的 `_rename`，前端的清單和 item 元件（發現 3）。
7. **型別邊界**：ORM property、`BangumiRead`、`BangumiPatch`/`SeriesPatch`、`BangumiCandidate`（發現 4）。
8. **把路由瘦身**（發現 7）。前面幾步完成後，這一步主要是搬移程式碼。

## 驗證狀態

所有行號、次數和呼叫者，都已在 HEAD `37596518` 上用 `rg`、`ast`、`difflib` 確認。`_is_regex` 沒有作用、以及 `BangumiParser` 的建構成本，這兩點有實測。「`rss_engine` 忽略下載失敗」是讀程式碼得出的，沒有寫測試重現。前端只做了靜態閱讀。所有建議都還沒有實作。

完整後端測試基準（`uv run python -m pytest src/tests -q`，在 HEAD `37596518` 上執行）：**1686 passed、2 skipped、4 xfailed、17 warnings，耗時 82.6 秒，exit 0。** 完整輸出在審查當時的暫存目錄（已不保留）。重構時可以用這個數字當作對照基準。
