"""The files a ``.torrent`` promises, proven to be the torrent we track.

``parse_manifest`` decodes the bencode strictly, hashes the raw ``info``
bytes and refuses the file unless ``sha1(info) == expected_hash``. BEP 47
padding files are not listed. A path that could leave the torrent's folder
(``..``, an absolute or empty component) refuses the whole torrent.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass

from module.domain.ledger_states import FileKind
from module.domain.media_types import file_kind

MAX_DEPTH = 64
_HEX_HASH = re.compile(r"[0-9a-f]{40}")
_BASE32_HASH = re.compile(r"[A-Z2-7]{32}")
_LEGACY_PADDING = "_____padding_file_"
_HASH_IN_LINK = re.compile(
    r"(?:Download/\d+/([0-9a-f]{40})\.torrent|btih:([0-9a-f]{40}|[a-z2-7]{32})(?![0-9a-z]))", re.IGNORECASE)


class ManifestError(ValueError):
    """The bytes are not the well-formed ``.torrent`` of the expected hash."""


@dataclass(frozen=True)
class ManifestFile:
    index: int
    rel_path: str
    size: int
    kind: FileKind


@dataclass(frozen=True)
class Manifest:
    info_hash: str
    root_name: str
    files: tuple[ManifestFile, ...]

    @property
    def total_size(self) -> int:
        return sum(f.size for f in self.files)


def normalize_info_hash(value: str) -> str:
    """Lowercase hex of a v1 info-hash given as hex or as base32 (magnet)."""
    text = (value or "").strip()
    if _HEX_HASH.fullmatch(text.lower()):
        return text.lower()
    if _BASE32_HASH.fullmatch(text.upper()):
        return base64.b32decode(text.upper()).hex()
    raise ManifestError(f"not a v1 info-hash: {value!r}")


def info_hash_in(link: str) -> str | None:
    """The v1 info-hash a Mikan ``.torrent`` link or a magnet spells out, or
    None."""
    found = _HASH_IN_LINK.search(link or "")
    return normalize_info_hash(found[1] or found[2]) if found else None


def info_hash_of(data: bytes) -> str:
    """The v1 info-hash of the ``.torrent`` in ``data``. Raises
    ``ManifestError`` for other bytes and for a torrent with no v1 pieces: a
    downloader knows that one by another hash."""
    info, raw_info = _decode_torrent(data)
    if not isinstance(info.get(b"pieces"), bytes):
        raise ManifestError("no v1 pieces")
    return hashlib.sha1(raw_info).hexdigest()


def offline_link(url: str, info_hash: str | None) -> str:
    """What a cloud drive's offline download is given: ``url`` when it is
    already a magnet, else the bare magnet of the v1 ``info_hash``. Given
    an http(s) ``.torrent`` link, PikPak sometimes saves that file instead
    of downloading the torrent. Without a hash ``url`` is kept. No ``dn=``:
    the torrent's own file name is known only from the manifest, fetched
    after the send, so PikPak names a single file it has no cached copy of
    by the hash; the inventory pairs that file by size and type
    (``InboxService._sole_root``)."""
    if not info_hash or url.lower().startswith("magnet:"):
        return url
    return f"magnet:?xt=urn:btih:{info_hash}"


class _Decoder:
    def __init__(self, data: bytes):
        self.data = data
        self.info_span: tuple[int, int] | None = None

    def _fail(self, at: int, why: str) -> ManifestError:
        return ManifestError(f"bad bencode at byte {at}: {why}")

    def _digits(self, start: int, end: int, *, signed: bool) -> int:
        text = self.data[start:end]
        if signed and text.startswith(b"-"):
            body = text[1:]
            if body == b"0":
                raise self._fail(start, "negative zero")
        else:
            body = text
        if not body or not body.isdigit() or (len(body) > 1 and body.startswith(b"0")):
            raise self._fail(start, f"bad number {text!r}")
        return int(text)

    def value(self, at: int, depth: int) -> tuple[object, int]:
        if depth > MAX_DEPTH:
            raise self._fail(at, "nested too deep")
        head = self.data[at:at + 1]
        if head == b"i":
            end = self.data.find(b"e", at + 1)
            if end < 0:
                raise self._fail(at, "unterminated integer")
            return self._digits(at + 1, end, signed=True), end + 1
        if head == b"l":
            items, at = [], at + 1
            while self.data[at:at + 1] != b"e":
                item, at = self.value(at, depth + 1)
                items.append(item)
            return items, at + 1
        if head == b"d":
            mapping: dict[bytes, object] = {}
            at += 1
            while self.data[at:at + 1] != b"e":
                key, at = self.value(at, depth + 1)
                if not isinstance(key, bytes):
                    raise self._fail(at, "dictionary key is not a string")
                if key in mapping:
                    raise self._fail(at, f"duplicate key {key!r}")
                start = at
                mapping[key], at = self.value(at, depth + 1)
                if depth == 0 and key == b"info":
                    self.info_span = (start, at)
            return mapping, at + 1
        if head.isdigit():
            colon = self.data.find(b":", at)
            if colon < 0:
                raise self._fail(at, "string without length")
            length = self._digits(at, colon, signed=False)
            end = colon + 1 + length
            if end > len(self.data):
                raise self._fail(at, "string runs past the end")
            return self.data[colon + 1:end], end
        raise self._fail(at, "unexpected byte" if head else "truncated")


def _decode_torrent(data: bytes) -> tuple[dict, bytes]:
    decoder = _Decoder(data)
    top, end = decoder.value(0, 0)
    if end != len(data):
        raise ManifestError(f"{len(data) - end} bytes after the torrent")
    if not isinstance(top, dict) or decoder.info_span is None:
        raise ManifestError("no info dictionary")
    info = top[b"info"]
    if not isinstance(info, dict):
        raise ManifestError("info is not a dictionary")
    start, stop = decoder.info_span
    return info, data[start:stop]


def _text(info: dict, key: bytes) -> str:
    raw = info.get(key + b".utf-8", info.get(key))
    if not isinstance(raw, bytes):
        raise ManifestError(f"{key.decode()} is not a string")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ManifestError(f"{key.decode()} is not UTF-8") from error


def _component(part: object) -> str:
    if not isinstance(part, bytes):
        raise ManifestError("path component is not a string")
    try:
        text = part.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ManifestError("path component is not UTF-8") from error
    if text in ("", ".", "..") or any(c in text for c in "/\\\x00"):
        raise ManifestError(f"unsafe path component {text!r}")
    return text


def _size(value: object) -> int:
    if not isinstance(value, int) or value < 0:
        raise ManifestError(f"bad file length {value!r}")
    return value


def _is_padding(entry: dict, parts: list[str]) -> bool:
    attr = entry.get(b"attr", b"")
    return (isinstance(attr, bytes) and b"p" in attr) or parts[-1].startswith(_LEGACY_PADDING)


def _checked_info(data: bytes, expected_hash: str) -> tuple[dict, str]:
    want = normalize_info_hash(expected_hash)
    info, raw_info = _decode_torrent(data)
    digest = hashlib.sha1(raw_info).hexdigest()
    if digest != want:
        raise ManifestError(f"info-hash {digest} is not {want}")
    return info, digest


def _name(info: dict) -> object:
    return info.get(b"name.utf-8", info.get(b"name"))


def _entries(info: dict) -> list[tuple[dict, list]]:
    """The entry and the raw path of each file of a folder torrent."""
    entries = info[b"files"]
    if not isinstance(entries, list) or not entries:
        raise ManifestError("files is not a non-empty list")
    found = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ManifestError("file entry is not a dictionary")
        path = entry.get(b"path.utf-8", entry.get(b"path"))
        if not isinstance(path, list) or not path:
            raise ManifestError("file path is not a non-empty list")
        found.append((entry, path))
    return found


def original_paths(data: bytes, expected_hash: str) -> list[str]:
    """The path of each file of the ``.torrent`` in ``data``, padding files
    left out, to read an episode from. Never a path to write: bytes that are
    no UTF-8 are replaced, and two paths may then read the same. Raises
    ``ManifestError`` for another torrent or one that lists no files."""
    info, _ = _checked_info(data, expected_hash)

    def text(part: object) -> str:
        if not isinstance(part, bytes):
            raise ManifestError("path component is not a string")
        return part.decode("utf-8", "replace")

    root = text(_name(info))
    if b"files" not in info:
        return [root]
    paths = [(entry, [text(part) for part in path]) for entry, path in _entries(info)]
    return ["/".join([root, *parts]) for entry, parts in paths if not _is_padding(entry, parts)]


def parse_manifest(data: bytes, expected_hash: str) -> Manifest:
    """The files of the ``.torrent`` in ``data``, whose info-hash must be
    ``expected_hash``. Raises ``ManifestError`` otherwise."""
    info, digest = _checked_info(data, expected_hash)
    root = _component(_name(info))
    files: list[ManifestFile] = []
    if b"files" in info:
        seen_paths: set[str] = set()
        for index, (entry, raw_parts) in enumerate(_entries(info)):
            parts = [_component(part) for part in raw_parts]
            if _is_padding(entry, parts):
                continue
            rel_path = "/".join([root, *parts])
            if rel_path in seen_paths:
                raise ManifestError(f"path listed twice: {rel_path}")
            seen_paths.add(rel_path)
            files.append(ManifestFile(index, rel_path, _size(entry.get(b"length")), file_kind(parts[-1])))
    elif b"length" in info:
        files.append(ManifestFile(0, root, _size(info[b"length"]), file_kind(root)))
    else:
        raise ManifestError("info lists no v1 files")
    if not files:
        raise ManifestError("torrent lists only padding")
    return Manifest(digest, root, tuple(files))
