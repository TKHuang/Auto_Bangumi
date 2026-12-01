"""``GET /api/v1/mikan/poster?path=``: a Mikan poster through the backend,
cached on disk under ``data/posters/mikan/``.

Only a site path under ``/images/Bangumi/`` with a plain image name is
fetched, always from ``settings.mikan.base_url`` (no scheme, host, ``..``,
backslash, query, fragment or percent escape gets through), so the route
cannot be turned into a request to anything else. The cache file must
resolve inside the cache directory."""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import Optional

from module.mikan.account_client import MikanAccountClient, MikanAccountError
from module.services.mikan_errors import ServiceError, remote_error

CACHE_DIR = Path("data") / "posters" / "mikan"
MAX_POSTER_BYTES = 5 * 1024 * 1024
_PREFIX = "/images/Bangumi/"
_SAFE_PATH_RE = re.compile(
    r"/images/Bangumi/(?:[A-Za-z0-9_-]+/){0,3}[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp|gif)",
    re.IGNORECASE,
)
MEDIA_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif",
}
_locks: dict[str, asyncio.Lock] = {}


def safe_poster_path(path: Optional[str]) -> Optional[str]:
    """``path`` when it is a plain Mikan poster path, else None."""
    if not path or len(path) > 200:
        return None
    if ".." in path or "\\" in path or "//" in path or "%" in path or "\x00" in path:
        return None
    if not path.startswith(_PREFIX) or not _SAFE_PATH_RE.fullmatch(path):
        return None
    return path


def cache_file_for(path: str, cache_dir: Optional[Path] = None) -> Optional[Path]:
    """The cache file of a safe poster path, inside ``cache_dir``."""
    cache_dir = CACHE_DIR if cache_dir is None else cache_dir
    root = cache_dir.resolve()
    target = (cache_dir / path[len(_PREFIX):]).resolve()
    return target if target.is_relative_to(root) and target != root else None


def _bad_path() -> ServiceError:
    return ServiceError(
        400, "invalid_poster_path",
        "Only Mikan poster paths under /images/Bangumi/ are allowed.",
        "只允许 /images/Bangumi/ 下的 Mikan 海报路径。",
    )


def _write_atomically(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)


async def poster_file(
    account: MikanAccountClient, path: Optional[str], cache_dir: Optional[Path] = None
) -> tuple[Path, str]:
    """The cached file of a poster (fetched on first use) and its media type."""
    safe = safe_poster_path(path)
    if safe is None:
        raise _bad_path()
    target = cache_file_for(safe, cache_dir)
    if target is None:
        raise _bad_path()
    media_type = MEDIA_TYPES.get(target.suffix.lower())
    if media_type is None:
        raise _bad_path()
    if target.is_file():
        return target, media_type
    lock = _locks.setdefault(safe, asyncio.Lock())
    try:
        async with lock:
            if not target.is_file():
                try:
                    body, content_type = await account.fetch_bytes(safe, max_bytes=MAX_POSTER_BYTES)
                except MikanAccountError as exc:
                    raise remote_error(exc) from None
                if not (content_type or "").lower().startswith("image/"):
                    raise ServiceError(
                        502, "mikan_unexpected", "Mikan did not answer with an image.", "Mikan 未返回图片。",
                    )
                await asyncio.to_thread(_write_atomically, target, body)
    finally:
        # A failed or finished fetch leaves no lock behind; a caller still
        # waiting holds its own reference.
        if not lock.locked() and _locks.get(safe) is lock:
            del _locks[safe]
    return target, media_type
