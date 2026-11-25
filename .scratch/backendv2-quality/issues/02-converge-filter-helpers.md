# 收斂過濾規則與 Mikan 連結判斷的 helper

Status: ready-for-agent
Blocked by: 01

來源：`spec.md` 發現 5、`review/02_download_paths_and_filters.md` 發現 2、3、4。

- 番劇層級過濾只留一個 `excludes_by_filter(name, bangumi_filter)`，放在 `domain/`。`rss_refresh.py:193` 和 `api/v1/bangumi.py:594` 改成呼叫它。
- 全域過濾只留一個 `compile_global_filter()`，給 `request_contents.py` 和 `rss_refresh.py` 共用，同時刪掉 `_is_regex`。審查時已實測證明 `_is_regex` 沒有行為效果。
- `is_mikan_season_rss` 只留一份，採用「只看第一個連結」的語意，放在 `conf/const.py` 的 `MIKAN_SEASON_RSS_PATTERN` 旁邊。

## Comments
