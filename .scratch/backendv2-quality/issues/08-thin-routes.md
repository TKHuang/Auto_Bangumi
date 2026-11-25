# 讓路由變薄

Status: ready-for-agent
Blocked by: 07

來源：`spec.md` 發現 7、`review/04_dead_code_and_size.md`。

把 `add_rss`、`download_torrent`、`_activate_pending_bangumi_locked` 等路由的主體搬到 services 層，路由只負責解析請求、組回應。

## Comments
