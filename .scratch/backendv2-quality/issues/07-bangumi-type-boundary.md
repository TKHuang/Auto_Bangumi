# Bangumi 型別邊界

Status: resolved
Blocked by: 04, 06

來源：`spec.md` 發現 4、`review/03_bangumi_model_boundary.md`。

- ORM 直接提供 `title`、`season`、`year`、`poster`、`save_path` 等 property。
- 輸出改用 `BangumiRead.from_row`，輸入改用 `BangumiPatch` 和 `SeriesPatch`；還沒存進資料庫的候選番劇改用 `BangumiCandidate`。
- 刪掉 `_orm_bangumi_to_flat`、`_flatten_orm`、`_apply_update_dict`，以及接受 `Any` 的 `effective_*`。

動手前先用 `codegraph explore effective_save_path` 列出所有呼叫端。

## Comments

### 動手前：`effective_*` 的呼叫端（base `94986fc2`）

這個 worktree 沒有 `.codegraph/` 索引（`codegraph explore` 回報不可用，索引由使用者決定），所以改用 `rg -n 'effective_(title|season|year|poster|save_path)\('` 列出。每一處都追到值的來源。

傳 ORM `Bangumi`（都是 repository 讀出來的列，`selectinload(series)`）：

- `api/v1/bangumi.py`：52（`_poster_needs_refresh`）、206–207、266（`update_rule`）、291（`delete_rule`）、373（`disable_rule`）、450（`enable_rule`）、806（`list_rename_conflicts`）、887（`backfill_source`）
- `api/v1/rss.py`：111（`find_conflicting_mikan_subscription` 的結果）、727–736（`/rss/aggregate/pending`）
- `services/bangumi_merge.py`：39–41
- `services/poster.py`：104–105
- `services/renamer.py`：446–447、524、589–590、716–717
- `services/collector.py`：440（`get_by_rss` 的列）
- `models/bangumi.py`：34–39（`_orm_bangumi_to_flat`）

傳扁平 DTO（WebUI 送來或 parser 產生，還沒存進資料庫）：

- `services/collector.py`：124（`_resolve_rss_id`）、177、186、187（`_insert`）、249–250（`collect_season`，來自 `/rss/collect`，WebUI 會先拿掉 `id`）、456（`item.data`）、545、555（`subscribe_season`）

兩種都收：

- `services/download_submit.py:38–41` `resolve_save_path`：`rss_engine`、`rss_refresh`、`/bangumi/download_torrent` 傳 ORM；`collect_season` 傳 DTO。

### 型別草稿

```python
# domain/models/bangumi.py（ORM）
class Bangumi(Base, ...):
    @property
    def title(self) -> str: ...            # series.canonical_title or ""
    @property
    def season(self) -> int: ...           # series.season，None 時為 1
    @property
    def year(self) -> int | None: ...      # series.year
    @property
    def poster(self) -> str | None: ...    # series.poster_url
    @property
    def save_path(self) -> str: ...        # path_override or <root_path>/Season N

# models/bangumi.py（wire 形狀）
class _BangumiFields(SQLModel): ...        # 今天扁平 DTO 的欄位，順序不變
class BangumiCandidate(_BangumiFields): ...  # 還沒存進資料庫的番劇：parser、analyser、search、collector 輸入
class BangumiRead(_BangumiFields):
    @classmethod
    def from_row(cls, row: Bangumi) -> "BangumiRead": ...
class BangumiUpdate(SQLModel): ...         # PATCH body，不變

# repositories/bangumi.py
class BangumiPatch(BaseModel): ...         # bangumi 自己的欄位（含 path_override），只寫有設定的欄位
class SeriesPatch(BaseModel): ...          # canonical_title, season, year, poster_url
BangumiRepository.update_simple(id, patch: BangumiPatch | None = None, series: SeriesPatch | None = None)
BangumiRepository.update(id, expected_version, patch=..., series=...)

# services/download_submit.py
submit(session, downloader, save_path: str, torrents)   # 呼叫端自己算 save_path
resolve_save_path(bangumi: Bangumi) -> str             # 只收 ORM
candidate_save_path(data: BangumiCandidate) -> str     # collect_season 用
```

`BangumiCandidate` 的決定：沿用扁平 DTO、改名，不另外設計新型別。理由：`/rss/analysis`、`/rss/recreate`、搜尋 SSE 會把它原樣送給 WebUI，WebUI 再原樣送回 `/rss/subscribe`、`/rss/collect`。它的 JSON 就是 API 合約（包含 `torrent_count: 0`、`completed_count: null`），換成新欄位集合會改到 WebUI 看到的形狀。`BangumiRead` 和它共用同一組欄位（同一個 base），因為 WebUI 用同一個 `BangumiAPI` 型別讀兩者；分成兩個 class 是為了讓「從資料庫列來的」和「還沒存的」在型別上分開，`from_row` 只在 `BangumiRead` 上。

### 「series 沒載入」的預設值

舊的 `effective_*` 在 `series is None` 時退回預設值（標題 `""`、季數 `1`、年份和海報 `None`、`save_path` 退回 `path_override` 或 `None`，`resolve_save_path` 再退回 `gen_save_path`）。新的 property 直接讀 `self.series`，`None` 會丟 `AttributeError`。真實程式走不到 `None`（推論，證據如下），所以照審查建議不留預設值：

- `bangumi.series_id` 在 0007 建了外鍵 `fk_bangumi_series`，0008 改成 NOT NULL。
- `database/engine.py:37`、`:47` 每條連線都開 `PRAGMA foreign_keys=ON`，所以 series 被刪不掉、也不會懸空。
- repository 每個回傳 `Bangumi` 的讀取都 `selectinload(Bangumi.series)`。真的「沒載入」（lazy）在 async 下本來就丟 `MissingGreenlet`，前後一樣。

只有測試會建出 `series=None` 的物件。刪掉的這類測試：`test_poster_needs_refresh.py::test_no_series_is_stale`、`test_rss.py` 聚合 pending 的 no-series 那一半、`test_download_submit.py::test_resolve_save_path_falls_back_to_generated_path_without_series`、`test_bangumi_view.py::TestOrmWithoutSeries`。

### 找到但沒修的既有 bug（都在 base `94986fc2` 就存在）

1. `PATCH /bangumi/update/{id}` 的 `year` 不是數字（例如 `"2023年"`）時，`int()` 丟 `ValueError`，伺服器回 500，而且這時 torrent 已經被 `move_torrent` 搬走、資料庫沒寫。已測：在 base 和 head 用同一個探測測試都得到 `ValueError` 且 `move_torrent` 被呼叫 1 次。
2. 同一個路由每次都把 `gen_save_path(official_title, season, year)` 寫進 `path_override`，所以任何一次編輯都會把資料夾釘死；送 `year: null` 時路徑會變成沒有年份的 `/downloads/Frieren/Season 2`，series 的年份卻還在。已測：`test_bangumi_json_shape.py::test_update_without_year_keeps_series_year` 釘住這個行為。這是 review 02 提過的同一件事。
3. `/rss/collect`：WebUI 送出前會拿掉 `id`（`webui/src/api/download.ts:53`），所以 `collect_season` 收到的候選 `id=None`，新 torrent 存成 `bangumi_id=None`，`update_simple(None, ...)` 什麼都不做，`eps_collect` 不會被設成 True。推論（讀程式），沒測。
4. 更新成功的訊息用的是更新後的標題（`old_data` 和被更新的是同一個 identity-map 物件），例如改名後顯示「Update rule for Sousou no Frieren」。已測並釘住。

### 不確定行為完全相同的地方

- `BangumiCandidate` 的 `official_title or ""`、`season or 1`：照抄舊 `effective_*` 對 DTO 的寫法，所以相同。推論。
- `/bangumi/update` 拆成 patch 後，寫入的欄位和值與舊 `update_dict` 一一對應（`title_raw`、`season_raw` 照舊丟掉；`year` 為 None 時不寫；`poster_link` 為 None 時照舊把 `poster_url` 清成 None）。已測：兩個 update characterization 測試。
- `year` 不是數字時，舊程式在寫了一半欄位之後才丟錯，新程式在寫任何欄位之前丟錯。因為兩邊都沒 commit，資料庫結果相同。推論。
- OpenAPI schema 的元件名稱從 `Bangumi` 變成 `BangumiRead` / `BangumiCandidate`。端點的 JSON 不變（已測），WebUI 不讀 OpenAPI（`webui/` 裡沒有 openapi 相關程式）。推論。
- `webui/types/bangumi.ts:2` 的註解還寫著「`Bangumi` in backend/src/module/models/bangumi.py」，現在叫 `BangumiRead` / `BangumiCandidate`。照指示沒動 `webui/`。

## Answer

一個 ORM 型別加三個 wire 型別，各只有一處轉換：

- ORM `Bangumi`（`domain/models/bangumi.py`）新增 `title`、`season`、`year`、`poster`、`save_path` property。所有傳 ORM 的 `effective_*` 呼叫端改用 property，`domain/bangumi_view.py` 整個刪掉。
- `models/bangumi.py`：`BangumiRead.from_row(row)` 是唯一的 ORM→JSON 路徑；`_flatten_orm`、`_orm_bangumi_to_flat`、MagicMock 分支都刪了。`/bangumi/get/all`、`/bangumi/get/{id}`、`/rss/{id}/pending` 改成明確呼叫 `from_row`。
- 還沒存進資料庫的番劇用 `BangumiCandidate`：沿用原本的扁平 DTO 改名，不另外設計。理由是它的 JSON 就是 `/rss/analysis`、`/rss/recreate`、搜尋與 `/rss/subscribe`、`/rss/collect` 的合約，WebUI 收到後會原樣送回來；換成新的欄位集合就會改到 WebUI 看到的形狀。`BangumiRead` 和它共用同一組欄位（`_BangumiFields`），但是兩個不同的 class。collector 的候選路徑改讀 `official_title or ""`、`season or 1`、`poster_link`。
- 寫入改成 `BangumiPatch` / `SeriesPatch`（`repositories/bangumi.py`），`update_simple(id, patch, series)` 只寫有給的欄位，未知欄位直接被 pydantic 擋下。`_apply_update_dict`、`_SERIES_MAPPED_KEYS`、`_DROPPED_INTERMEDIATES` 都刪了。
- `download_submit.submit` 改收明確的 `save_path`，`resolve_save_path` 刪掉：ORM 呼叫端傳 `bangumi.save_path`，`collect_season` 用候選的 `save_path` 或 `gen_save_path`，和以前一樣。

驗證：新增 `src/tests/test_api_contract/test_bangumi_json_shape.py`（10 個測試），逐位元組比對 `/bangumi/get/all`、`/bangumi/get/{id}`、`/bangumi/update/{id}`（含更新後讀回）、`/rss/{id}/pending`、`/rss/aggregate/pending/{id}`、`/rss/analysis` 的 JSON，涵蓋有海報／沒海報、有／沒 `path_override`、`year` 為 null。這 10 個在 base 和每個 commit 都通過。完整測試從 1723 passed 變成 1732 passed（2 skipped、4 xfailed 不變）；`ruff --select F401,F841,F811,F821 src/module` 維持 49，清單只差 `Bangumi`→`BangumiCandidate` 的改名。

### 2026-11-25 審查（review_step07）後續修正

新回歸：番劇和系列原本分兩次查詢（`selectinload`）。另一個請求在兩次查詢之間刪掉該系列最後一筆訂閱時，第二次查不到系列，`row.title` 丟例外，清單與單筆查詢回 500（舊版有預設值退路，回 200）。修法：`repositories/bangumi.py` 與 `rss_refresh.py` 改用 `joinedload(Bangumi.series, innerjoin=True)`（已 join 的兩處用 `contains_eager`），番劇和系列在同一個 SELECT、同一個快照讀出。0007/0008 讓 `series_id` NOT NULL 且有外鍵，inner join 不會漏掉正常資料。紅：`test_e2e/test_bangumi_read_during_delete.py`（在第一個讀 bangumi 的語句之後插入刪除）兩個案例在 `994f2f5a` 回 500。綠：完整後端 1735 passed。
