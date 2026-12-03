"""What a file is, from its name and the MIME type the cloud gives it.

PikPak saves some single-episode downloads under the torrent's name with no
extension (令和 EP11/12). Such a file is still a video when the cloud calls it
``video/*``; it is named with an extension for that type.
"""

from __future__ import annotations

from typing import Optional

from module.domain.ledger_states import FileKind
from module.domain.value_objects import MEDIA_EXTENSIONS, SUBTITLE_EXTENSIONS

MIME_EXTENSIONS = {
    "video/mp4": ".mp4",
    "video/x-matroska": ".mkv",
    "video/webm": ".webm",
    "video/x-msvideo": ".avi",
    "video/avi": ".avi",
    "video/quicktime": ".mov",
    "video/x-flv": ".flv",
    "video/mp2t": ".ts",
    "video/x-ms-wmv": ".wmv",
}
"""The extension a video is named with for its MIME type. Every value is in
``MEDIA_EXTENSIONS``."""

DEFAULT_VIDEO_EXTENSION = ".mp4"

WEAK_MIME_TYPES = frozenset({"", "application/octet-stream"})
"""MIME types that say nothing of what a file is: a later read may give its
real one (``LedgerRepository.settle_file_kind``)."""


def weak_mime(mime_type: Optional[str]) -> bool:
    return (mime_type or "").lower() in WEAK_MIME_TYPES


NOT_VIDEO_EXTENSIONS: tuple[str, ...] = (
    ".torrent", ".txt", ".nfo", ".md5", ".sfv", ".url", ".htm", ".html", ".pdf", ".log", ".cue",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".zip", ".rar", ".7z", ".exe", ".json", ".xml",
    ".flac", ".mp3", ".m4a", ".aac", ".wav", ".ttf", ".otf",
)
"""Attachments of a torrent that PikPak may still call ``video/*``."""

_KNOWN_EXTENSIONS = sorted(
    MEDIA_EXTENSIONS + SUBTITLE_EXTENSIONS + NOT_VIDEO_EXTENSIONS, key=len, reverse=True
)


def known_extension(name: str) -> str:
    """The extension of ``name`` when it is a video, subtitle or known
    attachment one (longest first, so ``.m2ts`` is not ``.ts``), else ""
    (``H.264 AAC)`` has none)."""
    lowered = (name or "").lower()
    return next((name[-len(e):] for e in _KNOWN_EXTENSIONS if lowered.endswith(e)), "")


def file_kind(name: str, mime_type: Optional[str] = None) -> FileKind:
    """A file's kind: its extension decides; with no known extension a
    ``video/*`` MIME type makes it a video, another MIME type something else,
    and no MIME type leaves it ``unknown``."""
    extension = known_extension(name).lower()
    if extension in MEDIA_EXTENSIONS:
        return FileKind.VIDEO
    if extension in SUBTITLE_EXTENSIONS:
        return FileKind.SUBTITLE
    if extension:
        return FileKind.OTHER
    mime = (mime_type or "").lower()
    if not mime:
        return FileKind.UNKNOWN
    return FileKind.VIDEO if mime.startswith("video/") else FileKind.OTHER


def media_extension(name: str, mime_type: Optional[str]) -> Optional[str]:
    """The extension a video is named with: its own media one, else one for
    its ``video/*`` MIME type. None for anything that is not a video."""
    if file_kind(name, mime_type) is not FileKind.VIDEO:
        return None
    own = known_extension(name)
    if own:
        return own
    return MIME_EXTENSIONS.get((mime_type or "").lower(), DEFAULT_VIDEO_EXTENSION)
