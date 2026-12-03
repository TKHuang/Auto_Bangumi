"""Where the download inbox lives: beside the library, never in it.

The library (``downloader.path``, ``Bangumi`` in production) is what rclone
mounts for Jellyfin. The inbox (``downloader.inbox_path``) holds every new
download and every operation's ``prepared/`` and ``recovery/`` folders, so
it must be outside the library: by default ``<library>-inbox``
(``Bangumi-inbox``; ``Bangumi-dev-inbox`` for the dev library
``Bangumi-dev``). Pure: no settings, no cloud.
"""

from __future__ import annotations

from typing import Optional

from module.domain.value_objects import folder_contains

INBOX_SUFFIX = "-inbox"


class InboxPathError(ValueError):
    """An inbox path that is not a folder beside the library."""


def clean_cloud_path(path: str) -> str:
    """``path`` as PikPak reads it, from the root: ``\\`` is ``/``, parts are
    stripped, empty and ``.`` parts dropped, ``..`` takes back the part
    before it. ``/`` for the root. Raises ``InboxPathError`` for a ``..``
    above the root."""
    parts: list[str] = []
    for raw in path.replace("\\", "/").split("/"):
        part = raw.strip()
        if not part or part == ".":
            continue
        if part == "..":
            if not parts:
                raise InboxPathError(f"{path!r} goes above the root")
            parts.pop()
            continue
        parts.append(part)
    return "/" + "/".join(parts)


def inbox_path(library_path: str, configured: Optional[str] = None) -> str:
    """The inbox folder for the library at ``library_path``: ``configured``
    when it is set, else ``<library>-inbox``, cleaned. Raises
    ``InboxPathError`` when the library is the root, or the inbox is the
    root, the library, inside it, or holds it."""
    library = clean_cloud_path(library_path)
    if library == "/":
        raise InboxPathError("the library is the root, so no folder is beside it")
    if configured is None or not configured.strip():
        inbox = library + INBOX_SUFFIX
    else:
        inbox = clean_cloud_path(configured)
    if inbox == "/":
        raise InboxPathError("the inbox cannot be the root")
    if folder_contains(library, inbox):
        raise InboxPathError(f"the inbox {inbox} is the library {library} or inside it")
    if folder_contains(inbox, library):
        raise InboxPathError(f"the inbox {inbox} holds the library {library}")
    return inbox
