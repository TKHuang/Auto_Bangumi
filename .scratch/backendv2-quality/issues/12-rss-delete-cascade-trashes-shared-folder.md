# 刪除 RSS 時，會刪掉另一個訂閱還在用的整季資料夾

Status: ready-for-agent

來源：04 的獨立審查（gpt-6.2-astra）。基準版 `955259b6` 就有這個問題，不是 04 造成的。

刪除 RSS 並勾選「刪除檔案」時，`repositories/rss.py:~131` 會找出這個 RSS 能連到的所有種子，其中包括被這個 RSS 排除、但另一個訂閱正在使用的 hash。結果另一個訂閱的整季資料夾也會被丟進垃圾桶，而它在資料庫裡的資料列還在。重現：`sh /tmp/ab-step04-QryfOv/run.sh`，兩個版本都輸出 `rss_excluded trash [['SeasonFolder']]`。

建議：串聯刪除只處理這個 RSS 自己擁有、而且不是 EXCLUDED sentinel 的種子；hash 有被這個 RSS 以外的番劇擁有時就跳過，做法和 `_match_torrents_list` 的 `get_hashes_owned_elsewhere` 一樣。先寫回歸測試。

## Comments
