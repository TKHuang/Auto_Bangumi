# 03 — Bangumi 的兩套模型與鴨子型別轉換層

範圍：`module/models/bangumi.py`（142 行，Pydantic/SQLModel DTO）、`module/domain/models/bangumi.py`（102 行，ORM）、`module/domain/bangumi_view.py`（51 行）、`repositories/bangumi.py` 的 `_apply_update_dict`。

## 現況

ORM 的 `Bangumi` 已經把標題、季數、年份、海報搬到 `Series`，並用 `path_override` 取代 `save_path`。但整個程式仍然拿舊的「扁平」DTO（`official_title`、`season`、`save_path`、`poster_link`……）當作共通語言：API、collector 的輸入、搜尋都在用它。為了讓兩種形狀能互通，系統裡出現了三層手寫的翻譯：

1. **ORM 轉扁平**：`_orm_bangumi_to_flat`（`models/bangumi.py:27`）用 17 次 `getattr(obj, "x", 預設值)` 逐欄抄。預設值和 ORM 的 `default=` 各寫一份，例如 `"720,\\d+-\\d+"` 同時出現在 `models/bangumi.py:86` 和 `domain/models/bangumi.py:73`。`_flatten_orm` 驗證器（L102）的 docstring 寫「so MagicMock objects in tests are not affected」，代表正式程式碼的形狀是為了配合測試替身而設計的。
2. **兩種都吃**：`effective_title/season/year/poster/save_path(data: Any)`（`bangumi_view.py`）用 `getattr(data, "series", None)` 判斷手上是 ORM 還是 DTO，再走不同分支。檔案開頭的 docstring 明講「These functions also accept the flat DTO」。
3. **扁平轉 ORM**：`_apply_update_dict`（`repositories/bangumi.py:40`）把扁平 dict 拆回 ORM 和 Series。`save_path` 對應到 `path_override`，`official_title` 對應到 `series.canonical_title`。如果 `series` 沒有載入，這些欄位會被**靜默丟掉**（L58–L68）。

`rg -c 'getattr\('` 顯示 `models/bangumi.py` 有 17 次、`bangumi_view.py` 有 11 次，是全後端最多的兩個檔案。整個 `module/` 有 25 個 `: Any` 標註，`services/renamer.py:485` 的 `torrent_info: Any` 也是同一種型別流失。

## 為什麼這是結構問題

一個值到底是 ORM 還是 DTO，讀程式的人要追到呼叫端才知道。而且每加一個欄位，就要同時改三層翻譯，漏改任何一層都不會報錯，因為 `getattr` 有預設值，`_apply_update_dict` 會靜默丟掉。02 提到的 `{"save_path": ...}` 寫入，就是這套翻譯讓「寫一個看起來無害的鍵」變成「永久覆寫 `path_override`」。

## 建議做法

讓型別邊界只剩一處：

- ORM `Bangumi` 直接提供 `@property`：`title`、`season`、`year`、`poster`、`save_path`，從 `self.series` 和 `self.path_override` 算出來。要求呼叫端 `selectinload(series)`，沒載入就報錯，不要退回預設值。
- API 輸出改成 `BangumiRead.from_row(row: OrmBangumi) -> BangumiRead`，明確寫出每個欄位，刪掉 `_flatten_orm`、`_orm_bangumi_to_flat`，以及為 `MagicMock` 保留的分支。
- 輸入改成兩個有型別的 patch：`BangumiPatch`（bangumi 自己的欄位）和 `SeriesPatch`（標題、季數、年份、海報）。路由負責拆分，repository 不再猜 dict 的鍵。這樣 `_apply_update_dict` 和 `_DROPPED_INTERMEDIATES` 都可以刪掉。
- `bangumi_view.effective_*` 改成只吃 ORM，或直接由上面的 property 取代。collector 和搜尋這些「還沒存進資料庫的候選番劇」改用一個獨立的 `BangumiCandidate` 型別，不再借用 API DTO。

這是本次審查裡改動範圍最大的一項，建議放在 01、02 之後做。前兩項會先減少使用扁平 DTO 的呼叫端。

## 驗證狀態

次數和行號已確認。我沒有完整列出 `effective_*` 有多少呼叫端傳 ORM、多少傳 DTO；動手前應該先用 `codegraph explore effective_save_path` 列出來。
