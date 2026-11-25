# 把 pikpak.py 拆成套件

Status: resolved
Blocked by: 04

來源：`spec.md` 發現 6、`review/01_downloader_pikpak.md` 發現 2、3。

拆成 `pikpak/` 套件，內含 `session.py`、`cloud_fs.py`、`tasks.py`、`adapter.py`。同時抽出 `_resolve_file_id`（目前重複 3 次）和 `task_hash`（目前重複 12 次）。`_episode_key_for_name` 移到 `domain/parser`。

## Comments

## Answer

`services/downloader/pikpak.py`（1965 行，一個類別）拆成 `services/downloader/pikpak/` 套件，每個檔案只做一件事，行為不變。`PikPakDownloader` 改為組合三個物件，而不是繼承 mixin：

| 檔案 | 行數 | 內容 |
|---|---|---|
| `__init__.py` | 5 | 只匯出 `PikPakDownloader`（`factory.py` 與 `test_downloader_factory.py` 的 patch 目標不變） |
| `session.py` | 289 | `_AccountAuth`／`_ACCOUNT`、token 檔、`PikPakSession`（`client`、`token_expires_at`、`ensure_valid_token`、`recover_revoked_session`、登入冷卻）、`pikpak_retry_async` |
| `cloud_fs.py` | 486 | `CloudFs(client)`：path→id、按名稱查找、`resolve_file_id`、遞迴與單層列檔、收集檔案 id、建資料夾、刪空資料夾、清 path 快取 |
| `tasks.py` | 314 | `extract_hash`、`task_hash`、`outranks`、phase→state 對照、`OfflineTasks(session)`（快取、`delete`、`file_id_for`）、`normalize_task_state`、`resolve_task_files` |
| `adapter.py` | 854 | `PikPakDownloader`：協定方法，組合以上三者 |

另有 `domain/parser/episode.py`（59 行）：`episode_key_for_name`。它只做字串解析（regex 加 `TitleParser.torrent_parser`），所以移出下載器。

和建議的配置相比有兩處調整，原因都來自程式碼：

1. 「任務對應哪些雲端檔案」（`resolve_task_files` 及其輔助函式，約 150 行）放進 `tasks.py`。它的輸入是任務 dict，只透過傳入的 `CloudFs` 列檔，`torrents_info` 與 `get_hash_status_map` 都用它。放在 adapter 會讓 adapter 接近 1000 行。
2. 去重不只 `task_hash`，還有同一 hash 多個任務時「保留較好狀態」的比較（`torrents_info` 與 `get_hash_status_map` 各寫一次 `_TASK_STATE_PRIORITY.get(..., 99) < ...`），抽成 `tasks.outranks(state, other)`。

刪除：`_find_offline_task_id`（無呼叫者）、`API_TIMEOUT_SECONDS`（無人讀取）、`self._password`（存了但從未讀取）、三個函式內的 `import time`。`LOGIN_COOLDOWN_SECONDS` 由類別屬性改為 `session.py` 的模組常數。

`task_hash` 重複次數：ticket 寫 12 次是 step 01／04 之前的數字。base `616a9b5d` 還剩 7 處（其中 1 處在已刪的 `_find_offline_task_id`），其餘 6 處都改用 `task_hash`。因 `extract_hash` 兩條分支都回傳小寫，原本在結果上再呼叫的 `.lower()` 是恆等運算，一併拿掉。

測試只改「去哪裡找名稱」，斷言全部保留：

- patch 字串：`pikpak.PikPakApi`／`TOKEN_FILE`／`asyncio.sleep` → `pikpak.session.*`；`httpx.AsyncClient` → `pikpak.adapter.httpx.AsyncClient`；`_resolve_task_files` → `pikpak.adapter.resolve_task_files`。
- 實例屬性：`_token_expires_at`、`_ensure_valid_token`、`_recover_revoked_session`、`_username` → `_session.*`；八個雲端檔案方法 → `_fs.*`；`_get_all_tasks_cached`／`_delete_tasks_direct` → `_tasks.get_all`／`_tasks.delete`；`_extract_hash`、`MAGNET_HASH_PATTERN`、`_ACCOUNT` → `tasks`／`session` 模組。
- `test_startup_migrate.py` 探測用的 logger 名稱改為實際發出「PikPak login failed」的 `module.services.downloader.pikpak.session`。

證據：

- Base `616a9b5d`：`uv run python -m pytest src/tests -q -p no:cacheprovider` → `1701 passed, 2 skipped, 4 xfailed`；ruff `Found 49 errors.`。
- 完成後：`1702 passed, 2 skipped, 4 xfailed`。+1 是 `test_rename_file_never_renames_a_folder_found_by_name`：rename 的三處查找原本有「名稱比到資料夾就不算」這條分支，沒有測試覆蓋。把 `resolve_file_id` 的 kind 檢查拿掉後這個測試會失敗（已實測）。`task_hash` 的 `params.url` 備援與 `outranks` 已由既有的 `test_task_views_preserve_untracked_states_and_filter_before_dedup` 釘住：把備援拿掉時它會失敗（已實測），所以沒有另加單元測試。
- `uvx ruff check --select F401,F841,F811,F821 src/module` → `Found 49 errors.`，套件本身 `ruff check --select F` 無錯誤。
- `rg -n 'get\("params", \{\}\)\.get\("url"' backend/src/module` → 只剩 `pikpak/tasks.py` 的 `task_hash`。
- 每次 commit 後都跑了 `test_pikpak.py`（67 個，最後一個 commit 為 68 個）與 `test_downloader_factory.py`，皆通過。途中曾因全域取代把 `test_ensure_valid_token_*` 改成 `testensure_*`，造成收集數從 67 掉到 64；已在同一個 commit 修正，比對過收集清單。

可觀察的差異（推論，測試未涵蓋）：logger 名稱從 `module.services.downloader.pikpak` 變成其子 logger（`.session`、`.cloud_fs`、`.tasks`、`.adapter`）。子 logger 會傳遞到父 logger，而且專案的日誌格式不含 `%(name)s`，所以使用者看到的日誌內容不變。
