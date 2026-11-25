# 全域過濾規則清空時，get_torrents 會丟掉所有種子

Status: needs-triage

來源：處理 02 時發現，HEAD 39d72c54 就已經存在，02 沒有改變這個行為。

`RequestContent._get_filter(None)` 回傳 `"|".join(settings.rss_parser.filter)`。規則清單是 `[]` 時會得到 `""`。`get_torrents` 的判斷式是 `_filter is None or re.search(_filter, ...) is None`，而 `re.search("", title)` 一定會比對成功，所以每個種子都被排除。`get_torrents_with_filter` 用的是 `if _filter and ...`，同樣的情況反而不會過濾任何種子。

實測（mock settings，用 `test_request_contents.py` 的 3 筆 RSS 樣本）：`get_torrents(url)` 回傳 0 筆，`get_torrents_with_filter(url)` 回傳 3 筆都未過濾。

受影響的呼叫點（沒有傳 `_filter`）：`services/search.py:113`、`searcher/searcher.py:15`。使用者把全域過濾規則全部刪掉之後，搜尋會變成永遠沒有結果。

建議：`_get_filter(None)` 在合併後是空字串時回傳 None，和 `compile_global_filter` 的語意一致。修正時補一個回歸測試。

## Comments
