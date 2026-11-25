# 送出下載只留一個入口

Status: resolved
Blocked by: 02

來源：`spec.md` 發現 2、`review/02_download_paths_and_filters.md` 發現 1。

建一個 `submit(session, downloader, bangumi, torrents) -> SubmitResult` 和一個 `resolve_save_path(bangumi)`，讓 collector、rss_engine、rss_refresh、重新下載路由這 4 個呼叫點都改用它們。`download_bangumi` 改成回傳有型別的結果，順便刪掉 5 個 `isinstance(result, dict)` 檢查。

這一步會改變行為：`rss_engine` 目前不管下載器有沒有接受，都會把種子標成已下載。動手前要先寫一個測試，鎖住「下載器拒絕時不標記」的行為。

## Comments

## Answer

`services/download_submit.py` 是唯一送出入口。`resolve_save_path(bangumi)` 回傳 `effective_save_path(bangumi) or gen_save_path(settings.downloader.path, effective_title, effective_season)`。`submit(session, downloader, bangumi, torrents)` 呼叫 `add_torrents`，只有下載器接受時才逐一 `mark_downloaded_by_hash`，回傳 `SubmitResult(ok, save_path, submitted)`。它不 commit。

四個呼叫點都改用它：`collect_season`、`RSSEngine.download_bangumi`、`rss_refresh._trigger_downloads`、`api/v1/bangumi.py` 的 `download_torrent`。`rss_engine` 手組的 `PurePosixPath` 路徑和函式內 import 已刪掉。`download_bangumi` 改回傳 `BackfillResult(ok, message, count, all_filtered)`。`collector.py`、`api/v1/bangumi.py`、`api/v1/rss.py`、`scripts/audit_source_backfill.py` 裡讀 dict 的 `isinstance(result, dict)` 與 `"filtered out" in message` 判斷都已刪掉，改讀欄位。

兩個行為改變（其餘為純重構）：

1. `download_bangumi` 遇到下載器拒絕時回報失敗，不標記已下載，也不設 `eps_collect`。新列改成在送出前先寫入並 commit，和 `collect_season` 同順序，所以被拒絕的列保持未下載，下次 RSS refresh 會重試。
2. 重新下載路由改用 `resolve_save_path`，沒有路徑時退回 `gen_save_path`，不再傳 `""`。實際上 ORM `Bangumi` 的 `series_id` 不可為空，`effective_save_path` 只有在 `series` 為 None 時才是空的，所以這條退路很少走到。

證據：

- 紅燈（`324a3979` 上加測試）：`test_download_bangumi_rejected_by_downloader_marks_nothing` 失敗，`assert result["status"] is False` → `assert True is False`；全套 `1 failed, 1687 passed, 2 skipped, 4 xfailed`。
- 綠燈：`fix(rss)` commit 後全套 `1688 passed, 2 skipped, 4 xfailed`。
- 重構後：`uv run python -m pytest src/tests -q -p no:cacheprovider` → `1691 passed, 2 skipped, 4 xfailed`。比 baseline 多 4 個：上面的拒絕測試，加上 `test_download_submit.py` 的 3 個（接受／拒絕時的標記、沒有 series 時的路徑退路）。改寫的舊測試只有斷言 dict 形狀的 mock 與斷言。
- `uvx ruff check --select F401,F841,F811,F821 src/module` → `Found 49 errors.`（和 baseline 相同）。
- `rg -n '\.add_torrents\(' backend/src/module` → 只剩 `services/download_submit.py:48`。

