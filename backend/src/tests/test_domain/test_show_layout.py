"""Which names a show's files get and in which order (``domain/show_layout.py``)."""

import itertools
import posixpath

import pytest

from module.domain.models.torrent import RenameError
from module.domain.show_layout import (
    NamingRule,
    folder_holds,
    name_after_edit,
    name_files,
    name_unseen,
    own_name,
    plan_names,
    same_folder,
)
from module.domain.value_objects import MEDIA_EXTENSIONS, SUBTITLE_EXTENSIONS

A, B, C = ("a" * 40, 0), ("b" * 40, 0), ("c" * 40, 0)
RULE = NamingRule("Show", 1, 0, "advance")


def after(current: dict, plan) -> dict:
    """The names once ``plan`` is done, checking that no rename meets a name
    another file has then."""
    names = dict(current)
    for step in plan.renames:
        assert names[step.file] == step.old
        assert step.new not in names.values(), f"{step} overwrites a file"
        names[step.file] = step.new
    return names


@pytest.mark.parametrize("order", list(itertools.permutations((A, B, C))))
def test_a_shift_frees_each_name_before_it_is_taken(order):
    current = {A: "E01", B: "E02", C: "E03"}
    wanted = {A: "E02", B: "E03", C: "E04"}
    plan = plan_names(current, {f: wanted[f] for f in order}, videos=current)
    assert after(current, plan) == wanted
    assert len(plan.renames) == 3


def test_a_circle_goes_through_a_name_of_its_own():
    current = {A: "E01", B: "E02", C: "E03"}
    wanted = {A: "E02", B: "E03", C: "E01"}
    plan = plan_names(current, wanted, videos=current)
    assert after(current, plan) == wanted
    assert [r.new for r in plan.renames if r.new.endswith(".renaming")] == [own_name(A)]


def test_a_stopped_circle_goes_on_from_the_name_in_between():
    current = {A: own_name(A), B: "E02", C: "E03"}
    wanted = {A: "E02", B: "E03", C: "E01"}
    assert after(current, plan_names(current, wanted, videos=current)) == wanted


def test_a_file_behind_a_conflict_is_a_conflict_too_and_the_rest_goes_on():
    current = {A: "E01", B: "E02", C: "x"}
    plan = plan_names(current, {A: "E02", B: "E03", C: "E09"}, videos=current, kept=["E03"])
    assert plan.conflicts == {B: "E03", A: "E02"}
    assert after(current, plan) == {A: "E01", B: "E02", C: "E09"}


def test_a_name_that_comes_free_later_is_waited_for():
    current = {A: "E01", B: "E02"}
    plan = plan_names(current, {A: "E02", B: "E03"}, videos=current, later=["E03"])
    assert (plan.renames, plan.conflicts, plan.waits) == ((), {}, {A, B})


def test_of_two_files_that_want_one_name_the_first_or_the_holder_gets_it():
    current = {A: "a", B: "b"}
    plan = plan_names(current, {A: "E01", B: "E01"}, videos=current)
    assert (after(current, plan), plan.conflicts) == ({A: "E01", B: "b"}, {B: "E01"})
    current = {A: "a", B: "E01"}
    assert plan_names(current, {A: "E01", B: "E01"}, videos=current).conflicts == {A: "E01"}


def test_a_subtitle_keeps_its_name_while_its_video_cannot_have_one():
    video, subtitle = ("a" * 40, 0), ("a" * 40, 1)
    current = {video: "raw.mkv", subtitle: "raw.ass"}
    wanted = {video: "E01.mkv", subtitle: "E01.zh.ass"}
    plan = plan_names(current, wanted, videos={video}, kept=["E01.mkv"])
    assert (plan.renames, plan.conflicts) == ((), {video: "E01.mkv"})
    assert plan_names(current, wanted, videos={video}, later=["E01.mkv"]).waits == {video, subtitle}


def test_names_come_from_the_release_groups_names_with_the_offset():
    files = {0: "Pack/[G] Show - 01 [1080P].mkv", 1: "Pack/[G] Show - 01 [1080P].tc.ass"}
    named = name_files(files, None, NamingRule("New", 2, 12, "advance"))
    assert named.names == {0: "New S02E13.mkv", 1: "New S02E13.zh-tw.ass"}
    assert (named.videos, named.error) == ((0,), None)


def test_the_offset_leaves_the_specials_of_a_pack():
    files = {0: "P/[G] Show - 13.mkv", 1: "P/[G] Show - 13.sc.ass", 2: "P/[G] Show - SP01.mkv", 3: "P/[G] Show - SP01.sc.ass"}
    named = name_files(files, None, NamingRule("Show", 1, -12, "advance"))
    assert named.names == {0: "Show S01E01.mkv", 1: "Show S01E01.zh.ass", 2: "Show SP 01.mkv", 3: "Show SP 01.zh.ass"}


def test_two_cuts_of_one_episode_keep_the_label_of_their_group():
    files = {0: "[G] Show [01] 【Uncut】.mkv", 1: "[G] Show [01] 【TV】.mkv", 2: "[G] Show [02].mkv"}
    pack = {i: f"[G] Show [01]/{name}" for i, name in files.items()}
    names = name_files(pack, None, RULE).names
    assert names == {0: "Show S01E01 - Uncut.mkv", 1: "Show S01E01 - TV.mkv", 2: "Show S01E02.mkv"}


@pytest.mark.parametrize("ep, show", [(1, "令和妖神斑小姐"), (2, "令和的斑小姐"), (4, "令和的斑小姐"), (5, "令和的斑小姐")])
def test_the_two_cuts_of_a_real_torrent_keep_both_labels(ep, show):
    root = f"[TV版&无修版] {show} - EP{ep:02d} [简／繁] (1080p H.264 AAC SRTx2)"
    files = {0: f"{root}/【7月】{show} {ep:02d}【TV Ver.】.mp4",
             1: f"{root}/【7月】{show} {ep:02d}【在令和时代这样没问题吗！？Ver.】.mp4"}
    named = name_files(files, root, NamingRule("令和的斑小姐", 1, 0, "advance"))
    assert named.names == {0: f"令和的斑小姐 S01E{ep:02d} - TV Ver.mp4",
                           1: f"令和的斑小姐 S01E{ep:02d} - 在令和时代这样没问题吗！？Ver.mp4"}


def test_a_label_alone_changes_no_name():
    named = name_files({0: "[Group] Title - EP04【TV Ver.】.mp4"}, "[Group] Title - EP04【TV Ver.】", RULE)
    assert named.names == {0: "Show S01E04.mp4"}


def test_every_media_and_subtitle_extension_is_named_and_nothing_else():
    root = "[Group] Show"
    files = dict(enumerate(
        [f"{root}/[Group] Show - {i:02d} [1080p]{ext}" for i, ext in enumerate(MEDIA_EXTENSIONS, 1)]
        + [f"{root}/[Group] Show - {i:02d} [1080p].chs{ext}" for i, ext in enumerate(SUBTITLE_EXTENSIONS, 1)]
        + [f"{root}/readme.txt"]))
    names = name_files(files, root, RULE).names
    assert set(files) - set(names) == {len(files) - 1}
    assert [posixpath.splitext(name)[1] for name in names.values()] == [*MEDIA_EXTENSIONS, *SUBTITLE_EXTENSIONS]


def test_two_videos_nothing_tells_apart_leave_the_torrent_as_it_is():
    files = {0: "P/[G] Show - 01.mkv", 1: "P/x/[G] Show - 01.mkv", 2: "P/[G] Show - 02.mkv", 3: "P/[G] Show - 02.sc.ass"}
    named = name_files(files, None, RULE)
    assert (named.names, named.clash) == ({}, "Show S01E01.mkv")


@pytest.mark.parametrize("files, offset, error", [
    ({0: "readme.txt"}, 0, RenameError.NO_MEDIA),
    ({0: "[G] Show - 01.mkv"}, -1, RenameError.UNPARSED),
    ({0: "P/[G] Show - 01.mkv", 1: "P/[G] Show - 02.mkv"}, -5, RenameError.UNPARSED),
])
def test_a_torrent_that_gets_no_name_says_why(files, offset, error):
    named = name_files(files, None, NamingRule("Show", 1, offset, "advance"))
    assert (named.names, named.error) == ({}, error)


@pytest.mark.parametrize("offset", [12, -1])
def test_the_episode_it_is_known_to_be_wins_over_its_names(offset):
    files = {0: "P/[G] Show - 01.mkv", 1: "P/[G] Show - 01.sc.ass"}
    named = name_files(files, None, NamingRule("Show", 1, offset, "advance"), known="E05")
    assert named.names == {0: "Show S01E05.mkv", 1: "Show S01E05.zh.ass"}


def test_a_menu_below_the_episode_it_came_with_is_no_episode():
    files = {0: "P/Extras/[G] Show - 01 Menu.mkv", 1: "P/Extras/[G] Show - 01 Menu.sc.ass",
             2: "P/[G] Show - 06v2.mkv", 3: "P/Subs/[G] Show - 06v2.sc.ass"}
    named = name_files(files, None, RULE, known="E06")
    assert named.names == {2: "Show S01E06.mkv", 3: "Show S01E06.zh.ass"}
    assert (named.videos, named.count) == ((2,), 1)


def test_a_video_below_that_reads_as_the_episode_is_no_extra():
    files = {0: "P/Main/[G] Show - 06v2.mkv", 1: "P/[G] Show - 09.mkv"}
    assert name_files(files, None, RULE, known="E06").names == {0: "Show S01E06.mkv", 1: "Show S01E09.mkv"}


def test_two_videos_side_by_side_are_both_episodes():
    files = {0: "P/[G] Show - 12.mkv", 1: "P/[G] Show - SP01.mkv"}
    assert name_files(files, None, RULE, known="E12").names == {0: "Show S01E12.mkv", 1: "Show SP 01.mkv"}


def test_a_name_read_without_the_files():
    rule = NamingRule("Show", 2, 1, "advance")
    assert name_unseen("[G] Show - 01 [1080P]", rule) == "Show S02E02"
    assert name_unseen("[G] Show [01-12][1080P]", rule) is None


@pytest.mark.parametrize("method, old, name, new", [
    ("advance", (1, "E01"), "Show S01E01", "New S02E13"),
    ("pn", (1, "E01"), "Raw Title S01E01", "Raw Title S02E13"),
    ("pn", (1, "SP01"), "Raw Title SP 01", "Raw Title S02E13"),
])
def test_an_official_name_after_an_edit(method, old, name, new):
    assert name_after_edit(name, old, "New", (2, "E13"), method) == new


def test_a_method_that_names_nothing_leaves_every_file():
    named = name_files({0: "[G] Show - 01.mkv"}, None, NamingRule("Show", 1, 0, "none"))
    assert (named.names, named.videos, named.error) == ({}, (0,), None)


@pytest.mark.parametrize("reported, wanted, same", [
    ("/downloads/Show/Season 1/", "/downloads/Show/Season 1", True),
    ("D:\\Anime\\Show\\Season 1", "D:\\Anime/Show/Season 1", True),
    ("/downloads/Bangumi/Show", "Bangumi/Show", False),
    ("/x/downloads/Show", "/downloads/Show", False),
    ("/downloads/Show/Season 1", "/downloads/Show/Season 2", False),
    ("/downloads/Show/Season 1", "//downloads//Show/./Season 1 ", True),
    ("/downloads/ Show/Season 1", "/downloads/Show/Season 1", False),
    ("/downloads/Show /Season 1", "/downloads/Show/Season 1", False),
])
def test_the_folder_qbittorrent_reports_is_the_one_asked_for(reported, wanted, same):
    assert same_folder(reported, wanted) is same


@pytest.mark.parametrize("path, holds", [
    ("/downloads", True), ("/downloads/", True), ("/downloads/Show/Season 1", True), ("D:\\downloads", False),
    ("/downloads2/Show", False), ("/ downloads/Show", False), ("/downloads/../Show", False), ("/", False),
])
def test_what_is_below_a_folder(path, holds):
    assert folder_holds("/downloads", path) is holds
    assert folder_holds("/", path) is path.startswith("/")
