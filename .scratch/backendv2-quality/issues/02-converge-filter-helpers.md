# 收斂過濾規則與 Mikan 連結判斷的 helper

Status: resolved
Blocked by: 01

來源：`spec.md` 發現 5、`review/02_download_paths_and_filters.md` 發現 2、3、4。

- 番劇層級過濾只留一個 `excludes_by_filter(name, bangumi_filter)`，放在 `domain/`。`rss_refresh.py:193` 和 `api/v1/bangumi.py:594` 改成呼叫它。
- 全域過濾只留一個 `compile_global_filter()`，給 `request_contents.py` 和 `rss_refresh.py` 共用，同時刪掉 `_is_regex`。審查時已實測證明 `_is_regex` 沒有行為效果。
- `is_mikan_season_rss` 只留一份，採用「只看第一個連結」的語意，放在 `conf/const.py` 的 `MIKAN_SEASON_RSS_PATTERN` 旁邊。

## Comments

## Answer

三條規則各只剩一份，行為不變（範圍見下方「已知差異」）。

- 番劇過濾：`module/domain/filters.py` 的 `excludes_by_filter(name, bangumi_filter)`。空字串一律代表「不排除」。呼叫點改成它：`services/rss_engine.py`（`download_bangumi`）、`api/v1/rss.py`（待審預覽）、`scheduler/jobs/rss_refresh.py`（`_trigger_downloads`）、`api/v1/bangumi.py`（重新下載）、`services/pipeline/rss_pipeline.py`（`finalize_resolved_item`）。`RSSEngine.torrent_excluded_by_filter` 已刪除。`collector.py` 改成直接傳 `bangumi.filter`，因為 `_get_filter` 本來就會把逗號換成 `|`，先換一次是多餘的。
- 全域過濾：`compile_global_filter(rules)` 每次 refresh 只編譯一次；合併後是空字串時回傳 None。`matching_global_filters(name, rules)` 提供 `global_filter_matches`。`request_contents._get_filter` 改用 `global_filter_pattern` 和 `bangumi_filter_pattern`，三種輸入的語意不變。`_build_global_filter_pattern`、`_is_regex`、`_is_globally_filtered`、`_matching_global_filters` 已刪除。
- Mikan：`module/conf/const.py` 的 `is_mikan_season_rss`，緊鄰 `MIKAN_SEASON_RSS_PATTERN`，維持「只看第一個連結」。

### 證據

- 等價比對：`review/02_filter_equivalence.py` 原樣複製了 HEAD 39d72c54 的舊實作，用 60000 組隨機輸入和新 helper 比對。番劇過濾（三種舊寫法）、`global_filter_matches`、`_get_filter`、Mikan 判斷都是 0 個差異。全域判斷有 1 個差異，在下方說明。
- 這個腳本抓到一個差異，已經修正：全域規則是 `[""]` 時（`AB_NOT_CONTAIN=""` 會產生這個值），舊版不過濾任何東西。第一版的 `compile_global_filter` 卻會排除全部，現在改成依合併後的字串判斷。
- 測試：`uv run python -m pytest src/tests -q -p no:cacheprovider` 結果是 1686 passed, 2 skipped, 4 xfailed。baseline 1677 是在 HEAD 副本上用同一份預設設定重跑得到的。差 +9 的來源：`test_rss_refresh.py` 刪掉 7 個測舊私有函式的單元測試（`TestBuildGlobalFilterPattern` 3 個、`TestIsGloballyFiltered` 4 個），新增 `tests/test_domain/test_filters.py` 共 16 個，涵蓋原本那 7 個情境，並補上 `excludes_by_filter`、`matching_global_filters`、`is_mikan_season_rss` 的測試。整合測試原本 patch `_build_global_filter_pattern`，現在改 patch `settings.rss_parser.filter`，720p 那個案例另外檢查 `global_filter_matches == ("720",)`。
- `uvx ruff check --select F401,F841,F811,F821 src/module` 回報 49 個錯誤，和 baseline 相同。
- 用 `rg` 檢查，已找不到 `_is_regex`、`_build_global_filter_pattern`、`torrent_excluded_by_filter`、`_is_mikan_season_rss`。`replace(",", "|")` 只剩 `domain/filters.py` 和 `tests/test_e2e/conftest.py` 裡的 fake。

### 已知差異（只發生在設定裡有不合法的 regex 時）

- 有一條全域規則本身就是不合法的 regex（例如單獨一個 `[`）時，它的括號會把後面的規則吞進同一個字元類別。舊版會對不含特殊字元的規則做 `re.escape`，所以吞進去的內容不一樣，結果也可能不同。比對中 44914 組「每條規則各自合法」的規則組合是 0 個差異，唯一的差異就出在這種情況。審查時「`_is_regex` 沒有作用」的結論只對單條規則成立，對串接後的整條 pattern 不完全成立。
- 規則不合法時，`re.error` 現在會在 refresh 開始編譯時就拋出，不再等到處理第一個有 hash 的種子。兩種情況都由 `run_refresh_once` 最外層的 `except` 接住，回傳 `ok=False`。唯一的差別是：沒有任何種子要處理的那次 refresh，以前回 `ok=True`，現在回 `ok=False`。

另外發現一個 HEAD 就有的 bug，已開 `09-empty-global-filter-drops-all.md` 追蹤，這次沒有修。

### 2026-11-25 獨立審查（gpt-6.2-astra）後的修正

- 採納：全域規則串成一條 regex 時，一條規則的語法會影響下一條。例如 `["(?x)720", "#"]` 會讓所有標題都被標成待審，而且命中的規則是空的。改成每條規則各自比對，只要有一條命中就算被全域過濾，所以「被擋」和「`global_filter_matches` 不是空的」一定同時成立。`compile_global_filter` 因此刪除。refresh 層級的參數化測試涵蓋了 `["720"]`、`["(?x)720", "#"]`、`[""]` 三種設定；修正前 `(?x)` 那組會失敗。
- 同一類的舊 bug 也一起修掉：規則清單裡有空字串時（例如 `["", "720"]`），舊版會組出 `"|720"`，空的那個分支會比對到每個標題。refresh 因此把所有種子都標成待審，搜尋也會丟掉所有種子。現在空規則一律忽略，兩條路徑都補了回歸測試。
- 等價比對重跑（`review/02_filter_equivalence.py`，6 萬組樣本）：只要每條規則都是合法而且不是空的 regex，新舊兩版的差異是 0。剩下的差異只有兩種：(1) 有空規則時，舊版會全部擋掉，新版會忽略空規則；(2) 有不合法的 regex 時，新版會直接報錯，舊版有時會因為規則串接時的跳脫而碰巧沒事。
- 不採納：審查者認為「refresh 進行中清空規則後，`global_filter_matches` 仍然記錄舊規則」是 bug。這次 refresh 是用開始時拿到的那份規則決定要不要擋，把當時命中的規則記下來，資料才前後一致。舊版在同樣情況下會記錄成「被擋了，但命中的規則是空的」，反而自相矛盾。
- 完整後端測試：1690 passed、2 skipped、4 xfailed，exit 0。
