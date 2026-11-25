# Bangumi 型別邊界

Status: ready-for-agent
Blocked by: 04, 06

來源：`spec.md` 發現 4、`review/03_bangumi_model_boundary.md`。

- ORM 直接提供 `title`、`season`、`year`、`poster`、`save_path` 等 property。
- 輸出改用 `BangumiRead.from_row`，輸入改用 `BangumiPatch` 和 `SeriesPatch`；還沒存進資料庫的候選番劇改用 `BangumiCandidate`。
- 刪掉 `_orm_bangumi_to_flat`、`_flatten_orm`、`_apply_update_dict`，以及接受 `Any` 的 `effective_*`。

動手前先用 `codegraph explore effective_save_path` 列出所有呼叫端。

## Comments
