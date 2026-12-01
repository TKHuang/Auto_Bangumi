"""Poster thumbnails: a WebP at most 300 px wide for each cached poster.

A poster ``data/posters/<name>`` gets ``data/posters/thumbs/<name>.webp``.
The whole file name stays in the thumbnail's name, so ``a.jpg`` and ``a.png``
never share one.
"""

import asyncio
import logging
import os
import tempfile
import weakref
from pathlib import Path

from PIL import Image

logger = logging.getLogger(__name__)

POSTERS_DIR = Path("data/posters")
THUMBS_DIR = POSTERS_DIR / "thumbs"
THUMB_WIDTH = 300
THUMB_QUALITY = 80

_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()
# {name: mtime of the poster Pillow could not read}, so a broken poster is
# decoded once, not on every request; a new file under the name is tried.
_unreadable: dict[str, float] = {}


def is_poster_name(name: str) -> bool:
    """True for a plain file name: no directory part, no ``..``, no NUL."""
    return (
        bool(name)
        and name not in (".", "..")
        and ".." not in name
        and not any(c in name for c in ("/", "\\", "\0"))
    )


def poster_path(name: str) -> Path:
    return POSTERS_DIR / name


def thumb_path(name: str) -> Path:
    return THUMBS_DIR / f"{name}.webp"


def make_thumbnail(source: Path, target: Path) -> bool:
    """Write ``target`` from ``source`` (never wider than THUMB_WIDTH, never
    enlarged) through a temporary file in its folder and ``os.replace``.
    False when Pillow cannot read or encode ``source``."""
    try:
        with Image.open(source) as image:
            image.thumbnail((THUMB_WIDTH, THUMB_WIDTH * 100))
            if image.mode not in ("RGB", "RGBA"):
                transparent = "A" in image.getbands() or "transparency" in image.info
                image = image.convert("RGBA" if transparent else "RGB")
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as out:
                    image.save(out, format="WEBP", quality=THUMB_QUALITY)
                os.chmod(temporary, 0o644)
                os.replace(temporary, target)
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
    except Exception as exc:
        logger.warning("[Poster] Cannot make a thumbnail of %s: %s", source.name, exc)
        return False
    return True


def make_thumbnail_of(name: str) -> bool:
    """``make_thumbnail`` for the poster ``name``. For callers that just
    saved it: a failure is logged and leaves the poster as it is."""
    return make_thumbnail(poster_path(name), thumb_path(name))


async def thumbnail_for(name: str) -> Path | None:
    """The thumbnail of poster ``name``, made on first use. None when the
    poster is missing or Pillow cannot read it. Concurrent requests for one
    name encode it once."""
    target = thumb_path(name)
    if target.is_file():
        return target
    source = poster_path(name)
    try:
        mtime = source.stat().st_mtime
    except OSError:
        return None
    if _unreadable.get(name) == mtime:
        return None
    lock = _locks.get(name)
    if lock is None:
        lock = _locks[name] = asyncio.Lock()
    async with lock:
        if target.is_file():
            return target
        if await asyncio.to_thread(make_thumbnail, source, target):
            _unreadable.pop(name, None)
            return target
        _unreadable[name] = mtime
    return None
