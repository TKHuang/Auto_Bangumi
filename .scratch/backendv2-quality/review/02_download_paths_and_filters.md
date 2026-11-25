# 02 — 送出下載、過濾規則、單筆與批次重複

範圍：`services/collector.py`、`services/rss_engine.py`、`scheduler/jobs/rss_refresh.py`、`services/renamer.py`、`api/v1/bangumi.py`、`network/request_contents.py`、`rss/analyser.py`。

## 發現 1：送種子給下載器有 4 個入口、3 種規則

`rg -n '\.add_torrents\('` 找到 4 個呼叫點，各自決定存檔路徑、是否檢查成功、怎麼寫回資料庫：

| 呼叫點 | 存檔路徑 | 檢查 `add_torrents` 的結果 | 寫回資料庫 |
|---|---|---|---|
| `services/collector.py:181` | `effective_save_path(b) or gen_save_path(...)` | 有，`if success:` | `mark_downloaded_by_hash` |
| `services/rss_engine.py:292` | **自己重寫一遍**：L280–L288 手動組 `PurePosixPath(root) / f"Season {n}"`，函式內還有一個 `from pathlib import PurePosixPath` | **沒有**：忽略回傳值，直接 `add_all_or_ignore` 和 `mark_downloaded_by_hash` | 有 |
| `scheduler/jobs/rss_refresh.py:213` | `effective_save_path(b) or gen_save_path(...)` | 有 | `mark_downloaded_by_hash` |
| `api/v1/bangumi.py:614`（重新下載） | `effective_save_path(b)`，**沒有** `gen_save_path` 退路，最後傳 `""` | 有 | 直接改 ORM 欄位 |

`rss_engine.download_bangumi` 不看成功與否就把種子標成已下載。如果下載器拒絕了，資料庫會說「已下載」，但實際上沒有任務；`collector` 和 `rss_refresh` 遇到同樣情況則不會標記。這是行為上的分歧，不只是寫法不同。

`api/v1/bangumi.py` 的重新下載還有一段永遠不會執行的程式碼。L606 寫 `save_path_before = _redl_sp`，L623 判斷 `if not save_path_before and _redl_sp:`。兩個變數是同一個值，條件等於 `not x and x`，永遠是假。被包在裡面的 `update_simple(bangumi.id, {"save_path": ...})` 如果真的執行，會經由 `_apply_update_dict`（`repositories/bangumi.py:55`）寫進 `path_override`，把番劇的路徑永久釘住。所以這段死碼刪掉是安全的，不該把它「修好」。

**建議做法：** 在 services 層建一個唯一的送出入口，四個呼叫點都改用它：

```python
# services/download_submit.py
@dataclass(frozen=True)
class SubmitResult:
    submitted: list[str]     # hashes
    save_path: str
    ok: bool

def resolve_save_path(bangumi: Bangumi) -> str:
    return effective_save_path(bangumi) or gen_save_path(settings.downloader.path, effective_title(bangumi), effective_season(bangumi))

async def submit(session, downloader, bangumi, torrents) -> SubmitResult:
    """送出 → 只有成功才 mark_downloaded_by_hash → 回傳結果。不 commit，交易邊界由呼叫端決定。"""
```

`RSSEngine.download_bangumi` 回傳的是沒有型別的 `dict`（`rss_engine.py:163`），呼叫端卻在 `collector.py:448、455、475、697、704` 檢查了 5 次 `isinstance(result, dict)`。改成回傳 `SubmitResult`，這 5 個檢查就能一起刪掉。

## 發現 2：番劇層級的過濾規則寫了三份

`RSSEngine.torrent_excluded_by_filter`（`rss_engine.py:150`）的 docstring 寫「Shared exclusion rule for matching, pending preview and download」，但另外兩處沒有用它，而是各自內聯一份：

- `scheduler/jobs/rss_refresh.py:193–195`：`pattern = bangumi.filter.replace(",", "|")` 然後 `re.search(...)`。
- `api/v1/bangumi.py:591–595`：同樣的 `replace(",", "|")` 加 `re.search`。

把這兩處改成呼叫 `torrent_excluded_by_filter`，並把它從 `RSSEngine` 的 staticmethod 移到 `domain/`（例如 `domain/filters.py`）。它是純函式，不屬於引擎。

## 發現 3：全域過濾規則有兩種組法，其中一個分支已證明沒有作用

- `network/request_contents.py:20`：`"|".join(settings.rss_parser.filter)`。
- `scheduler/jobs/rss_refresh.py:59–90`：`_build_global_filter_pattern` 先用 `_is_regex` 猜每條規則是不是正規表示式，不是就 `re.escape`。`_matching_global_filters` 又把同一個判斷做一次。

我用 12 萬 5828 組隨機樣本驗證：只要規則字串裡沒有 `_is_regex` 認定的特殊字元，`re.escape(s)` 和 `s` 的比對結果完全一樣（0 個差異；字母表包含 `string.printable`、全形括號、`简`、`合集`、`★`）。原因是 Python 3.7 以後的 `re.escape` 只額外跳脫空白、`#`、`&`、`~`、`-`，這些字元在一般模式下本來就是字面字元。所以 `_is_regex` 加 `re.escape` 這層猜測沒有任何效果，可以刪掉，全域規則只留一個 `compile_global_filter() -> re.Pattern | None`，兩處共用。

驗證腳本（在 `backend/` 下用 `uv run python` 執行）：

```python
meta = re.compile(r"[\\^$.*+?{}|\[\]()]")
# 產生不含 meta 字元的規則 s 和隨機目標字串 t，比較
bool(re.search(s, t, re.I)) == bool(re.search(re.escape(s), t, re.I))
# 結果：non-regex patterns tested 125828 behavior differences 0
```

## 發現 4：`_is_mikan_season_rss` 有三份，行為各不相同

- `api/v1/bangumi.py:62`：只取逗號前第一個連結再比對。
- `services/collector.py:34`：比對整串字，所以只要有任何一個連結符合就回傳真。**這份沒有任何呼叫者。**
- `rss/analyser.py:14`：比對整串字。唯一的呼叫者是 `_needs_season_rss_update`（L38），而 `_needs_season_rss_update` 本身在正式程式碼和測試裡都沒有呼叫者。

所以實際在用的只有 `bangumi.py` 那份。建議把它搬到 `conf/const.py`，放在 `MIKAN_SEASON_RSS_PATTERN` 旁邊（或放進 `mikan/`），並在名字上寫清楚是「第一個連結」的語意，另外兩份刪掉。

## 發現 5：「單筆」和「批次」各寫一套

- `SeasonCollectorService.subscribe_season`（`collector.py:236`，275 行）和 `subscribe_batch`（L513，257 行）：去掉空行和註解後，有 96 行完全相同（`difflib.SequenceMatcher`）。兩者都做同樣的事：解析 series 身份、建立 bangumi、寫入排除的 sentinel、commit、刪除舊任務、`download_bangumi`、補償回滾。差別只在批次版容許部分成功，並在批次內去重。
- `RenamerService.rename_all`（`renamer.py:137`）和 `rename_bangumi`（L278）：有 59 行完全相同。差別只在挑選要改名的種子（未改名的全部，或某一部番），以及 `rename_bangumi` 多了一個「搬到新的 Season 資料夾」的前置步驟。另外 `rename_bangumi` 沒有傳 `cloud_paths`（見 01）。

**建議做法：** 單筆就是只有一筆的批次。

```python
async def subscribe(items: list[SubscribeItem]) -> list[SubscribeOutcome]   # 唯一實作
async def subscribe_season(item):  return single_response(await subscribe([item]))
```

renamer 抽出 `_rename(db_torrents, infos) -> RenameReport`，負責第二、三階段。`rename_all` 和 `rename_bangumi` 只負責挑種子；`rename_bangumi` 在呼叫前先做搬移。

## 發現 6：排程工作帶著業務邏輯

`scheduler/jobs/rss_refresh.py`（454 行）的 `_trigger_downloads`（L146，85 行）裡有過濾、存檔路徑計算和送出下載，還在函式內 import `bangumi_view`（L181）。發現 1 的 `submit()` 完成後，這個函式應該只剩「挑出待下載的種子 → 呼叫 submit」。

## 驗證狀態

行號、重複行數、呼叫者都已在 HEAD `37596518` 上確認。`_is_regex` 沒有作用這一點已用腳本實測。「`rss_engine` 忽略失敗」是從程式碼讀出來的，我沒有寫測試去重現下載器拒絕的情境。
