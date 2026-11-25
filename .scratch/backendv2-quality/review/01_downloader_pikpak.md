# 01 — Downloader 層與 PikPak 轉接器

範圍：`backend/src/module/services/downloader/`（`pikpak.py` 2273 行、`qbittorrent.py` 353 行、`interface.py` 198 行、`factory.py` 56 行）。基準：`main...refactor/backendv2`（HEAD `37596518`）。`pikpak.py` 在 `main` 不存在，這個分支從 0 行長到 2273 行。

## 量測

用 `ast` 列出類別和方法長度（指令見本檔最後）。`PikPakDownloader` 是單一類別，2113 行，有 59 個方法。這些方法分屬至少五種職責：

| 職責 | 方法（行號） | 約略行數 |
|---|---|---|
| 帳號登入與 token | `_AccountAuth`、`_apply_token`…`_login_locked`、`auth`、`logout`（L55–L428） | 約 260 |
| 離線任務快取與查詢 | `_get_all_tasks_cached`、`_invalidate_*`、`_find_offline_*`、`get_existing_hashes`、`get_hash_status_map`、`_normalize_task_state`（L366–L2071 分散） | 約 250 |
| 雲端檔案樹（路徑轉 id、列檔、刪空資料夾） | `_get_or_create_folder`、`_find_file_id_by_path`、`_find_file_or_folder_id_by_name`、`_list_*`、`_delete_empty_folder`（L477–L1351） | 約 600 |
| 依集數辨識檔案（解析器邏輯） | `_episode_key_for_name`、`_filter_root_files_for_task`、`_task_represents_single_file`（L1112–L1200） | 約 90 |
| 協定操作（新增、資訊、改名、刪除、搬移） | `add_torrents`、`torrents_info`、`torrents_rename_file`、`torrents_delete`、`move_torrent`、`_resolve_*` | 約 800 |

各類模式在檔案中出現的次數（`rg -c`）：`except Exception` 25 次；`task.get("file_url", "") or task.get("params", {}).get("url", "")` 這種取任務網址的寫法 12 次；`_find_file_id_by_path(` 7 次；`_find_file_or_folder_id_by_name(` 6 次；`"drive#file"` 7 次；`logger.` 138 次。

## 發現 1：下載器回頭查資料庫，同一件事有三種做法

`PikPakDownloader.__init__`（L170）接受一個可有可無的 `session: AsyncSession | None`。檔案頂端 import 了 `TorrentRepository`（L24），並在 L555、L670、L829、L1583、L1898 五個地方各自建立 repository 查詢 `pikpak_cloud_path`。「這個 hash 存在哪個雲端資料夾」這件事因此有三種取得方式：

1. 呼叫端傳入 `cloud_paths`（`torrents_info` 的參數，L693）。
2. 沒有傳入、但有 `self.session` 時，走 `_get_cloud_paths`（L665），從資料庫查。
3. `get_torrent_path`（L816）先查資料庫；查不到就呼叫 `self.torrents_info()`。但 `torrents_info` 會跳過資料庫裡沒有路徑的任務（L765–L768），所以這個退路照設計就找不到東西。

三個呼叫端各自組同一份 `cloud_paths` 對照表：`services/renamer.py:159`、`api/v1/rss.py:476`、`api/v1/bangumi.py:504`。`renamer.rename_all` 有傳這份表，`renamer.rename_bangumi`（`services/renamer.py:278` 起）沒有傳，於是兩個看起來一樣的改名流程走的是不同的取路徑方式。`interface.py:110` 的協定文件寫「PikPak 用 `cloud_paths` 避免查 DB；qBittorrent 忽略它」，也就是說 PikPak 專屬的概念滲進了共用協定。

`_get_cloud_paths` 裡還有兩個永遠成立的防禦檢查：`hasattr(repo, "get_by_hashes")`（L672）和 `isinstance(torrent_rows, dict)`（L674）。`TorrentRepository.get_by_hashes` 一定存在（`repositories/torrent.py:108`），回傳型別也固定是 `dict[str, Torrent]`。後面的逐筆退路（L680–L684）只在「一筆都沒找到」時執行，而它查的是同一批資料，所以只會多跑 N 次一定落空的查詢。

最直接的證據是改名流程。`renamer._rename_single_file`（`services/renamer.py:483`）手上已經有 `torrent_info`，裡面有 `save_path`。它卻只把 `torrent_info.hash` 傳給 `torrents_rename_file`（L544）。PikPak 收到後，第一步就是 `get_torrent_path(hash)`（`pikpak.py:1381`）回資料庫查一次路徑。這個參數的型別還被寫成 `torrent_info: Any`，其實它就是 `TorrentInfo`。

**建議做法（code judo）：** 下載器不碰資料庫。呼叫端本來就持有 torrent 列，路徑由呼叫端傳入：

```python
# interface.py
@dataclass(frozen=True)
class TrackedTorrent:
    hash: str
    save_path: str          # qBittorrent：下載資料夾；PikPak：雲端資料夾

class DownloaderProtocol(Protocol):
    async def torrents_info(self, tracked: Sequence[TrackedTorrent], status_filter: str | None = None) -> list[TorrentInfo]: ...
    async def torrents_rename_file(self, torrent: TorrentInfo, old_path: str, new_path: str) -> RenameOutcome: ...
```

做完之後可以刪掉：`self.session`、`TorrentRepository` 的 import、`_get_cloud_paths`、`get_torrent_path` 的資料庫分支和那條找不到東西的退路、`create_downloader` 的 `session` 參數，以及三個呼叫端各自組的 `cloud_paths`。`TorrentRepository` 加一個 `tracked(torrents) -> list[TrackedTorrent]`，三個呼叫端改成共用它。`_delete_existing_tasks_for_redownload`（L510）也一樣，改成由呼叫端傳入路徑。

## 發現 2：單一 2113 行類別，應依職責拆檔

這個檔案在分支裡從 0 行長到 2273 行，遠超過 1000 行的門檻。上表的五種職責之間的介面很清楚，可以拆成一個套件：

```
services/downloader/pikpak/
  __init__.py      # export PikPakDownloader
  session.py       # _AccountAuth、token 檔、登入/刷新/復原、pikpak_retry_async（約 300 行）
  cloud_fs.py      # class CloudFs：path→id、列檔、建/刪資料夾、resolve_file_id（約 600 行）
  tasks.py         # 離線任務快取、task_hash()、狀態對照、去重（約 250 行）
  adapter.py       # PikPakDownloader：只組合以上三者，實作協定（約 700 行）
```

`_episode_key_for_name`（L1126）用 `TitleParser.torrent_parser` 從檔名推集數，這屬於解析器的責任，應該移到 `domain/parser`。

## 發現 3：同一段查找邏輯在一個函式裡寫了三次

`torrents_rename_file`（L1353，150 行）裡，「先 `_find_file_id_by_path`，找不到就 `_find_file_or_folder_id_by_name`，再確認 `kind == "drive#file"`」這段在 L1394、L1403、L1428 起一模一樣地出現三次。抽成一個 helper 就能解決：

```python
async def _resolve_file_id(self, path: str) -> str | None:
    file_id = await self._find_file_id_by_path(path, warn_on_miss=False)
    if file_id:
        return file_id
    file_id, kind = await self._find_file_or_folder_id_by_name(os.path.dirname(path), os.path.basename(path))
    return file_id if kind == "drive#file" else None
```

同理，取任務網址再抽 hash 的寫法出現 12 次，應該集中成 `tasks.task_hash(task) -> str | None`。

## 發現 4：協定以外的 stub 方法沒人呼叫

`rss_add_feed`、`rss_remove_item`、`rss_get_feeds`、`rss_set_rule`、`get_download_rule`、`remove_rule`、`set_category`、`add_tag`、`check_connection` 這 9 個方法，在 `module/` 和 `main.py` 裡的呼叫次數都是 0（`rg -n "\.<name>\("`）。`add_category` 只被 `qbittorrent.py:288` 自己呼叫。`DownloaderProtocol` 也沒有宣告這些方法。PikPak 裡的 stub 共 81 行，qBittorrent 裡的共 50 行，可以整段刪除。

## 文件與實作不一致

`CLAUDE.md` 寫「Factory in factory.py (PikPak instances are cached for auth token reuse)」，但 `factory.py:18–20` 的 docstring 寫的是每次呼叫都建立新實例。發現 1 修完後，`session` 參數會消失，屆時一起更新文件。

## 使用的指令

```bash
python3 - <<'EOF'   # 在 services/downloader/ 下執行：列出類別與方法長度
import ast; t=ast.parse(open("pikpak.py").read()) ...
EOF
rg -c '_find_file_or_folder_id_by_name\(|get\("params", \{\}\)|except Exception' pikpak.py
for m in rss_add_feed ...; do rg -n "\.$m\(" module main.py | grep -v 'def ' | wc -l; done
rg -n 'async def get_by_hashes' -A12 module/repositories/torrent.py
```

驗證狀態：行號、次數、呼叫者都已在 HEAD `37596518` 上用上列指令確認。重構建議沒有實作，也沒有測試。
