# 刪除死碼

Status: resolved

來源：`spec.md` 發現 8、`review/04_dead_code_and_size.md`。

這一步只刪除正式程式碼沒有人呼叫的符號，以及永遠不會執行的分支，不改變任何行為。

範圍：

- 兩個下載器裡協定以外、沒有呼叫者的方法：`rss_add_feed`、`rss_remove_item`、`rss_get_feeds`、`rss_set_rule`、`get_download_rule`、`remove_rule`、`add_category`、`set_category`、`add_tag`，以及 qBittorrent 的 `check_connection`。`RequestContent.check_connection` 是另一個方法，e2e 的測試替身會用到，所以保留。
- `services/search_adapter.py` 的 `AsyncSearchAdapter`。
- `rss/analyser.py` 的 `_needs_season_rss_update` 和 `_is_mikan_season_rss`。
- `services/collector.py` 的 `_is_mikan_season_rss`。
- `domain/state_machine/` 整個目錄，以及 `domain/events/` 和它的測試 `tests/test_domain/test_event_bus.py`。
- `api/v1/bangumi.py` 重新下載路由裡 `if not save_path_before and _redl_sp:` 這個永遠為假的分支。
- `CLAUDE.md` 裡「PikPak instances are cached」這句和實作不符的描述。

不在範圍內：`_is_regex` 的跳脫分支移到 02 處理，`_get_cloud_paths` 的 `hasattr` 防禦檢查移到 04 處理，因為那兩步本來就會改寫這些程式碼。

完成條件：完整後端測試和基準一致（1686 passed，扣掉被刪掉的 `test_event_bus.py` 那幾個）；每個被刪的符號用 `rg` 查都是零命中；`ruff check` 不會因為這次刪除多出未使用的 import。

## Answer

2026-11-25 完成，尚未 commit。11 個檔案，+4 / −514 行。`pikpak.py` 從 2273 行降到 2164 行。

- 完整後端測試：1677 passed、2 skipped、4 xfailed，exit 0。基準是 1686，差的 9 個剛好是被刪掉的 `test_event_bus.py`。
- 被刪的符號在 `module/`、`main.py`、`tests/` 裡 `rg` 都是零命中。`_is_mikan_season_rss` 只剩 `api/v1/bangumi.py` 那一份，交給 02 收斂。
- `ruff --select F401,F841,F811,F821` 在 `src/module` 刪除前後都是 49 個。刪除過程中產生的 3 個未使用 import 已經一併清掉。
- `module` 底下每個子模組都能正常 import。
- 用來刪方法的 AST 腳本 `drop_methods.py` 放在當時 session 的暫存目錄，沒有保留。

## Comments
