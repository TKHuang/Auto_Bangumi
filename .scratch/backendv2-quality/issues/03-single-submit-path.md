# 送出下載只留一個入口

Status: ready-for-agent
Blocked by: 02

來源：`spec.md` 發現 2、`review/02_download_paths_and_filters.md` 發現 1。

建一個 `submit(session, downloader, bangumi, torrents) -> SubmitResult` 和一個 `resolve_save_path(bangumi)`，讓 collector、rss_engine、rss_refresh、重新下載路由這 4 個呼叫點都改用它們。`download_bangumi` 改成回傳有型別的結果，順便刪掉 5 個 `isinstance(result, dict)` 檢查。

這一步會改變行為：`rss_engine` 目前不管下載器有沒有接受，都會把種子標成已下載。動手前要先寫一個測試，鎖住「下載器拒絕時不標記」的行為。

## Comments
