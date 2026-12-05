"""file_classify: pair files with manifest entries by path only, and give a
video an episode only when every source agrees."""

import pytest

from module.domain.editions import EditionKind
from module.domain.file_classify import (
    AttemptFile,
    SeenFile,
    classify_attempt,
    match_manifest,
)
from module.domain.ledger_states import AttemptProblem, FileKind
from module.domain.torrent_manifest import Manifest, ManifestFile

ROOT = "[Sub] Show - 10 [TV&Uncut]"


def manifest(*files: tuple[str, int, FileKind]) -> Manifest:
    return Manifest("a" * 40, ROOT, tuple(ManifestFile(i, p, s, k) for i, (p, s, k) in enumerate(files)))


def test_paths_match_exactly_or_cleaned_and_report_the_rest():
    m = manifest((f"{ROOT}/TV/Show: 10.mp4", 700, FileKind.VIDEO), (f"{ROOT}/Show - 10.ass", 5, FileKind.SUBTITLE),
                 (f"{ROOT}/Uncut/Show - 10.mp4", 900, FileKind.VIDEO))
    result = match_manifest(m, [SeenFile(f"{ROOT}/TV/Show： 10.mp4", 700), SeenFile(f"{ROOT}/Uncut/Show - 10.mp4", 900),
                                SeenFile(f"{ROOT}/x10.mp4", 5)])
    assert [(seen, e.index) for seen, e in result.matched] == [(f"{ROOT}/TV/Show： 10.mp4", 0),
                                                             (f"{ROOT}/Uncut/Show - 10.mp4", 2)]
    assert result.unmatched_files == (f"{ROOT}/x10.mp4",)
    assert [e.index for e in result.missing_optional] == [1] and result.missing_required == ()
    assert result.problem is AttemptProblem.UNMATCHED_FILES


def test_a_single_file_saved_with_no_extension_still_matches():
    m = Manifest("a" * 40, "[Sub] Reiwa - 11 [1080p].mp4",
                 (ManifestFile(0, "[Sub] Reiwa - 11 [1080p].mp4", 500, FileKind.VIDEO),))
    result = match_manifest(m, [SeenFile("[Sub] Reiwa - 11 [1080p]", 500)])
    assert [e.index for _, e in result.matched] == [0] and result.problem is None


def test_size_and_depth_alone_never_pair_a_file():
    m = manifest((f"{ROOT}/Show - 10.mp4", 900, FileKind.VIDEO))
    result = match_manifest(m, [SeenFile(f"{ROOT}/renamed.mp4", 900)])
    assert result.matched == ()
    assert result.unmatched_files == (f"{ROOT}/renamed.mp4",)
    assert [e.index for e in result.missing_required] == [0]


def test_a_known_size_that_differs_refuses_the_pair():
    result = match_manifest(manifest((f"{ROOT}/a.mp4", 900, FileKind.VIDEO)), [SeenFile(f"{ROOT}/a.mp4", 899)])
    assert result.matched == () and result.unmatched_files == (f"{ROOT}/a.mp4",)


def test_a_cleaned_key_two_entries_share_pairs_neither():
    m = manifest((f"{ROOT}/a:b.mp4", 1, FileKind.VIDEO), (f"{ROOT}/a：b.mp4", 1, FileKind.VIDEO))
    result = match_manifest(m, [SeenFile(f"{ROOT}/a_b.mp4", 1)])
    assert result.matched == () and len(result.missing_required) == 2


def video(ref, path, size=900):
    return AttemptFile(ref, path, size, FileKind.VIDEO)


SLOTS = {1: 101, 2: 102, 10: 110}


def test_title_saying_10_and_files_saying_01_and_02_is_ambiguous():
    files = [video(1, f"{ROOT}/Show - 01.mp4"), video(2, f"{ROOT}/Show - 02.mp4")]
    result = classify_attempt(files, "[Sub] Show - 10 [1080p]", SLOTS)
    assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE
    assert all(v.slot_id is None and "torrent title says 10" in v.conflict for v in result.verdicts)


def test_a_folder_that_disagrees_with_its_file_is_ambiguous():
    result = classify_attempt([video(1, "Show - 02/Show - 01.mp4")], "[Sub] Show [01-12]", SLOTS)
    assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE
    assert result.verdicts[0].slot_id is None


def test_agreeing_sources_give_the_slot_and_a_batch_title_or_season_folder_says_nothing():
    batch = classify_attempt([video(1, "[Sub] Show [01-12]/Season 1/Show - 02.mp4")], "[Sub] Show [01-12][1080p]", SLOTS)
    assert batch.problem is None and batch.verdicts[0].slot_id == 102
    single = classify_attempt([video(1, "[Sub] Show - 10 [1080p].mp4")], "[Sub] Show - 10 [1080p]", SLOTS)
    assert single.problem is None and (single.verdicts[0].episode, single.verdicts[0].slot_id) == (10, 110)


def test_a_two_edition_torrent_gives_each_video_its_edition_and_subtitles_their_episode():
    files = [video(1, f"{ROOT}/TV/Show - 10 [TV].mkv"), video(2, f"{ROOT}/Uncut/Show - 10 [无修].mkv"),
             video(3, f"{ROOT}/Show - 10 NCOP.mkv", size=50), AttemptFile(4, f"{ROOT}/Show - 10.sc.ass", 5, FileKind.SUBTITLE),
             AttemptFile(5, f"{ROOT}/readme.txt", 5, FileKind.OTHER)]
    result = classify_attempt(files, "[Sub] Show - 10 [TV版&無修版]", SLOTS)
    assert result.problem is None
    got = {v.file_ref: (v.slot_id, v.extra, v.edition, v.label) for v in result.verdicts}
    assert got == {1: (110, False, EditionKind.TV, "TV"), 2: (110, False, EditionKind.UNCENSORED, "Uncensored"),
                   3: (110, True, None, None), 4: (110, False, None, None)}


def test_two_full_videos_no_edition_tells_apart_are_ambiguous():
    files = [video(1, f"{ROOT}/a/Show - 10.mkv"), video(2, f"{ROOT}/b/Show - 10.mkv")]
    result = classify_attempt(files, "[Sub] Show - 10", SLOTS)
    assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE
    assert {v.slot_id for v in result.verdicts} == {None}


REIWA = "令和的斑小姐"


def reiwa_release(ep):
    return f"[TV版&无修版] {REIWA} - EP{ep} [简／繁] (1080p H.264 AAC SRTx2)"


@pytest.mark.parametrize("ep,tv_size,uncut_size", [(11, 752_730_106, 1_446_775_045), (12, 752_786_470, 1_448_703_267)])
def test_a_file_named_tv_in_a_folder_naming_both_editions_is_the_tv_cut(ep, tv_size, uncut_size):
    root = reiwa_release(ep)
    files = [video(1, f"{root}/【7月】{REIWA} {ep}【TV Ver.】.mp4", tv_size),
             video(2, f"{root}/【7月】{REIWA} {ep}【在令和时代这样没问题吗！？Ver.】.mp4", uncut_size)]
    result = classify_attempt(files, root, {ep: 100 + ep})
    assert result.problem is None
    got = {v.file_ref: (v.slot_id, v.edition, v.label) for v in result.verdicts}
    assert got == {1: (100 + ep, EditionKind.TV, "TV Ver"),
                   2: (100 + ep, EditionKind.UNCENSORED, "在令和时代这样没问题吗！？Ver")}


@pytest.mark.parametrize("names", [
    ("Show - 10 [A].mkv", "Show - 10 [B].mkv"),
    ("Show - 10 [TV][无修].mkv", "Show - 10 [B].mkv"),
    ("Show - 10 [TV].mkv", "Show - 10 [TV 2].mkv"),
], ids=["no-tag", "both-tags", "two-tv"])
def test_videos_whose_own_names_tell_no_editions_apart_in_a_folder_naming_both_stay_ambiguous(names):
    root = "[Sub] Show - 10 [TV版&无修版]"
    files = [video(i, f"{root}/{name}") for i, name in enumerate(names, start=1)]
    result = classify_attempt(files, root, SLOTS)
    assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE
    assert {(v.slot_id, v.edition) for v in result.verdicts} == {(None, None)}


def test_a_folder_naming_one_edition_still_decides_and_a_name_that_disagrees_with_it_is_ambiguous():
    root = "[Sub] Show - 10"
    by_folder = classify_attempt([video(1, f"{root}/TV/Show - 10.mkv"), video(2, f"{root}/无修/Show - 10.mkv")],
                                 root, SLOTS)
    assert {v.file_ref: v.edition for v in by_folder.verdicts} == {1: EditionKind.TV, 2: EditionKind.UNCENSORED}
    clash = classify_attempt([video(1, f"{root}/无修/Show - 10 [TV].mkv"), video(2, f"{root}/x/Show - 10.mkv")],
                             root, SLOTS)
    assert clash.problem is AttemptProblem.AMBIGUOUS_EPISODE


@pytest.mark.parametrize("root,conflicting", [
    ("[Sub] Show - 10 [TV版&无修版]", "Show - 10 [TV][无修].mkv"),
    ("[Sub] Show - 10 [TV版&无修版]", "Show - 10 TV Uncensored.mkv"),
    ("[Sub] Show - 10", "Show - 10 [TV][无修].mkv"),
], ids=["dual-tag-name", "dual-tag-words", "plain-root"])
def test_a_video_whose_own_name_writes_both_editions_waits_for_the_owner_beside_a_tv_cut(root, conflicting):
    files = [video(1, f"{root}/Show - 10 [TV].mkv", 700), video(2, f"{root}/{conflicting}", 900)]
    result = classify_attempt(files, root, SLOTS)
    assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE
    assert {(v.slot_id, v.edition) for v in result.verdicts} == {(None, None)}


def test_an_attempt_with_no_video_says_why():
    unknown = classify_attempt([AttemptFile(1, "Reiwa - 11", 5, FileKind.UNKNOWN)], "Reiwa - 11", SLOTS)
    assert unknown.problem is AttemptProblem.NO_EXTENSION
    other = classify_attempt([AttemptFile(1, "a.txt", 5, FileKind.OTHER)], "Reiwa - 11", SLOTS)
    assert other.problem is AttemptProblem.NO_MEDIA


# Regressions of the U1 reviews (2026-12-03): seasons, every folder above a
# file, videos no source places, sizes not known, one path listed twice.


def test_seasons_written_out_must_agree():
    cross = classify_attempt([video(1, "Show S02E11.mkv")], "Show S01E11", {11: 811})
    assert cross.problem is AttemptProblem.AMBIGUOUS_EPISODE and cross.verdicts[0].slot_id is None
    assert "S2" in cross.verdicts[0].conflict and "S1" in cross.verdicts[0].conflict
    folder = classify_attempt([video(1, "Root/Season 2/Show - 11.mkv")], "[Sub] Show - 11", {11: 811}, season=1)
    assert folder.problem is AttemptProblem.AMBIGUOUS_EPISODE and folder.verdicts[0].slot_id is None


def test_a_name_with_no_season_written_says_nothing_about_the_season():
    plain = classify_attempt([video(1, "[Sub] Show EP11.mkv")], "[Sub] Show EP11", {11: 811}, season=2)
    assert plain.problem is None and plain.verdicts[0].slot_id == 811
    agreed = classify_attempt([video(1, "Show S02E11.mkv")], "[Sub] Show S2 - 11", {11: 811}, season=2)
    assert agreed.problem is None and (agreed.verdicts[0].slot_id, agreed.verdicts[0].season) == (811, 2)


def test_every_folder_above_a_file_is_a_source():
    nested = classify_attempt([video(1, "Root/Show S01E12/Video/Show S01E11.mkv")], "[Sub] Show", {11: 811, 12: 812})
    assert nested.problem is AttemptProblem.AMBIGUOUS_EPISODE and nested.verdicts[0].slot_id is None


def test_a_video_no_source_places_makes_the_attempt_ambiguous():
    result = classify_attempt([video(1, "B/Show - 11.mkv"), video(2, "B/Making of.mkv")], "[Sub] Show [01-12]",
                              {11: 811})
    assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE
    assert {v.file_ref: v.slot_id for v in result.verdicts} == {1: 811, 2: None}


def test_a_full_video_of_unknown_size_never_loses_to_a_preview():
    files = [video(1, f"{ROOT}/Show - 10.mkv", size=None), video(2, f"{ROOT}/Show - 10 PV.mkv", size=80)]
    result = classify_attempt(files, "[Sub] Show - 10", SLOTS)
    assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE and {v.slot_id for v in result.verdicts} == {None}
    alone = classify_attempt([video(1, f"{ROOT}/Show - 10.mkv", size=None)], "[Sub] Show - 10", SLOTS)
    assert alone.problem is None and alone.verdicts[0].slot_id == 110


def test_a_file_still_of_unknown_kind_holds_the_attempt():
    result = classify_attempt([video(1, "Show - 10.mkv"), AttemptFile(2, "Show - 11", 900, FileKind.UNKNOWN)],
                              "[Sub] Show [10-11]", SLOTS)
    assert result.problem is AttemptProblem.NO_EXTENSION


def test_one_file_listed_twice_is_one_file_and_two_files_on_one_path_pair_nothing():
    m = manifest((f"{ROOT}/a.mp4", 900, FileKind.VIDEO), (f"{ROOT}/b.mp4", 900, FileKind.VIDEO))
    twice = match_manifest(m, [SeenFile(f"{ROOT}/a.mp4", 900, "id-a"), SeenFile(f"{ROOT}/a.mp4", 900, "id-a")])
    assert [e.index for _, e in twice.matched] == [0] and twice.unmatched_files == ()
    clash = match_manifest(m, [SeenFile(f"{ROOT}/a.mp4", 900, "id-a"), SeenFile(f"{ROOT}/a.mp4", 900, "id-x"),
                               SeenFile(f"{ROOT}/b.mp4", 900, "id-b")])
    assert [e.index for _, e in clash.matched] == [1]
    assert clash.unmatched_files == (f"{ROOT}/a.mp4", f"{ROOT}/a.mp4")
    assert [e.index for e in clash.missing_required] == [0] and clash.problem is AttemptProblem.UNMATCHED_FILES


# Regressions of the second U1 review round (2026-12-03): full-width
# seasons, dates in a title, two seasons of one episode in a pack, and bare
# numbers in folder names.


def test_a_full_width_season_is_read_as_its_ascii_form():
    result = classify_attempt([video(1, "Show Ｓ０２Ｅ１１.mkv")], "Show S01E11", {11: 811}, season=1)
    assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE and result.verdicts[0].slot_id is None
    assert "S2" in result.verdicts[0].conflict
    agreed = classify_attempt([video(1, "Show Ｓ０１Ｅ１１.mkv")], "Show S01E11", {11: 811}, season=1)
    assert agreed.problem is None and agreed.verdicts[0].slot_id == 811


def test_a_date_in_the_title_is_not_a_batch_and_keeps_its_episode_mark():
    for date in ("2026-12-03", "2026.12.03", "2026/12/03", "2026_12_03", "2026年12月3日"):
        differs = classify_attempt([video(1, "Show S01E11.mkv")], f"[Fansub] Show S01E12 [{date}]", {11: 811, 12: 812})
        assert differs.problem is AttemptProblem.AMBIGUOUS_EPISODE, date
        assert "torrent title says S1 12" in differs.verdicts[0].conflict, date
        same = classify_attempt([video(1, "Show S01E11.mkv")], f"[Fansub] Show S01E11 [{date}]", {11: 811})
        assert same.problem is None and same.verdicts[0].slot_id == 811, date


def test_videos_of_one_episode_that_write_different_seasons_get_no_slot():
    files = [video(1, "Pack/TV/Show S01E11.mkv"), video(2, "Pack/Uncensored/Show S02E11.mkv")]
    result = classify_attempt(files, "Show 01-12", {11: 211, 12: 212})
    assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE
    assert {v.file_ref: v.slot_id for v in result.verdicts} == {1: None, 2: None}
    assert all("S1 and S2" in v.conflict for v in result.verdicts)
    one_season = classify_attempt([video(1, "Pack/TV/Show S01E11.mkv"), video(2, "Pack/Uncensored/Show EP11.mkv")],
                                  "Show 01-12", {11: 211})
    assert {v.slot_id for v in one_season.verdicts} == {211}


def test_a_bare_number_at_the_end_of_a_folder_is_not_an_episode():
    for folder in ("Show 2026", "Show 86", "86", "2026"):
        result = classify_attempt([video(1, f"{folder}/Video/EP11.mkv")], "Show EP11", {11: 811}, season=1)
        assert result.problem is None and result.verdicts[0].slot_id == 811, folder
    for folder in ("Show S01E12", "Show EP12", "Show E12", "Show 第12話", "[Sub] Show - 12 [1080p]",
                   "[Sub][Show][12][1080p]"):
        result = classify_attempt([video(1, f"{folder}/Show EP11.mkv")], "Show EP11", {11: 811, 12: 812})
        assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE, folder


# Regressions of the third U1 review round (2026-12-03): a year-month tag is
# a date, not a batch range, and a season written with three digits is read.


def test_a_year_month_tag_is_not_a_batch_and_keeps_its_episode_mark():
    for tag in ("2026-01", "2026.01", "2026/12", "2026_10", "2026年1月"):
        differs = classify_attempt([video(1, "Show S01E11.mkv")], f"[Group] Show S01E12 [{tag}]", {11: 811, 12: 812})
        assert differs.problem is AttemptProblem.AMBIGUOUS_EPISODE, tag
        assert differs.verdicts[0].slot_id is None and "torrent title says S1 12" in differs.verdicts[0].conflict, tag
        same = classify_attempt([video(1, "Show S01E11.mkv")], f"[Group] Show S01E11 [{tag}]", {11: 811})
        assert same.problem is None and same.verdicts[0].slot_id == 811, tag


def test_batch_ranges_and_half_episodes_still_read_as_before():
    for title in ("[Group] Show [01-12]", "[Group] Show 01-24 [1080p]"):
        pack = classify_attempt([video(1, f"{title}/Show S01E11.mkv")], title, {11: 811})
        assert pack.problem is None and pack.verdicts[0].slot_id == 811, title
    marked = classify_attempt([video(1, "Show S01E11.mkv")], "[Group] Show EP01-12", {1: 801, 11: 811})
    assert marked.problem is AttemptProblem.AMBIGUOUS_EPISODE and marked.verdicts[0].slot_id is None
    half = classify_attempt([video(1, "Show EP11.5.mkv")], "[Group] Show EP11.5", {11.5: 815})
    assert half.problem is None and half.verdicts[0].episode == 11.5 and half.verdicts[0].slot_id == 815


def test_a_three_digit_season_is_read():
    result = classify_attempt([video(1, "Show S002E11.mkv")], "Show S01E11", {11: 811}, season=1)
    assert result.problem is AttemptProblem.AMBIGUOUS_EPISODE and result.verdicts[0].slot_id is None
    assert "S2" in result.verdicts[0].conflict
    agreed = classify_attempt([video(1, "Show S001E11.mkv")], "Show S01E11", {11: 811}, season=1)
    assert agreed.problem is None and agreed.verdicts[0].slot_id == 811


# Regressions of the fourth U1 review round (2026-12-03): a year-month tag
# with a month of one digit is a date too, never a batch range.


def test_a_year_month_tag_of_one_digit_is_not_a_batch_and_keeps_its_episode_mark():
    for tag in ("2026-1", "2026.9", "2026/3", "2026_7", "1999-1"):
        differs = classify_attempt([video(1, "Show S01E11.mkv")], f"[Group] Show S01E12 [{tag}]", {11: 811, 12: 812})
        assert differs.problem is AttemptProblem.AMBIGUOUS_EPISODE, tag
        assert differs.verdicts[0].slot_id is None and "torrent title says S1 12" in differs.verdicts[0].conflict, tag
        same = classify_attempt([video(1, "Show S01E11.mkv")], f"[Group] Show S01E11 [{tag}]", {11: 811})
        assert same.problem is None and same.verdicts[0].slot_id == 811, tag
    for title in ("[Group] Show [01-12]", "[Group] Show 01-24 [1080p]", "[Group] Show [1-9]"):
        pack = classify_attempt([video(1, f"{title}/Show S01E11.mkv")], title, {11: 811})
        assert pack.problem is None and pack.verdicts[0].slot_id == 811, title
    half = classify_attempt([video(1, "Show EP11.5.mkv")], "[Group] Show EP11.5 [2026-1]", {11.5: 815})
    assert half.problem is None and half.verdicts[0].slot_id == 815


def test_a_kind_handed_as_its_value_is_the_kind():
    from module.domain.file_classify import AttemptFile

    assert AttemptFile(1, "Show S01E11.mkv", 900, "video") == video(1, "Show S01E11.mkv")
    with pytest.raises(ValueError):
        AttemptFile(1, "Show S01E11.mkv", 900, "movie")


# Regression of the first U2 review round (2026-12-03): a year-month tag
# starts after a bracket, a space or the start, never right after a letter or
# a digit, so a four-digit half episode is no date.


def test_a_four_digit_half_episode_is_not_a_date():
    half = classify_attempt([video(1, "Show S01E2001.1.mkv")], "[Group] Show S01E2001.1", {2001.1: 821})
    assert half.problem is None and half.verdicts[0].slot_id == 821
    for tag in ("[2026-1]", "[2026.9]", "[2026/3]", "[2026_7]", "[2026年1月]", "2026-1"):
        differs = classify_attempt([video(1, "Show S01E11.mkv")], f"[Group] Show S01E12 {tag}", {11: 811, 12: 812})
        assert differs.problem is AttemptProblem.AMBIGUOUS_EPISODE, tag
