"""torrent_manifest.parse_manifest: only the hash-checked .torrent of the
tracked info-hash, no padding, no path that leaves the torrent's folder."""

import base64
import hashlib

import pytest

from module.domain.ledger_states import FileKind
from module.domain.torrent_manifest import (
    ManifestError,
    normalize_info_hash,
    parse_manifest,
)


def bencode(value) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, list):
        return b"l" + b"".join(bencode(v) for v in value) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(value[k]) for k in sorted(value)) + b"e"


def torrent(info: dict) -> tuple[bytes, str]:
    info = {b"piece length": 16384, b"pieces": b"x" * 20, **info}
    return bencode({b"announce": b"http://tracker.invalid/a", b"info": info}), hashlib.sha1(bencode(info)).hexdigest()


def multi(*files, name="[Sub] Show - 10 [TV&Uncut]") -> tuple[bytes, str]:
    return torrent({b"name": name.encode(), b"files": list(files)})


def entry(*path, length=100, extra=None):
    return {b"length": length, b"path": [p.encode() for p in path], **(extra or {})}


def test_a_single_file_torrent_lists_its_one_file():
    data, digest = torrent({b"name": "[Sub] Show - 10 [1080p].mp4".encode(), b"length": 734003200})
    manifest = parse_manifest(data, digest.upper())
    assert manifest.info_hash == digest
    assert manifest.root_name == "[Sub] Show - 10 [1080p].mp4"
    assert [(f.index, f.rel_path, f.size, f.kind) for f in manifest.files] == [
        (0, "[Sub] Show - 10 [1080p].mp4", 734003200, FileKind.VIDEO)]


def test_a_multi_file_torrent_lists_paths_under_its_folder_and_skips_padding():
    data, digest = multi(
        entry("TV", "Show - 10.mp4", length=700),
        entry(".pad", "0", length=3, extra={b"attr": b"p"}),
        entry("Uncut", "Show - 10.mp4", length=900),
        entry("_____padding_file_1_", length=5),
        entry("Show - 10.sc.ass", length=5),
        entry("Show - 10", length=7),
    )
    manifest = parse_manifest(data, digest)
    assert [(f.index, f.rel_path, f.kind) for f in manifest.files] == [
        (0, "[Sub] Show - 10 [TV&Uncut]/TV/Show - 10.mp4", FileKind.VIDEO),
        (2, "[Sub] Show - 10 [TV&Uncut]/Uncut/Show - 10.mp4", FileKind.VIDEO),
        (4, "[Sub] Show - 10 [TV&Uncut]/Show - 10.sc.ass", FileKind.SUBTITLE),
        (5, "[Sub] Show - 10 [TV&Uncut]/Show - 10", FileKind.UNKNOWN),
    ]
    assert manifest.total_size == 700 + 900 + 5 + 7


def test_another_torrent_is_refused():
    data, _ = multi(entry("a.mp4"))
    with pytest.raises(ManifestError, match="info-hash"):
        parse_manifest(data, "0" * 40)


def test_a_base32_magnet_hash_is_the_same_hash():
    data, digest = multi(entry("a.mp4"))
    as_base32 = base64.b32encode(bytes.fromhex(digest)).decode()
    assert normalize_info_hash(as_base32) == digest
    assert parse_manifest(data, as_base32).info_hash == digest


@pytest.mark.parametrize("path", [("..", "evil.mp4"), ("a", "..", "b.mp4"), ("",), ("a/b.mp4",),
                                  ("a\\..\\b.mp4",), (".",), ("x\x00.mp4",)])
def test_a_path_that_could_leave_the_folder_refuses_the_torrent(path):
    data, digest = multi(entry("ok.mp4"), entry(*path))
    with pytest.raises(ManifestError, match="unsafe path"):
        parse_manifest(data, digest)


@pytest.mark.parametrize("name", ["..", "/etc", ""])
def test_an_unsafe_torrent_name_is_refused(name):
    data, digest = torrent({b"name": name.encode(), b"length": 5})
    with pytest.raises(ManifestError):
        parse_manifest(data, digest)


def test_utf8_path_keys_win_over_raw_ones():
    data, digest = multi(entry("raw.mp4", extra={b"path.utf-8": ["好.mp4".encode()]}), name="番")
    assert parse_manifest(data, digest).files[0].rel_path == "番/好.mp4"


@pytest.mark.parametrize("blob", [
    b"",
    b"d4:infoi1ee",
    b"d4:infod6:lengthi5e4:name1:aee",
    b"d4:infod6:lengthi05e4:name1:aee",
    b"d4:infod6:lengthi-0e4:name1:aee",
    b"d4:infod6:lengthi5e4:name1:aeeXX",
    b"d4:infod6:lengthi5e4:name9:aee",
    b"d4:infod6:lengthi5e6:lengthi6e4:name1:aee",
    b"d4:infod6:lengthi5e4:name1:a" + b"l" * 200 + b"e" * 200 + b"ee",
    b"di1e1:ae",
])
def test_malformed_bencode_is_refused(blob):
    with pytest.raises(ManifestError):
        parse_manifest(blob, "0" * 40)


def test_a_non_utf8_name_is_refused():
    data, digest = torrent({b"name": "名".encode("gbk"), b"length": 5})
    with pytest.raises(ManifestError, match="UTF-8"):
        parse_manifest(data, digest)


def test_a_v2_only_torrent_is_refused():
    data, digest = torrent({b"name": b"a", b"file tree": {b"a.mp4": {b"": {b"length": 1}}}, b"meta version": 2})
    with pytest.raises(ManifestError, match="no v1 files"):
        parse_manifest(data, digest)
