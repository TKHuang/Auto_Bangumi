# 04 — 死碼清單與檔案大小

## 死碼（正式程式碼零呼叫者）

每一項都用 `rg` 確認過，在 `module/` 和 `main.py` 裡沒有呼叫者；標「連測試都沒有」的，在 `tests/` 裡也沒有。

| 項目 | 位置 | 行數 | 備註 |
|---|---|---|---|
| 9 個 stub／協定外方法 | `pikpak.py:2173–2275`、`qbittorrent.py` 對應方法 | 81 + 50 | 見 01 發現 4 |
| `AsyncSearchAdapter` | `services/search_adapter.py:15` | 約 45 | 連測試都沒有；同檔的 `AsyncRSSAnalyserAdapter` 仍被 `api/v1/rss.py` 使用 |
| `_needs_season_rss_update`、analyser 的 `_is_mikan_season_rss` | `rss/analyser.py:14、38` | 約 25 | 連測試都沒有 |
| collector 的 `_is_mikan_season_rss` | `services/collector.py:34` | 15 | 定義了但沒有呼叫 |
| `domain/state_machine/` | `__init__.py` | 3 | 內容只有 `"""State machine module - deprecated."""` |
| `domain/events/`（`EventBus`） | `bus.py` | 54 | 只有 `tests/test_domain/test_event_bus.py` 在用 |
| `_is_regex` 的跳脫分支 | `rss_refresh.py:70` | 約 10 | 已證明沒有行為效果，見 02 發現 3 |
| `_get_cloud_paths` 的 `hasattr`/`isinstance` 與逐筆退路 | `pikpak.py:672–684` | 約 12 | 見 01 發現 1 |
| `if not save_path_before and _redl_sp:` | `api/v1/bangumi.py:623` | 2 | 條件永遠為假，見 02 發現 1 |

合計約 300 行可以直接刪掉，不影響行為。建議當作第一個 commit 處理：先減法，後面的重構才會在比較小的基礎上進行。

## 檔案大小

三個檔案在這個分支裡從 0 行長到超過 1000 行，依規則都是「推定阻擋」：

- **`services/downloader/pikpak.py`，2273 行。** 沒有足以豁免的理由，拆法見 01 發現 2。
- **`domain/parser/analyser/bangumi_parser.py`，1537 行。** 單一類別 `BangumiParser`，1518 行，28 個方法。它是內聚的解析器，方法之間共用同一份括號和 token 狀態，所以拆檔的必要性比 PikPak 低，可以考慮豁免。但 `__init__`（L33）有 239 行，每次建立實例都要編譯 71 個 `re.compile`。`raw_parser.py:44`、`torrent_parser.py:86`、`rss/analyser.py:32` 每次解析都會 `BangumiParser()`。實測建立實例約 8.8 µs，重複使用同一個實例解析一次約 40.4 µs（`timeit`，2000 次）。拜 `re` 的快取之賜，效能影響很小，所以這不是效能問題，是結構問題：這些正規表示式是常數，應該移到 module 層級的 `patterns.py`，`__init__` 就會消失，檔案也會縮到 1300 行左右。另外 `TitleParser.torrent_parser → torrent_parser() → BangumiParser().parse` 這三層包裝，以及 `raw_parser` docstring 裡的「for backward compatibility」，也值得檢查還有沒有必要。
- **`webui/src/components/ab-rss-recreate.vue`，1004 行。** 拆法見 05。

接近門檻、而且主要由業務邏輯撐大的檔案：`api/v1/bangumi.py`（900 行），檔內建立 repository 28 次、`session.commit()` 13 次、下載器呼叫 13 次；`api/v1/rss.py`（817 行），其中 `add_rss` 一個路由函式就有 174 行；`services/renamer.py`（830 行）；`services/collector.py`（769 行）。路由層應該只負責解析請求和組回應。`_activate_pending_bangumi_locked`（`bangumi.py:680`）、`download_torrent`（L564）、`add_rss` 的主體應該搬到 services 層。

## 使用的指令

```bash
git diff --numstat main...HEAD -- backend/src/module webui/src | grep -v tests   # 220 files +23703 -4016
for f in api/v1/bangumi.py api/v1/rss.py; do rg -c 'Repository\(' $f; rg -c 'session.commit\(\)' $f; done
uv run python -c 'timeit BangumiParser() / p.parse(t)'
```
