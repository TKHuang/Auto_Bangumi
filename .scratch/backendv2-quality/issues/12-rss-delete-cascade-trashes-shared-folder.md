# 刪除 RSS 時，會刪掉另一個訂閱還在用的整季資料夾

Status: resolved

來源：04 的獨立審查（gpt-6.2-astra）。基準版 `955259b6` 就有這個問題，不是 04 造成的。

刪除 RSS 並勾選「刪除檔案」時，`repositories/rss.py:~131` 會找出這個 RSS 能連到的所有種子，其中包括被這個 RSS 排除、但另一個訂閱正在使用的 hash。結果另一個訂閱的整季資料夾也會被丟進垃圾桶，而它在資料庫裡的資料列還在。重現：`sh /tmp/ab-step04-QryfOv/run.sh`，兩個版本都輸出 `rss_excluded trash [['SeasonFolder']]`。

建議：串聯刪除只處理這個 RSS 自己擁有、而且不是 EXCLUDED sentinel 的種子；hash 有被這個 RSS 以外的番劇擁有時就跳過，做法和 `_match_torrents_list` 的 `get_hashes_owned_elsewhere` 一樣。先寫回歸測試。

## Answer

2026-11-25 修好，基準 `0b0b4d71`。

根因：`RSSRepository.collect_cascade_hashes` 只過濾空 hash，但 EXCLUDED sentinel 帶著真實 hash（`name=""`、`url=""` 才是空的）。所以被排除的 hash 會進到刪除清單。`tracked_with_ownership` 只看「清單外還有沒有別的種子在這個資料夾」，清單裡只有這個 hash 時，它判定資料夾歸這個種子所有，整季資料夾就被丟進垃圾桶。

修法：`collect_cascade_hashes` 加上 `state != EXCLUDED`，再用 `TorrentRepository.get_hashes_owned_elsewhere(hashes, 這個 RSS 的番劇 ID)` 去掉別的番劇也擁有的 hash，和刪除番劇的 `_match_torrents_list` 同一套規則。`_cascade_delete_files_for_rss` 不用改，`tracked_with_ownership` 拿到的就是這組 hash。

回歸測試在 `src/tests/test_api_contract/test_rss.py` 的 `TestDeleteRSSFilesOwnership`，用真的 SQLite 呼叫 `delete_rss(2, file=True)`，downloader 是 mock：

- 紅（基準）：`assert 'aaaa…' not in ['aaaa…']`，以及 `assert ['aaaa…', 'bbbb…'] == ['bbbb…']`。2 failed。
- 綠（修好）：2 passed。完整後端測試 1704 passed、2 skipped、4 xfailed（基準 1702 + 新增 2）。
- Reviewer 的 `probe.py` 在修好的 tree 上輸出 `rss_excluded trash [] move [] survivor_db_path /Old/Season 1`，基準是 `trash [['SeasonFolder']]`。
- `ruff --select F401,F841,F811,F821 src/module`：49 個，和基準一樣。

沒處理的相鄰問題：`cascade_delete` 會刪掉所有 `rss_id == 這個 RSS` 的種子資料列，就算那一列屬於別的 RSS 的番劇。這是讀程式碼的推論，沒有驗證會不會真的出現這種資料列。只影響資料庫，不影響檔案，不在這張 ticket 範圍內。

## Comments

### 2026-11-25 審查發現的後續修正

審查者（review_step05_issue12）用 `/tmp/ab-independent05-uQHZtc/probe.py` 重現兩個問題，都在 `RSSRepository` 修：

1. **`cascade_delete` 刪掉別的番劇的種子列。** 合併番劇後會出現 `(bangumi_id, rss_id) = (1, 2)`。刪 RSS 2 時這一列被刪，保留的番劇少一集；批次刪除 `[2, 1]` 時，RSS 1 再也找不到這個 hash，`deleted files []`。修法：只刪 `rss_id == id` 且 `bangumi_id` 為空或屬於本 RSS 番劇的列，其他列只把 `rss_id` 清成 NULL。
2. **URL fallback 用 `instr` 前綴比對**，subgroup `12` 會配到 `123`。現在 SQL 先篩候選，再對 `rss_link.split(",")` 精確比對。

紅：`test_repositories/test_rss.py` 三個新測試在 `ba54d834` 上全失敗（`assert [] == [('aaaa…', 1, None)]`、`assert [] == ['aaaa…']`、`assert [] == ['prefix']`）。
綠：3 passed；完整後端 1716 passed、2 skipped、4 xfailed；ruff 49。probe 輸出 `single … surviving #torrents 1`、`batch … deleted files ['a']`、`url-prefix … surviving bangumi #1 True`。

### 2026-11-25 第二輪審查（review_step07_pre_issue11）

`7144733b` 的 split 比對把網址本身的逗號當成分隔符，`?tags=anime,sub` 這種 RSS 在 `rss_link` 逐字相同時也配不到，刪除回報成功卻留下番劇與檔案。修正：整串 `rss_link` 精確相等也算命中，再加上逐段精確比對。紅：`test_cascade_url_fallback_matches_url_containing_commas` 失敗 `assert ['whole'] == []`。綠：probe `/tmp/ab-review07-0teuex/rss_review.py` 輸出 `literal-comma … sent_to_downloader ['a']`，`query-prefix` 仍保留；完整後端 1724 passed。

### 2026-11-25 第三輪（recheck_0d6a3715）

已知、不再處理的邊角：若有第三個 RSS 的網址剛好逐字等於某番劇整串 `rss_link`（例如 `A,B`），整串比對會把那個番劇算給第三個 RSS。單看字串無法分辨「清單」與「含逗號的單一網址」，基準版 `instr` 也同樣命中。另一個基準就有的：`?tags=anime` 會命中 `rss_link` 為 `?tags=anime,sub` 的舊番劇（逗號切開後的第一段相等）。兩者都只影響 `rss_id` 為空的舊資料。
