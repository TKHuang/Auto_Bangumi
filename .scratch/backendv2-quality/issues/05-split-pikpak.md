# 把 pikpak.py 拆成套件

Status: ready-for-agent
Blocked by: 04

來源：`spec.md` 發現 6、`review/01_downloader_pikpak.md` 發現 2、3。

拆成 `pikpak/` 套件，內含 `session.py`、`cloud_fs.py`、`tasks.py`、`adapter.py`。同時抽出 `_resolve_file_id`（目前重複 3 次）和 `task_hash`（目前重複 12 次）。`_episode_key_for_name` 移到 `domain/parser`。

## Comments
