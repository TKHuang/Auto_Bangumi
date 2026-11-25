# 整個資料夾的刪除／搬移：擁有權太早判斷

Status: resolved
Blocked by: 05

來源：04 的獨立審查（gpt-6.2-astra），是 04 造成的回歸。

04 之前，PikPak 會在真正把整個資料夾丟進垃圾桶或搬走的前一刻，才查資料庫確認「這個資料夾裡有沒有別的種子的檔案」。04 改成由呼叫端在呼叫下載器之前先算好 `TrackedTorrent.owns_folder`。如果在等 PikPak 回應的這段時間，另一個字幕組剛好把同一季的新種子寫進同一個資料夾，舊的判斷結果就過期了。審查重現：刪除或停用字幕組 A 時，會把字幕組 B 也在用的 `SeasonFolder` 整個丟進垃圾桶；系列改名時，會把 B 的檔案一起搬走，但 B 在資料庫裡的路徑還是舊的。基準版這三種情況都會保護資料夾。重現腳本：`sh /tmp/ab-step04-QryfOv/run.sh`。

建議：擁有權改在「真的要動整個資料夾的那一刻」才判斷。例如由呼叫端傳入一個 async 判斷函式（`folder_is_ours(path) -> bool`，背後查 `TorrentRepository`），PikPak 在動整個資料夾前才呼叫它。這樣下載器仍然不 import 資料庫，判斷時間點也和 04 之前一樣。要等 05 把 `pikpak.py` 拆完後，再在新的檔案結構上修，並補一個會重現這個競態的回歸測試。

## Comments

### Sketch (before code, base a2f3d5ad)

Trace: two PikPak paths act on a whole folder. `torrents_delete` → `_cleanup_entire_save_path_if_safe` trashes `save_path` when `tracked.owns_folder`. `move_torrent` collects every file in `save_path` when the torrent's file is not found by name, guarded by `owns_folder`. Before 04 both points called `TorrentRepository.path_shared_with_others(path, hashes)` (delete also required `bangumi_id`) at that moment. 04 moved the query into `tracked_with_ownership`, which every `torrents_delete` / `move_torrent` caller (14 call sites) runs before the downloader call. Between the two, PikPak awaits `ensure_valid_token`, task listing and task deletion (delete) or `get_or_create_folder` and `torrents_info` (move), so a row another subscription commits there is missed.

Shape A (rejected): a separate `owns_folder: Callable[[str], Awaitable[bool]]` parameter on `torrents_delete` and `move_torrent`. Every call site changes, and nothing ties the check to the hashes the call acts on, so a caller can pass a check built for other hashes.

Shape B (picked): `tracked_with_ownership(hashes)` returns one value that holds both the save paths and the check, built for exactly `hashes`:

```python
# domain/value_objects.py
@dataclass(frozen=True)
class TrackedTorrent:            # owns_folder field deleted
    hash: str
    save_path: str

@dataclass(frozen=True)
class OwnedTorrents:
    """The torrents one delete or move acts on."""
    torrents: Sequence[TrackedTorrent]
    owns_folder: Callable[[TrackedTorrent], Awaitable[bool]]   # asked right before a whole-folder action

# interface.py
async def torrents_delete(self, hashes, tracked: OwnedTorrents, delete_files=True) -> bool
async def move_torrent(self, hashes, tracked: OwnedTorrents, new_location) -> list[str] | None

# repositories/torrent.py
async def tracked_with_ownership(self, hashes) -> OwnedTorrents
    # torrents: same rows as today. owns_folder(t): t's row belongs to a bangumi
    # and not await self.path_shared_with_others(t.save_path, hashes), queried when called.
```

Why B: the check and the list come from one call for one set of hashes, so they cannot disagree. Callers do not change, so collector and renamer keep their lines. PikPak still imports no database code; it awaits the caller's check at the point it used to query. qBittorrent ignores the value. `bangumi_id` is read when the value is built: it is not the racy part, and reading it then saves one query per hash. The 04 sketch rejected callbacks for every read; this one is the single read whose answer can change while PikPak works.

Regression tests: drive the real routes (`delete_rule`, `disable_rule`, `patch_series` → `rename_bangumi`) with a real SQLite DB and a PikPak adapter whose cloud calls are mocks. A second session commits subtitle group B's row into the same Season folder from inside the mocked `ensure_valid_token` (delete, disable) or `get_or_create_folder` (move), as the reviewer's probe did. Assert the folder is not trashed and B's files are not moved.

## Answer

形狀和草圖一致（Shape B）。`TorrentRepository.tracked_with_ownership(hashes)` 改回傳 `OwnedTorrents(torrents, owns_folder)`。`owns_folder(torrent)` 被 await 時才查 `path_shared_with_others(torrent.save_path, hashes)`，PikPak 在 `_cleanup_entire_save_path_if_safe` 丟垃圾桶前、`move_torrent` 收集整個資料夾的檔案前才問它，和 04 之前查資料庫的位置相同。`TrackedTorrent.owns_folder` 欄位已刪。下載器仍然不 import 資料庫（`rg -n 'TorrentRepository|AsyncSession|sqlalchemy|self\.session' backend/src/module/services/downloader` 無結果），qBittorrent 不看這個值。

呼叫端：14 個 `torrents_delete` / `move_torrent` 呼叫點都不用改，因為它們本來就把 `tracked_with_ownership` 的結果直接傳進去。只有 collector 的 `_tracked_for_rollback` 在讀取失敗時改回傳「沒有種子、不擁有任何資料夾」的 `OwnedTorrents`。renamer 沒有改。

`bangumi_id` 條件在建立時就讀好（這部分不會被另一個訂閱改變），只有「有沒有別人的種子在這個資料夾」是被呼叫時才查。

證據（`backend/src/tests/test_services/test_pikpak_folder_ownership.py`，走真的路由和真的 SQLite 檔案，另一個 session 在 PikPak 呼叫中途 commit 字幕組 B 的列，和審查者的 probe 相同時間點）：

- Red（a2f3d5ad 上，只加測試）：
  - `test_delete_keeps_folder_another_group_saved_into_meanwhile[delete_rule]`、`[disable_rule]`：`AssertionError: Expected delete_to_trash to not have been awaited. Awaited 1 times.`
  - `test_series_rename_does_not_move_files_another_group_saved_meanwhile`：`AssertionError: Expected file_batch_move to not have been awaited. Awaited 1 times.`
  - 對照組（沒有 B 時資料夾照樣被刪或搬）3 個通過。`3 failed, 3 passed`。
- Green（修正後）：`6 passed`。另加 repository 測試 `test_ownership_sees_a_torrent_saved_into_the_folder_after_it_was_built`：同一個 `OwnedTorrents`，B 寫入前回 True，寫入後回 False。
- 全部：`uv run python -m pytest src/tests -q -p no:cacheprovider` → `1712 passed, 2 skipped, 4 xfailed`（基準 1705 + 新增 7）。
- `uvx ruff check --select F401,F841,F811,F821 src/module` → `Found 49 errors.`（和基準相同）。

改寫的舊測試只換了傳入的形狀：`test_pikpak.py` 的刪除和搬移改用 `owned(...)`（固定回答的檢查），repository、rss 契約、collector 回滾測試改成 await `owns_folder` 後再比對，原本的可觀察斷言都保留。

仍有的窗口（推論，沒有測）：判斷和實際丟垃圾桶／搬移之間還隔一個 PikPak 呼叫（`find_file_id_by_path`，或搬移時的 `list_all_file_ids_in_folder` 到 `file_batch_move`）。沒有鎖就無法完全關掉，這和 04 之前一樣。
