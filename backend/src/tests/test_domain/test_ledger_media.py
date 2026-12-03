"""media_types and editions: what a file is and which edition is official."""

import pytest

from module.domain.editions import (
    VERSIONS_DIR,
    EditionFile,
    EditionKind,
    classify,
    edition_label,
    free_shelf_name,
    labels_for,
    pick_official,
    shelf_name,
)
from module.domain.ledger_states import FileKind
from module.domain.media_types import file_kind, known_extension, media_extension


@pytest.mark.parametrize(("name", "mime", "kind", "extension"), [
    ("[Sub] Reiwa - 11 [1080p]", "video/mp4", FileKind.VIDEO, ".mp4"),
    ("[Sub] Reiwa - 12 [1080p]", "video/x-matroska", FileKind.VIDEO, ".mkv"),
    ("[Sub] Reiwa - 12 [H.264 AAC)", "video/x-unknown", FileKind.VIDEO, ".mp4"),
    ("[Sub] Reiwa - 11 [1080p]", None, FileKind.UNKNOWN, None),
    ("[Sub] Reiwa - 11 [1080p]", "text/plain", FileKind.OTHER, None),
    ("EP11.txt", "video/mp4", FileKind.OTHER, None),
    ("Show.torrent", "video/mp4", FileKind.OTHER, None),
    ("Show - 10.MKV", None, FileKind.VIDEO, ".MKV"),
    ("Show - 10.m2ts", None, FileKind.VIDEO, ".m2ts"),
    ("Show - 10.sc.ass", "video/mp4", FileKind.SUBTITLE, None),
])
def test_kind_and_extension_come_from_the_name_then_the_mime_type(name, mime, kind, extension):
    assert file_kind(name, mime) is kind
    assert media_extension(name, mime) == extension


def test_the_longest_known_extension_wins():
    assert known_extension("a.m2ts") == ".m2ts"
    assert known_extension("H.264 AAC)") == ""


def test_editions_uncensored_takes_the_official_name_and_a_preview_never_does():
    files = [EditionFile(1, "Show - 10【TV Ver.】.mp4", 900), EditionFile(2, "Show - 10.mp4", 950),
             EditionFile(3, "Show - 10 NCOP.mp4", 100)]
    kinds = classify(files, "[Sub] Show - 10 [TV版&無修版]")
    assert kinds == {1: EditionKind.TV, 2: EditionKind.UNCENSORED, 3: EditionKind.UNCENSORED}
    assert pick_official([(k, kinds[k], f.size) for k, f in zip((1, 2, 3), files)]) == 2
    assert pick_official([(1, EditionKind.TV, 900), (2, EditionKind.OTHER, 950)]) == 2
    assert pick_official([(1, EditionKind.UNCENSORED, 100), (2, EditionKind.TV, 950)]) == 2
    assert labels_for(files, kinds) == {1: "TV Ver", 2: "Uncensored", 3: "Uncensored (2)"}


def test_labels_and_shelf_names():
    assert edition_label("Show - 10 [无修].mkv") == "Uncensored"
    assert edition_label("Show - 10 TV.mkv") == "TV"
    assert edition_label("Show - 10.mkv") is None
    assert VERSIONS_DIR == ".versions"
    assert shelf_name("Show S01E10", "TV/Cut", ".mkv") == "Show S01E10 - TV／Cut.mkv"
    taken = frozenset({"Show S01E10 - TV.mkv", "Show S01E10 - TV (2).mkv"})
    assert free_shelf_name("Show S01E10", "TV", ".mkv", taken) == "Show S01E10 - TV (3).mkv"


def test_a_video_of_unknown_size_is_never_a_preview():
    from module.domain.editions import is_preview

    assert not is_preview(None, 1_000_000_000)
    assert is_preview(80_000_000, 1_000_000_000)
