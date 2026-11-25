# Bangumi 型別邊界

Status: ready-for-agent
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
