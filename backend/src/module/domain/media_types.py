"""What a file is, from its name and the MIME type the cloud gives it.

PikPak saves some single-episode downloads under the torrent's name with no
extension (令和 EP11/12). Such a file is still a video when the cloud calls it
``video/*``; it is named with an extension for that type.
"""

from __future__ import annotations

import re
import unicodedata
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

_TOKEN = r"[!#$%&'*+.^_`|~0-9a-z-]+"
_ESSENCE = re.compile(rf"{_TOKEN}/{_TOKEN}")


def mime_essence(mime_type: Optional[str]) -> Optional[str]:
    """``type/subtype`` of a MIME type, lowercased, its parameters dropped
    (``Video/MP4; codecs=avc1`` is ``video/mp4``); None when it is missing
    or not of that form (``definitely not a media type``)."""
    essence = (mime_type or "").split(";", 1)[0].strip().lower()
    return essence if _ESSENCE.fullmatch(essence) else None


def weak_mime(mime_type: Optional[str]) -> bool:
    """A MIME type that says nothing of the file: missing, malformed, or
    ``application/octet-stream`` with or without parameters."""
    return (mime_essence(mime_type) or "") in WEAK_MIME_TYPES


def video_mime(mime_type: Optional[str]) -> bool:
    return (mime_essence(mime_type) or "").startswith("video/")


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


_LANGUAGE_TAG = re.compile(
    r"(?:[a-z]{2,3}(?:[-_][a-z]{2,4})?|big5|jpsc|jptc|[简簡繁][体體中日]{0,2}(?:中文)?|中文|日文)", re.IGNORECASE
)


def subtitle_suffix(name: str) -> str:
    """``.sc.ass`` of ``Show - 10.sc.ass``: the extension and a language tag
    before it, if any."""
    extension = known_extension(name)
    stem = name[: -len(extension)] if extension else name
    head, dot, tag = stem.rpartition(".")
    if dot and head and _LANGUAGE_TAG.fullmatch(tag):
        return f".{tag}{extension}"
    return extension


def stem_key(name: str) -> str:
    """The key of an official name in a Season folder: without its media
    extension, NFKC and case folded, so ``Show S01E01.mkv`` and
    ``show s01e01.MP4`` hold one name."""
    extension = known_extension(name)
    stem = name[: -len(extension)] if extension else name
    return unicodedata.normalize("NFKC", stem).casefold()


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
    if not (mime_type or "").strip():
        return FileKind.UNKNOWN
    return FileKind.VIDEO if video_mime(mime_type) else FileKind.OTHER


def media_extension(name: str, mime_type: Optional[str]) -> Optional[str]:
    """The extension a video is named with: its own media one, else one for
    its ``video/*`` MIME type. None for anything that is not a video."""
    if file_kind(name, mime_type) is not FileKind.VIDEO:
        return None
    own = known_extension(name)
    if own:
        return own
    return MIME_EXTENSIONS.get(mime_essence(mime_type) or "", DEFAULT_VIDEO_EXTENSION)
