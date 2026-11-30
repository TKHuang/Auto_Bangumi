"""One reading of an episode and its official name for every caller."""

from module.domain.episode_naming import (
    is_slot_key,
    official_stem,
    read_episode,
    slot_key_of,
    split_slot_key,
    with_slot_key,
)

NAME = "[Group] Show - 03 [1080p]"


def test_offset_shifts_the_episode():
    assert slot_key_of(read_episode(f"{NAME}.mp4", (NAME,), 1, 2)) == "E05"


def test_offset_below_one_reads_no_episode():
    assert read_episode(f"{NAME}.mp4", (NAME,), 1, -3) is None


def test_a_name_that_cannot_be_a_file_reads_no_episode():
    assert read_episode("Show - 06/.mp4", ("Show - 06/",), 1, 0) is None


def test_file_name_first_then_torrent_name():
    ep = read_episode("[Group] Show - 07 [1080p].mp4", (None, "[Group] Show - 06 [1080p]"), 1, 0)
    assert slot_key_of(ep) == "E07"
    ep = read_episode("video.mp4", (None, "[Group] Show - 06 [1080p]"), 1, 0)
    assert slot_key_of(ep) == "E06"


def test_slot_keys():
    assert split_slot_key("E06") == ("E", 6)
    assert split_slot_key("E06.5") == ("E", 6.5)
    assert split_slot_key("SP01") == ("SP", 1)
    assert split_slot_key("MOVIE") is None
    assert split_slot_key("E1e3") is None
    assert is_slot_key("MOVIE") and is_slot_key("OVA02") and not is_slot_key("E") and not is_slot_key("X1")


def test_official_stem_of_another_episode():
    ep = read_episode(f"{NAME}.mp4", (NAME,), 1, 0)
    assert official_stem(with_slot_key(ep, "E08"), "Show", "advance") == "Show S01E08"
    assert official_stem(with_slot_key(ep, "SP01"), "Show", "advance") == "Show SP 01"
