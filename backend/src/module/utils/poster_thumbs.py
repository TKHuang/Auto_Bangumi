"""Poster thumbnails: a WebP at most 300 px wide for each cached poster.

A poster ``data/posters/<name>`` gets ``data/posters/thumbs/<name>.webp``.
The whole file name stays in the thumbnail's name, so ``a.jpg`` and ``a.png``
never share one.

Every path is resolved before it is read or written and must stay inside the
posters folder as it resolves (``inside_posters``): a symlink in a shared or
restored folder that leads elsewhere is never followed, for the poster, the
thumbnail or the ``thumbs`` folder.
"""

import asyncio
import enum
import functools
import logging
import os
import tempfile
import weakref
from dataclasses import dataclass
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
# Only a poster that cannot be decoded lands here: a write that failed is
# tried again on the next request.
_unreadable: dict[str, float] = {}


class Made(enum.Enum):
    MADE = "made"
    UNREADABLE = "unreadable"  # the poster cannot be decoded or encoded: it never will be
    FAILED = "failed"  # reading or writing a file failed: the next try may pass


@dataclass(frozen=True)
class Served:
    """What ``/posters/thumb/{name}`` sends: the thumbnail, or the poster
    itself. ``final`` is False for a poster sent because writing its
    thumbnail failed this time; it must not be cached for good."""

    path: Path
    is_thumbnail: bool
    final: bool = True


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


def inside_posters(path: Path) -> Path | None:
    """``path`` resolved, when it resolves inside the posters folder."""
    try:
        root = POSTERS_DIR.resolve()
        real = path.resolve()
    except (OSError, RuntimeError):
        return None
    return real if real.is_relative_to(root) else None


@functools.cache
def _umask() -> int:
    """The process umask, read without changing it where Linux tells it."""
    try:
        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("Umask:"):
                    return int(line.split()[1], 8)
    except (OSError, ValueError):
        pass
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


def _decode(raw) -> Image.Image:
    with Image.open(raw) as image:
        image.load()
        image.thumbnail((THUMB_WIDTH, THUMB_WIDTH * 100))
        if image.mode not in ("RGB", "RGBA"):
            transparent = "A" in image.getbands() or "transparency" in image.info
            return image.convert("RGBA" if transparent else "RGB")
        return image.copy()


def make_thumbnail(source: Path, target: Path) -> Made:
    """Write ``target`` from ``source`` (never wider than THUMB_WIDTH, never
    enlarged) through a temporary file in its folder and ``os.replace``,
    readable as the umask allows a new file to be. Opening the poster or
    writing the thumbnail failing is ``FAILED``; Pillow failing on the
    bytes it read is ``UNREADABLE``."""
    try:
        raw = open(source, "rb")
    except OSError as exc:
        logger.warning("[Poster] Cannot open %s: %s", source.name, exc)
        return Made.FAILED
    with raw:
        try:
            image = _decode(raw)
        except Exception as exc:
            logger.warning("[Poster] Cannot decode %s: %s", source.name, exc)
            return Made.UNREADABLE
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as out:
                image.save(out, format="WEBP", quality=THUMB_QUALITY)
            os.chmod(temporary, 0o666 & ~_umask())
            os.replace(temporary, target)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
    except OSError as exc:
        logger.warning("[Poster] Cannot write the thumbnail of %s: %s", source.name, exc)
        return Made.FAILED
    except Exception as exc:
        logger.warning("[Poster] Cannot encode the thumbnail of %s: %s", source.name, exc)
        return Made.UNREADABLE
    finally:
        image.close()
    return Made.MADE


def make_thumbnail_of(name: str) -> bool:
    """``make_thumbnail`` for the poster ``name``. For callers that just
    saved it: a failure is logged and leaves the poster as it is."""
    source, target = inside_posters(poster_path(name)), inside_posters(thumb_path(name))
    if source is None or target is None:
        logger.warning("[Poster] %s or its thumbnail leads outside the posters folder", name)
        return False
    return make_thumbnail(source, target) is Made.MADE


async def serve_thumbnail(name: str) -> Served | None:
    """The thumbnail of poster ``name``, made on first use, else the poster
    itself. None when the poster is missing or a path leads outside the
    posters folder. Concurrent requests for one name encode it once."""
    source = inside_posters(poster_path(name))
    target = inside_posters(thumb_path(name))
    if source is None or target is None:
        return None
    if target.is_file():
        return Served(target, is_thumbnail=True)
    try:
        if not source.is_file():
            return None
        mtime = source.stat().st_mtime
    except OSError:
        return None
    if _unreadable.get(name) == mtime:
        return Served(source, is_thumbnail=False)
    lock = _locks.get(name)
    if lock is None:
        lock = _locks[name] = asyncio.Lock()
    async with lock:
        if target.is_file():
            return Served(target, is_thumbnail=True)
        made = await asyncio.to_thread(make_thumbnail, source, target)
    if made is Made.MADE:
        _unreadable.pop(name, None)
        return Served(target, is_thumbnail=True)
    if made is Made.UNREADABLE:
        _unreadable[name] = mtime
        return Served(source, is_thumbnail=False)
    return Served(source, is_thumbnail=False, final=False)


async def thumbnail_for(name: str) -> Path | None:
    """The thumbnail of poster ``name`` (``serve_thumbnail``), or None."""
    served = await serve_thumbnail(name)
    return served.path if served is not None and served.is_thumbnail else None
