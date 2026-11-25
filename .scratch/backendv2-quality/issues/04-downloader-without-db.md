# 讓下載器不碰資料庫

Status: resolved
Blocked by: 03

來源：`spec.md` 發現 1、`review/01_downloader_pikpak.md` 發現 1。

改由呼叫端傳入 `TrackedTorrent(hash, save_path)`，`torrents_rename_file` 直接收 `TorrentInfo`。刪掉 `PikPakDownloader.session`、`_get_cloud_paths`（連同它的 `hasattr`/`isinstance` 檢查）、`get_torrent_path` 的資料庫分支、`create_downloader` 的 `session` 參數，以及三份 `cloud_paths` 對照表。

## Comments

### 2026-11-25 獨立審查（gpt-6.2-astra）後的處理

- 已修正（`fix(downloader)` commit）：qBittorrent 搬移後不再把本機路徑寫進 `pikpak_cloud_path`，`move_torrent` 改成回傳 `[]`，表示「這個下載器自己記路徑，沒有東西要記」。之前切回 PikPak 後，可能會照著本機路徑把無關的雲端資料夾刪掉。
- 已修正：同一個 hash 由另一個訂閱下載時，`rename_bangumi` 改回讀取 `get_by_hash` 會選中的那一列（有路徑的那一列），所以不會漏改那一集。這個回歸是我在 brief 裡要求「用自己的列」造成的。
- 兩項都先寫測試確認失敗再修正；審查者的 `shared.py` 和 `switch.py` 重現腳本都回到基準版的行為。
- 待修：整個資料夾的擁有權判斷時間太早，見 11 號 ticket，要等 05 完成後再修。
- 既有問題：刪除 RSS 的串聯刪除會刪掉共用的資料夾，見 12 號 ticket。

### Sketch (before code, base 94624f78)

Trace: PikPak reads the DB in six protocol paths, not only the three in the review. `add_torrents` (redownload check, path per hash), `torrents_info`, `torrents_rename_file` (via `get_torrent_path`), `torrents_delete` (path per hash, plus `bangumi_id` and `path_shared_with_others` before trashing a whole folder), `move_torrent` (path per hash, `path_shared_with_others`, and a DB **write** of the new path after the move), `get_hash_status_map` (path per task). Every one of these reads uses `get_by_hash`/`get_by_hashes`, which pick the preferred row per hash.

Shape A (picked):

```python
# interface.py
@dataclass(frozen=True)
class TrackedTorrent:
    hash: str
    save_path: str
    owns_folder: bool = False   # no torrent outside this request can have files in save_path

class DownloaderProtocol(Protocol):
    async def add_torrents(self, urls=None, save_path=None, torrent_files=None,
                           tracked: Sequence[TrackedTorrent] = ()) -> bool: ...
    async def torrents_info(self, tracked: Sequence[TrackedTorrent],
                            status_filter=None, category=None, tag=None) -> list[TorrentInfo]: ...
    async def torrents_rename_file(self, torrent: TorrentInfo, old_path, new_path) -> RenameOutcome: ...
    async def torrents_delete(self, hashes: list[str], tracked: Sequence[TrackedTorrent],
                              delete_files=True) -> bool: ...
    async def move_torrent(self, hashes: list[str], tracked: Sequence[TrackedTorrent],
                           new_location: str) -> list[str] | None: ...   # hashes moved; None = failed
    async def get_hash_status_map(self, tracked: Sequence[TrackedTorrent], category=None) -> dict[str, str]: ...
    # get_torrent_path: removed (no caller outside PikPak; qBittorrent's copy had none either)

# repositories/torrent.py
class TorrentRepository:
    @staticmethod
    def tracked(torrents: Iterable[Torrent]) -> list[TrackedTorrent]: ...        # rows -> value objects, no query
    async def tracked_by_hashes(self, hashes) -> list[TrackedTorrent]: ...       # get_by_hashes, same row choice as get_by_hash
    async def tracked_with_ownership(self, hashes) -> list[TrackedTorrent]: ...  # + owns_folder for delete/move
    async def record_moved(self, hashes, save_path) -> None: ...                 # the write move_torrent used to do
```

Shape B (rejected): pass a lookup object or callback (`path_for(hash)`, `folder_shared(path, hashes)`) into the downloader. The DB reads stay inside downloader calls, so the session sharing between scheduler jobs stays, and the downloader still decides when to query.

Why A: each piece of state has one owner. The caller reads rows once; the downloader only reads value objects. `cloud_paths` and the session branch collapse into one input, and qBittorrent ignores `tracked`. `owns_folder` folds the two DB guards PikPak checked before trashing or moving a whole folder into one bit the caller computes. `move_torrent` returns the moved hashes, so the caller records the new path for exactly the hashes PikPak recorded before.

Caller mapping. Exact where the old code queried by hash. renamer `rename_all`, `rename_bangumi`, rss `get_torrent`, and bangumi `get_torrent_status` use `tracked(rows)` on the rows they already hold. The collector pre-filter, `submit`, completion-status, and every delete and move use `tracked_by_hashes` or `tracked_with_ownership`, which reproduce `get_by_hash`'s row choice.

Deleted in PikPak: `session`, the `TorrentRepository` import, `_get_cloud_paths`, `get_torrent_path`, `_delete_single_torrent` (no caller), the `torrents_info()` loop in `torrents_delete` for hashes without a task (it only lists tasks, so it never matches), and the session write in `move_torrent`. `create_downloader` loses `session`.

## Answer

下載器不再讀寫資料庫。呼叫端把每個 torrent 的存放路徑做成 `TrackedTorrent(hash, save_path, owns_folder)`（`domain/value_objects.py`）傳進去。放在 domain 層，是因為 `repositories/torrent.py` 若從 `services.downloader` import，會經過 `services/__init__` → `renamer` → `repositories` 造成循環 import。

形狀和草圖一致，只多了兩點，原因都來自程式碼：

1. `owns_folder`。草圖原本只有 `(hash, save_path)`，但 PikPak 在刪除與搬移前會先查 DB 判斷「整個資料夾能不能動」（`bangumi_id` 不為空、`path_shared_with_others` 為否）。這個判斷改由 `TorrentRepository.tracked_with_ownership(hashes)` 在呼叫端算好。
2. `move_torrent` 回傳搬走的 hash（失敗為 `None`）。PikPak 以前在搬移後自己寫 `pikpak_cloud_path`；現在由呼叫端用 `TorrentRepository.record_moved(moved, path)` 寫，寫的列與以前相同（`get_by_hash` 選的那一列）。

呼叫端對照（`tracked_by_hashes` / `tracked_with_ownership` 都經 `get_by_hashes`，選列規則和舊的 `get_by_hash` 相同，而且都在 PikPak 以前查詢的同一時間點查，所以讀到的 DB 狀態相同）：

- `TorrentRepository.tracked(rows)`：`renamer.rename_all`、`renamer.rename_bangumi`（以前沒傳，現在和 `rename_all` 一樣傳自己的列）、`api/v1/rss.py get_torrent`、`api/v1/bangumi.py get_torrent_status`。三份手組的 `cloud_paths` 已刪。
- `tracked_by_hashes`：collector 的「已在下載器」預先過濾、`download_submit.submit`（重新下載檢查）、`/bangumi/completion-status`。
- `tracked_with_ownership`：所有 `torrents_delete`（bangumi 4 個路由、重新下載路由、rss 串聯刪除、collector 5 處）與 `move_torrent`（`update_rule`、`rename_bangumi`）。collector 的 3 個回滾點經 `_tracked_for_rollback`：失敗的交易可能拒絕讀取，此時仍刪除下載器任務，只是不做資料夾清理（以前在這種情況下 PikPak 會在刪完任務後於 DB 查詢時拋錯，效果相同）。

PikPak 刪除：`self.session`、`TorrentRepository` import、`_get_cloud_paths`（連同 `hasattr`/`isinstance`）、`get_torrent_path`、`_delete_single_torrent`、`_find_offline_tasks`、`torrents_delete` 內永遠找不到東西的 `torrents_info()` 迴圈、`move_torrent` 的 DB 寫入。`create_downloader` 不再收 `session`，20 個呼叫點已更新。協定也刪掉 `get_torrent_path`（只有 PikPak 自己呼叫，qBittorrent 的版本沒有呼叫者）。

證據：

- Baseline（`git archive 94624f78` 的乾淨副本）：`1694 passed, 2 skipped, 4 xfailed`；ruff `Found 49 errors.`。
- 第一個 commit（只刪 PikPak 不可達程式碼）在乾淨副本上：`1694 passed, 2 skipped, 4 xfailed`。
- 完成後：`uv run python -m pytest src/tests -q -p no:cacheprovider` → `1701 passed, 2 skipped, 4 xfailed`。+7：`test_pikpak.py` 的 `batch_lookup` 參數化只剩一個（逐筆 fallback 已不存在，−1）；新增 PikPak 重新下載檢查 2 個、`TestTrackedTorrents` 5 個（含 `owns_folder` 與 `record_moved`）、collector 回滾 1 個。改寫的舊測試只有注入 session／`cloud_paths`／mock repository 的部分，以及斷言舊呼叫形狀的 mock；每個測試原本的可觀察斷言都保留（`path_shared_with_others` 的參數斷言移到 repository 測試）。
- `uvx ruff check --select F401,F841,F811,F821 src/module` → `Found 49 errors.`。
- `rg -n 'TorrentRepository|AsyncSession|self\.session' backend/src/module/services/downloader` 無結果；`rg -n 'cloud_paths' backend/src/module` 無結果。

可能改變行為的地方（測試都沒覆蓋到，推論）：

- 同一 hash 掛在兩個 bangumi 底下、路徑不同時，`rename_bangumi` 現在用自己 bangumi 的列，不再用 `get_by_hash` 偏好的那一列。
- qBittorrent 的 `move_torrent` 回傳全部 hash，所以 qBittorrent 的列在搬移後也會更新 `pikpak_cloud_path`（以前不更新，維持舊路徑）。qBittorrent 不讀這個欄位。
- `owns_folder` 把刪除的 `bangumi_id` 條件也套到搬移上。只有「沒有 bangumi 卻有路徑」的列會受影響，目前沒有寫入路徑會產生這種列。
- `torrents_delete` 不再在第二輪整資料夾清理前呼叫 `torrents_info()`，所以不會先清 pikpakapi 的 path→id 快取。第二輪與第一輪的輸入相同，只會對已丟進垃圾桶的資料夾再呼叫一次 `delete_to_trash`（錯誤會被吞掉）。

