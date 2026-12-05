"""ledger_plan: every plan touches only the files it was handed, places only
inbox files, gives a slot one official video, swaps in the order
prepared -> recovery -> official -> shelf, and leaves a multi-version
episode's later release to the owner.

The property tests enumerate seeded random worlds (no extra dependency)."""

import itertools
import random

import pytest

from module.domain.editions import EditionKind
from module.domain.file_classify import Classification, EpisodeVerdict
from module.domain.ledger_plan import (
    LaterRelease,
    LedgerFile,
    OpPlan,
    Refused,
    SlotTarget,
    is_multi_version,
    plan_fill,
    plan_place,
    plan_purge,
    plan_reject,
    plan_replace,
    plan_restore,
    plan_switch,
    route_later_release,
    subtitle_suffix,
)
from module.domain.ledger_states import (
    FileKind,
    OpKind,
    OpTrigger,
    Placement,
    StepAction,
)

ATTEMPT = 7
CASES = 3000


def target(slot_id: int, **kw) -> SlotTarget:
    return SlotTarget(slot_id, f"Show S01E{slot_id:02d}", f"season-{slot_id}", f"versions-{slot_id}", **kw)


def video(id_, placement=Placement.INBOX, slot_id=None, name=None, size=1000, attempt_id=ATTEMPT, **kw):
    return LedgerFile(id_, FileKind.VIDEO, placement, name or f"Show - {id_:02d}.mkv", slot_id=slot_id,
                      attempt_id=attempt_id, size=size, **kw)


def subtitle(id_, placement=Placement.INBOX, slot_id=None, name=None, attempt_id=ATTEMPT):
    return LedgerFile(id_, FileKind.SUBTITLE, placement, name or f"Show - {id_:02d}.sc.ass", slot_id=slot_id,
                      attempt_id=attempt_id)


def official_video_steps(plan: OpPlan, files: dict[int, LedgerFile]):
    return [s for s in plan.steps if s.to_placement is Placement.OFFICIAL and files[s.file_ref].kind is FileKind.VIDEO]


def random_world(rng: random.Random):
    """Files of one attempt (some not in the inbox, some of another attempt),
    a classification of them and the free slots."""
    slots = list(range(1, rng.randint(1, 4) + 1))
    files, verdicts = [], []
    for id_ in range(1, rng.randint(1, 9) + 1):
        kind = rng.choice([FileKind.VIDEO, FileKind.VIDEO, FileKind.SUBTITLE, FileKind.OTHER])
        placement = Placement.INBOX if rng.random() < 0.85 else rng.choice(list(Placement))
        attempt = ATTEMPT if rng.random() < 0.95 else ATTEMPT + 1
        slot = rng.choice(slots) if rng.random() < 0.95 else None
        name = {FileKind.VIDEO: f"v{id_}.mkv", FileKind.SUBTITLE: f"s{id_}.sc.ass", FileKind.OTHER: f"o{id_}.txt"}[kind]
        files.append(LedgerFile(id_, kind, placement, name, slot_id=slot, attempt_id=attempt,
                                size=rng.choice([100, 900, 1000])))
        if kind is not FileKind.OTHER:
            edition = rng.choice([None, *EditionKind])
            verdicts.append(EpisodeVerdict(id_, kind, slot, slot, extra=rng.random() < 0.1,
                                           edition=edition, label=edition.value if edition else None))
    stray = [EpisodeVerdict(99, FileKind.VIDEO, 1, 1)] if rng.random() < 0.05 else []
    classification = Classification(tuple(verdicts + stray), None)
    targets = {s: target(s) for s in slots if rng.random() < 0.93}
    return files, classification, targets


def test_place_properties_over_random_worlds():
    rng = random.Random(20261203)
    planned = refused = 0
    reasons: dict[str, int] = {}
    for _ in range(CASES):
        files, classification, targets = random_world(rng)
        by_id = {f.id: f for f in files}
        result = plan_place(ATTEMPT, classification, files, targets)
        if isinstance(result, Refused):
            refused += 1
            if any(f.placement is not Placement.INBOX for f in files):
                assert result.reason in ("not_in_inbox", "other_attempt")
            reasons[result.reason] = reasons.get(result.reason, 0) + 1
            continue
        planned += 1
        # 1. Every step names a file it was handed.
        assert result.file_refs <= set(by_id)
        # 2. PLACE never plans a file that is not in the inbox.
        assert all(by_id[ref].placement is Placement.INBOX for ref in result.file_refs)
        assert all(by_id[ref].attempt_id == ATTEMPT for ref in result.file_refs)
        # PLACE never leaves a video it was handed behind in the inbox.
        assert {f.id for f in files if f.kind is FileKind.VIDEO} <= result.file_refs
        # Every step into an episode's folders names the slot the file joins.
        assert all(s.target_slot_id is not None for s in result.steps if s.to_placement is not Placement.PREPARED)
        # 3. At most one official video per slot, each activated right after it lands.
        landed = [(seq, s) for seq, s in enumerate(result.steps, 1)
                  if s.to_placement is Placement.OFFICIAL and by_id[s.file_ref].kind is FileKind.VIDEO]
        assert len({s.to_parent for _, s in landed}) == len(landed)
        assert {(a.file_ref, a.after_seq) for a in result.activations} == {(s.file_ref, seq) for seq, s in landed}
        assert len({a.slot_id for a in result.activations}) == len(result.activations)
        # Subtitles are optional and come after every video.
        kinds = [by_id[s.file_ref].kind for s in result.steps]
        if FileKind.SUBTITLE in kinds:
            first_sub = kinds.index(FileKind.SUBTITLE)
            assert FileKind.VIDEO not in kinds[first_sub:]
            assert all(not s.required for s, k in zip(result.steps, kinds) if k is FileKind.SUBTITLE)
        # Nothing is trashed or sent to recovery by a first placement.
        assert {s.to_placement for s in result.steps} <= {Placement.PREPARED, Placement.OFFICIAL, Placement.SHELF}
    assert planned > 500 and refused > 300 and reasons.get("unplanned_video", 0) > 100, (planned, reasons)


@pytest.mark.parametrize("placement", [p for p in Placement if p is not Placement.INBOX])
def test_place_refuses_any_file_not_in_the_inbox(placement):
    files = [video(1, slot_id=1), video(2, placement=placement, slot_id=2)]
    verdicts = Classification((EpisodeVerdict(1, FileKind.VIDEO, 1, 1), EpisodeVerdict(2, FileKind.VIDEO, 2, 2)), None)
    result = plan_place(ATTEMPT, verdicts, files, {1: target(1), 2: target(2)})
    assert result == Refused("not_in_inbox", f"2 is {placement.value}")


def test_place_refuses_an_ambiguous_attempt():
    from module.domain.ledger_states import AttemptProblem

    classification = Classification((EpisodeVerdict(1, FileKind.VIDEO, None, None, conflict="x"),),
                                     AttemptProblem.AMBIGUOUS_EPISODE)
    assert plan_place(ATTEMPT, classification, [video(1)], {1: target(1)}).reason == "attempt_problem"


def test_place_of_a_two_edition_torrent_puts_uncensored_official_and_tv_on_the_shelf():
    files = [video(1, name="Show - 10 [TV].mkv", size=900), video(2, name="Show - 10 [无修].mkv", size=900),
             subtitle(3, name="Show - 10.sc.ass")]
    classification = Classification((
        EpisodeVerdict(1, FileKind.VIDEO, 10, 1, edition=EditionKind.TV, label="TV"),
        EpisodeVerdict(2, FileKind.VIDEO, 10, 1, edition=EditionKind.UNCENSORED, label="Uncensored"),
        EpisodeVerdict(3, FileKind.SUBTITLE, 10, 1),
    ), None)
    plan = plan_place(ATTEMPT, classification, files, {1: target(1)})
    assert [(s.file_ref, s.to_parent, s.to_name, s.to_placement, s.required) for s in plan.steps] == [
        (2, None, "Show S01E01.mkv", Placement.PREPARED, True),
        (2, "season-1", "Show S01E01.mkv", Placement.OFFICIAL, True),
        (1, "versions-1", "Show S01E01 - TV.mkv", Placement.SHELF, True),
        (3, "season-1", "Show S01E01.sc.ass", Placement.OFFICIAL, False),
    ]
    assert [(a.slot_id, a.file_ref, a.after_seq) for a in plan.activations] == [(1, 2, 2)]


def test_place_names_an_extensionless_video_by_its_mime_type():
    files = [LedgerFile(1, FileKind.VIDEO, Placement.INBOX, "[Sub] Reiwa - 11 [1080p]", slot_id=1,
                        attempt_id=ATTEMPT, mime_type="video/mp4")]
    plan = plan_place(ATTEMPT, Classification((EpisodeVerdict(1, FileKind.VIDEO, 11, 1),), None), files, {1: target(1)})
    assert plan.steps[1].to_name == "Show S01E01.mp4"


def test_fill_moves_the_one_picked_video_under_the_official_name():
    plan = plan_fill(target(1), video(2, slot_id=1, name="Show - 01 [TV].mkv"))
    assert (plan.kind, plan.trigger, plan.attempt_id) == (OpKind.PLACE, OpTrigger.OWNER, ATTEMPT)
    assert [(s.file_ref, s.to_parent, s.to_name, s.to_placement) for s in plan.steps] == [
        (2, None, "Show S01E01.mkv", Placement.PREPARED),
        (2, "season-1", "Show S01E01.mkv", Placement.OFFICIAL),
    ]
    assert [(a.slot_id, a.file_ref, a.after_seq) for a in plan.activations] == [(1, 2, 2)]


@pytest.mark.parametrize("placement", [p for p in Placement if p is not Placement.INBOX])
def test_fill_takes_only_a_video_still_in_the_inbox(placement):
    assert plan_fill(target(1), video(2, placement=placement)).reason == "not_in_inbox"
    assert plan_fill(target(1), subtitle(3)).reason == "not_a_video"


def swap_world(rng: random.Random):
    def mostly(usual, others):
        return usual if rng.random() < 0.75 else rng.choice(others)

    slot = target(1, shelf_taken=frozenset(rng.choice([(), ("Show S01E01 - Previous.mkv",)])))
    incoming = video(1, placement=mostly(Placement.INBOX, list(Placement)), slot_id=mostly(1, [None, 2]))
    outgoing = video(2, placement=mostly(Placement.OFFICIAL, list(Placement)), slot_id=mostly(1, [2]),
                     edition_kind=rng.choice([None, EditionKind.TV]))
    subs_in = [subtitle(10 + i, placement=mostly(Placement.INBOX, [Placement.TRASH]),
                        name=mostly(f"Show - 01.{tag}.ass", ["Show - 12.sc.ass"]))
               for i, tag in enumerate(["sc", "tc"][: rng.randint(0, 2)])]
    subs_out = [subtitle(20 + i, placement=mostly(Placement.OFFICIAL, [Placement.INBOX]), slot_id=1, attempt_id=3)
                for i in range(rng.randint(0, 2))]
    return slot, incoming, outgoing, subs_in, subs_out


def assert_swap_order(plan: OpPlan, incoming_id: int, outgoing_id: int):
    videos = [(s.file_ref, s.to_placement) for s in plan.steps if s.file_ref in (incoming_id, outgoing_id)]
    assert videos == [
        (incoming_id, Placement.PREPARED),
        (outgoing_id, Placement.RECOVERY),
        (incoming_id, Placement.OFFICIAL),
        (outgoing_id, Placement.SHELF),
    ]
    assert all(s.action is StepAction.MOVE for s in plan.steps)
    assert Placement.TRASH not in {s.to_placement for s in plan.steps}
    official_seq = plan.steps.index(next(s for s in plan.steps if s.file_ref == incoming_id
                                         and s.to_placement is Placement.OFFICIAL)) + 1
    assert [(a.slot_id, a.file_ref, a.after_seq) for a in plan.activations] == [(1, incoming_id, official_seq)]
    shelf = next(s for s in plan.steps if s.file_ref == outgoing_id and s.to_placement is Placement.SHELF)
    assert shelf.to_parent == "versions-1"


def test_replace_properties_over_random_worlds():
    rng = random.Random(7)
    planned = 0
    for _ in range(CASES):
        slot, incoming, outgoing, subs_in, subs_out = swap_world(rng)
        handed = {f.id: f for f in [incoming, outgoing, *subs_in, *subs_out]}
        result = plan_replace(slot, incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=False,
                              incoming_subtitles=subs_in, outgoing_subtitles=subs_out)
        if isinstance(result, Refused):
            assert (incoming.placement is not Placement.INBOX or outgoing.placement is not Placement.OFFICIAL
                    or incoming.slot_id not in (None, 1) or outgoing.slot_id != 1
                    or any(s.placement is not Placement.INBOX or "12" in s.name for s in subs_in)
                    or any(s.placement is not Placement.OFFICIAL for s in subs_out))
            continue
        planned += 1
        assert result.file_refs <= set(handed)
        assert len(official_video_steps(result, handed)) == 1
        assert_swap_order(result, incoming.id, outgoing.id)
        assert result.steps[-1].file_ref in handed
        tail = [handed[s.file_ref].kind for s in result.steps[4:]]
        assert set(tail) <= {FileKind.SUBTITLE}
        assert all(not s.required for s in result.steps[4:])
        shelved = [s.to_name for s in result.steps if s.to_placement is Placement.SHELF]
        assert len(shelved) == len(set(shelved)) and not set(shelved) & slot.shelf_taken
    assert planned > 500


def test_replace_moves_old_subtitles_to_the_shelf_before_new_ones_take_the_names():
    plan = plan_replace(target(1), video(1, slot_id=1, name="Show - 01v2.mp4"),
                        video(2, Placement.OFFICIAL, slot_id=1, name="Show S01E01.mkv"),
                        trigger=OpTrigger.AUTO, multi_version=False,
                        incoming_subtitles=[subtitle(3, name="Show - 01v2.sc.ass")],
                        outgoing_subtitles=[subtitle(4, Placement.OFFICIAL, slot_id=1, name="Show S01E01.sc.ass")])
    assert [(s.file_ref, s.to_parent, s.to_name, s.to_placement) for s in plan.steps] == [
        (1, None, "Show S01E01.mp4", Placement.PREPARED),
        (2, None, "Show S01E01.mkv", Placement.RECOVERY),
        (1, "season-1", "Show S01E01.mp4", Placement.OFFICIAL),
        (2, "versions-1", "Show S01E01 - Previous.mkv", Placement.SHELF),
        (4, "versions-1", "Show S01E01 - Previous.sc.ass", Placement.SHELF),
        (3, "season-1", "Show S01E01.sc.ass", Placement.OFFICIAL),
    ]
    assert plan.kind is OpKind.REPLACE and plan.trigger is OpTrigger.AUTO


@pytest.mark.parametrize(("upgrade", "multi", "route"), [
    (True, False, LaterRelease.AUTO_REPLACE),
    (True, True, LaterRelease.AWAITING_OWNER),
    (False, False, LaterRelease.AWAITING_OWNER),
    (False, True, LaterRelease.AWAITING_OWNER),
])
def test_a_later_release_upgrades_alone_only_on_a_single_version_episode(upgrade, multi, route):
    assert route_later_release(upgrade=upgrade, multi_version=multi) is route
    incoming, outgoing = video(1, slot_id=1), video(2, Placement.OFFICIAL, slot_id=1)
    auto = plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.AUTO, multi_version=multi)
    owner = plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=multi)
    assert isinstance(owner, OpPlan)
    assert isinstance(auto, Refused) == multi


def test_multi_version_is_a_shelf_an_edition_or_a_multi_video_torrent():
    assert not is_multi_version([video(1, Placement.OFFICIAL, slot_id=1)])
    assert is_multi_version([video(1, Placement.OFFICIAL, slot_id=1)], incoming_videos=2)
    assert is_multi_version([video(1, Placement.SHELF, slot_id=1)])
    assert is_multi_version([video(1, Placement.OFFICIAL, slot_id=1, edition_kind=EditionKind.UNCENSORED)])


@pytest.mark.parametrize(("wanted_at", "current_at"), list(itertools.product(Placement, Placement)))
def test_switch_takes_only_a_shelved_edition_and_the_official_video(wanted_at, current_at):
    wanted, current = video(1, wanted_at, slot_id=1), video(2, current_at, slot_id=1)
    result = plan_switch(target(1), wanted, current)
    if wanted_at is Placement.SHELF and current_at is Placement.OFFICIAL:
        assert_swap_order(result, 1, 2)
    else:
        assert isinstance(result, Refused)


@pytest.mark.parametrize("previous_at", list(Placement))
def test_restore_brings_back_from_the_shelf_or_recovery_never_the_trash(previous_at):
    result = plan_restore(target(1), video(1, previous_at, slot_id=1), video(2, Placement.OFFICIAL, slot_id=1))
    if previous_at in (Placement.SHELF, Placement.RECOVERY):
        assert_swap_order(result, 1, 2)
    else:
        assert isinstance(result, Refused)


def test_restore_into_an_empty_slot_has_no_recovery_step():
    plan = plan_restore(target(1), video(1, Placement.RECOVERY, slot_id=1), None)
    assert [s.to_placement for s in plan.steps] == [Placement.PREPARED, Placement.OFFICIAL]


@pytest.mark.parametrize("placement", list(Placement))
def test_reject_trashes_only_inbox_files(placement):
    result = plan_reject([video(1), subtitle(2, placement=placement)])
    if placement is Placement.INBOX:
        assert [(s.file_ref, s.action, s.to_placement, s.required) for s in result.steps] == [
            (1, StepAction.TRASH, Placement.TRASH, True), (2, StepAction.TRASH, Placement.TRASH, False)]
    else:
        assert result.reason == "not_in_inbox"


def test_reject_refuses_files_of_two_attempts():
    assert plan_reject([video(1), video(2, attempt_id=ATTEMPT + 1)]).reason == "one_attempt_only"


def test_purge_trashes_every_live_ledger_file_once_videos_first():
    files = [subtitle(1, Placement.OFFICIAL), video(2, Placement.SHELF), video(3, Placement.TRASH),
             video(4, Placement.GONE), video(5, Placement.OFFICIAL, slot_id=1)]
    plan = plan_purge(files)
    assert [s.file_ref for s in plan.steps] == [2, 5, 1]
    assert {s.to_placement for s in plan.steps} == {Placement.TRASH}
    assert plan_purge([video(3, Placement.TRASH)]).reason == "nothing_to_do"


def test_a_file_handed_twice_is_refused():
    assert plan_reject([video(1), video(1)]).reason == "file_twice"


@pytest.mark.parametrize(("name", "suffix"), [
    ("Show - 10.sc.ass", ".sc.ass"),
    ("Show - 10.zh-Hans.ass", ".zh-Hans.ass"),
    ("Show.S01E10.ass", ".ass"),
    ("[Sub] Show - 10 [1080p].srt", ".srt"),
])
def test_subtitle_suffix_keeps_only_a_language_tag(name, suffix):
    assert subtitle_suffix(name) == suffix


# Regressions of the U1 reviews (2026-12-03).


def test_place_refuses_rather_than_leave_a_video_behind():
    files = [video(1, name="Show - 11.mkv"), video(2, name="Making of.mkv")]
    unplaced = Classification((EpisodeVerdict(1, FileKind.VIDEO, 11, 1), EpisodeVerdict(2, FileKind.VIDEO, None, None)),
                              None)
    assert plan_place(ATTEMPT, unplaced, files, {1: target(1)}) == Refused("unplanned_video", "2")
    batch = Classification((EpisodeVerdict(1, FileKind.VIDEO, 11, 1), EpisodeVerdict(2, FileKind.VIDEO, 12, 2)), None)
    assert plan_place(ATTEMPT, batch, files, {1: target(1)}) == Refused("unplanned_video", "2")
    unknown = [video(1), LedgerFile(3, FileKind.UNKNOWN, Placement.INBOX, "Show - 12", attempt_id=ATTEMPT)]
    single = Classification((EpisodeVerdict(1, FileKind.VIDEO, 11, 1),), None)
    assert plan_place(ATTEMPT, single, unknown, {1: target(1)}) == Refused("unplanned_video", "3")


def test_every_step_into_an_episode_names_its_slot():
    files = [video(1, name="Show - 10 [TV].mkv"), video(2, name="Show - 10 [无修].mkv"), subtitle(3, name="Show - 10.sc.ass")]
    classification = Classification((
        EpisodeVerdict(1, FileKind.VIDEO, 10, 1, edition=EditionKind.TV, label="TV"),
        EpisodeVerdict(2, FileKind.VIDEO, 10, 1, edition=EditionKind.UNCENSORED, label="Uncensored"),
        EpisodeVerdict(3, FileKind.SUBTITLE, 10, 1),
    ), None)
    plan = plan_place(ATTEMPT, classification, files, {1: target(1)})
    assert [(s.file_ref, s.to_placement, s.target_slot_id) for s in plan.steps] == [
        (2, Placement.PREPARED, None), (2, Placement.OFFICIAL, 1), (1, Placement.SHELF, 1), (3, Placement.OFFICIAL, 1)]


def test_replace_by_a_two_video_release_shelves_the_other_video_as_a_required_step():
    incoming = video(1, name="Show - 01 [无修].mkv", edition_kind=EditionKind.UNCENSORED)
    sibling = video(3, name="Show - 01 [TV].mkv", edition_kind=EditionKind.TV)
    outgoing = video(2, Placement.OFFICIAL, slot_id=1, name="Show S01E01.mkv")
    same_episode = Classification((EpisodeVerdict(1, FileKind.VIDEO, 1, 1), EpisodeVerdict(3, FileKind.VIDEO, 1, 1)),
                                  None)
    plan = plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=True,
                        sibling_videos=[sibling], classification=same_episode)
    assert [(s.file_ref, s.to_parent, s.to_name, s.to_placement, s.required, s.target_slot_id) for s in plan.steps] == [
        (1, None, "Show S01E01.mkv", Placement.PREPARED, True, None),
        (3, "versions-1", "Show S01E01 - TV.mkv", Placement.SHELF, True, 1),
        (2, None, "Show S01E01.mkv", Placement.RECOVERY, True, None),
        (1, "season-1", "Show S01E01.mkv", Placement.OFFICIAL, True, 1),
        (2, "versions-1", "Show S01E01 - Previous.mkv", Placement.SHELF, True, 1),
    ]
    auto = plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.AUTO, multi_version=False,
                        sibling_videos=[sibling])
    assert auto == Refused(LaterRelease.AWAITING_OWNER.value)
    other_attempt = video(4, attempt_id=ATTEMPT + 1)
    assert plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=True,
                        sibling_videos=[other_attempt]).reason == "not_a_sibling_video"


def test_replace_takes_only_subtitles_of_its_own_episode():
    incoming, outgoing = video(1, name="Show - 11.mkv"), video(2, Placement.OFFICIAL, slot_id=1)
    other = subtitle(3, name="Show - 12.sc.ass")
    assert plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=False,
                        incoming_subtitles=[other]) == Refused("subtitle_of_another_episode", "3")
    own = [subtitle(4, name="Show - 11.简体.ass"), subtitle(5, name="Show - 11.繁体.ass"),
           subtitle(6, name="Show - 11.ass", slot_id=1)]
    plan = plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=False,
                        incoming_subtitles=own)
    assert [s.to_name for s in plan.steps if s.file_ref in (4, 5, 6)] == [
        "Show S01E01.简体.ass", "Show S01E01.繁体.ass", "Show S01E01.ass"]


def test_purge_claims_the_slots_of_the_files_it_trashes():
    plan = plan_purge([video(1, Placement.OFFICIAL, slot_id=4), subtitle(2, Placement.OFFICIAL, slot_id=4),
                       video(3, Placement.SHELF, slot_id=5), video(6, Placement.TRASH, slot_id=9), video(7)])
    assert plan.slots == {4, 5}


@pytest.mark.parametrize(("name", "suffix"), [
    ("Show - 10.简体.ass", ".简体.ass"),
    ("Show - 10.繁体.ass", ".繁体.ass"),
    ("Show - 10.简中.ass", ".简中.ass"),
    ("Show - 10.繁中.ass", ".繁中.ass"),
    ("Show - 10.簡體.ass", ".簡體.ass"),
    ("Show - 10.简日.ass", ".简日.ass"),
    ("Show - 10.tc.ass", ".tc.ass"),
    ("Show - 10.chs.ass", ".chs.ass"),
    ("Show - 10.cht.ass", ".cht.ass"),
    ("Show - 10.gb.ass", ".gb.ass"),
    ("Show - 10.big5.ass", ".big5.ass"),
    ("Show - 10.zh-hant.ass", ".zh-hant.ass"),
])
def test_chinese_subtitle_tags_keep_simplified_and_traditional_apart(name, suffix):
    assert subtitle_suffix(name) == suffix


# Regressions of the second U1 review round (2026-12-03): a REPLACE takes
# only videos of its own episode, shelves the release's other videos before
# the old video moves, and keeps subtitle names apart on the shelf.


def _dual_replace_world():
    incoming = video(1, name="Show E11 Uncensored.mkv", edition_kind=EditionKind.UNCENSORED)
    outgoing = video(2, Placement.OFFICIAL, slot_id=1, name="Show S01E01.mkv", edition_kind=EditionKind.TV)
    sibling = video(3, name="Show E11 TV.mkv", edition_kind=EditionKind.TV)
    return incoming, outgoing, sibling


def test_replace_refuses_an_unbound_sibling_no_classification_places_in_the_episode():
    incoming, outgoing, _ = _dual_replace_world()
    other_episode = video(4, name="Show EP12.mkv")
    unproven = plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=True,
                            sibling_videos=[other_episode])
    assert unproven == Refused("sibling_of_another_episode", "4")
    classified_elsewhere = Classification((EpisodeVerdict(1, FileKind.VIDEO, 1, 1),
                                           EpisodeVerdict(4, FileKind.VIDEO, 12, None)), None)
    assert plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=True,
                        sibling_videos=[other_episode], classification=classified_elsewhere
                        ) == Refused("sibling_of_another_episode", "4")
    bound_elsewhere = video(5, slot_id=2)
    assert plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=True,
                        sibling_videos=[bound_elsewhere]) == Refused("sibling_of_another_episode", "5")
    conflicted = Classification((EpisodeVerdict(4, FileKind.VIDEO, None, 1, conflict="seasons"),), None)
    assert plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=True,
                        sibling_videos=[other_episode], classification=conflicted
                        ) == Refused("sibling_of_another_episode", "4")


def test_replace_refuses_when_a_video_of_the_episode_is_left_out():
    incoming, outgoing, sibling = _dual_replace_world()
    group = Classification((EpisodeVerdict(1, FileKind.VIDEO, 1, 1), EpisodeVerdict(3, FileKind.VIDEO, 1, 1),
                            EpisodeVerdict(6, FileKind.VIDEO, 1, 1, extra=True)), None)
    assert plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=True,
                        sibling_videos=[sibling], classification=group) == Refused("unplanned_video", "6")
    elsewhere = Classification((EpisodeVerdict(1, FileKind.VIDEO, 2, 2),), None)
    assert plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=False,
                        classification=elsewhere) == Refused("video_of_another_episode", "1")


def test_replace_shelves_new_siblings_before_the_old_video_moves_and_keeps_shelf_subtitle_names_free():
    incoming, outgoing, sibling = _dual_replace_world()
    group = Classification((EpisodeVerdict(1, FileKind.VIDEO, 1, 1), EpisodeVerdict(3, FileKind.VIDEO, 1, 1)), None)
    taken = frozenset({"Show S01E01 - TV.mkv", "Show S01E01 - TV (2).sc.ass"})
    plan = plan_replace(target(1, shelf_taken=taken), incoming, outgoing, trigger=OpTrigger.OWNER,
                        multi_version=True, sibling_videos=[sibling], classification=group,
                        incoming_subtitles=[subtitle(6, name="Show E11 TV.sc.ass", slot_id=1),
                                            subtitle(8, name="Show E11 Uncensored.sc.ass")],
                        outgoing_subtitles=[subtitle(7, Placement.OFFICIAL, slot_id=1, name="Show S01E01.sc.ass")])
    assert [(s.file_ref, s.to_placement, s.to_name) for s in plan.steps] == [
        (1, Placement.PREPARED, "Show S01E01.mkv"),
        (3, Placement.SHELF, "Show S01E01 - TV (3).mkv"),
        (2, Placement.RECOVERY, "Show S01E01.mkv"),
        (1, Placement.OFFICIAL, "Show S01E01.mkv"),
        (2, Placement.SHELF, "Show S01E01 - TV (4).mkv"),
        (7, Placement.SHELF, "Show S01E01 - TV (4).sc.ass"),
        (6, Placement.SHELF, "Show S01E01 - TV (3).sc.ass"),
        (8, Placement.OFFICIAL, "Show S01E01.sc.ass"),
    ]
    shelved = [s.to_name for s in plan.steps if s.to_placement is Placement.SHELF]
    assert len(shelved) == len(set(shelved)) and not set(shelved) & taken


def test_replace_never_places_a_subtitle_by_its_slot_alone():
    incoming, outgoing, _ = _dual_replace_world()
    preassigned = subtitle(5, name="Show EP12.sc.ass", slot_id=1)
    assert plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=False,
                        incoming_subtitles=[preassigned]) == Refused("subtitle_of_another_episode", "5")
    of_sibling_not_handed = subtitle(6, name="Show E11 TV.sc.ass", slot_id=1)
    assert plan_replace(target(1), incoming, outgoing, trigger=OpTrigger.OWNER, multi_version=False,
                        incoming_subtitles=[of_sibling_not_handed]) == Refused("subtitle_of_another_episode", "6")


# Regressions of the third U1 review round (2026-12-03): an automatic
# replace takes the incoming video only when its classification places it
# in the slot with no conflict.


def _classified_replace(path: str, title: str, slots: dict, trigger: OpTrigger):
    from module.domain.file_classify import AttemptFile, classify_attempt

    classification = classify_attempt([AttemptFile(1, path, 1000, FileKind.VIDEO)], title, slots, season=1)
    incoming = video(1, name=path.rsplit("/", 1)[-1])
    outgoing = video(2, Placement.OFFICIAL, slot_id=11, name="Show S01E11.mkv")
    return plan_replace(target(11), incoming, outgoing, trigger=trigger, multi_version=False,
                        classification=classification)


def test_an_automatic_replace_refuses_a_video_its_classification_does_not_place_in_the_slot():
    assert _classified_replace("Show Ｓ０２Ｅ１１.mkv", "Show S01E11", {11: 11}, OpTrigger.AUTO
                               ) == Refused("ambiguous_episode", "1")
    assert _classified_replace("Show S01E11 Uncensored.mkv", "Show S01E12 [2026-12-03]", {11: 11, 12: 12},
                               OpTrigger.AUTO) == Refused("ambiguous_episode", "1")
    assert _classified_replace("Show S01E11.mkv", "[Group] Show S01E12 [2026-01]", {11: 11, 12: 12},
                               OpTrigger.AUTO) == Refused("ambiguous_episode", "1")
    assert _classified_replace("Show S01E12.mkv", "Show S01E12", {11: 11}, OpTrigger.AUTO
                               ) == Refused("video_of_another_episode", "1")
    incoming = video(1, name="Show S01E11.mkv")
    outgoing = video(2, Placement.OFFICIAL, slot_id=11, name="Show S01E11.mkv")
    unclassified = Classification((EpisodeVerdict(9, FileKind.VIDEO, 11, 11),), None)
    assert plan_replace(target(11), incoming, outgoing, trigger=OpTrigger.AUTO, multi_version=False,
                        classification=unclassified) == Refused("unclassified_video", "1")


def test_a_replace_of_a_video_classified_into_the_slot_or_picked_by_the_owner_still_plans():
    auto = _classified_replace("Show S01E11.mkv", "Show S01E11 [2026-12-03]", {11: 11}, OpTrigger.AUTO)
    assert isinstance(auto, OpPlan) and auto.trigger is OpTrigger.AUTO
    assert [(s.file_ref, s.to_placement) for s in auto.steps][:2] == [(1, Placement.PREPARED), (2, Placement.RECOVERY)]
    picked = _classified_replace("Show Ｓ０２Ｅ１１.mkv", "Show S01E11", {11: 11}, OpTrigger.OWNER)
    assert isinstance(picked, OpPlan) and picked.trigger is OpTrigger.OWNER
    assert _classified_replace("Show S01E12.mkv", "Show S01E12", {11: 11, 12: 12}, OpTrigger.OWNER
                               ) == Refused("video_of_another_episode", "1")
    plain = plan_replace(target(11), video(1), video(2, Placement.OFFICIAL, slot_id=11), trigger=OpTrigger.AUTO,
                         multi_version=False)
    assert isinstance(plain, OpPlan)


# Regressions of the fourth U1 review round (2026-12-03): a trigger, kind or
# placement handed as its value is that enum, so ``"auto"`` is checked as
# ``OpTrigger.AUTO``; a value that names none raises.


def test_an_automatic_replace_by_the_triggers_value_is_checked_as_automatic():
    for trigger in (OpTrigger.AUTO, "auto"):
        assert _classified_replace("Show Ｓ０２Ｅ１１.mkv", "Show S01E11", {11: 11}, trigger
                                   ) == Refused("ambiguous_episode", "1"), trigger
        assert _classified_replace("Show S01E11.mkv", "[Group] Show S01E12 [2026-1]", {11: 11, 12: 12}, trigger
                                   ) == Refused("ambiguous_episode", "1"), trigger
        assert plan_replace(target(11), video(1), video(2, Placement.OFFICIAL, slot_id=11), trigger=trigger,
                            multi_version=True) == Refused("awaiting_owner"), trigger
    owner = _classified_replace("Show Ｓ０２Ｅ１１.mkv", "Show S01E11", {11: 11}, "owner")
    assert isinstance(owner, OpPlan) and owner.trigger is OpTrigger.OWNER
    with pytest.raises(ValueError):
        _classified_replace("Show S01E11.mkv", "Show S01E11", {11: 11}, "automatic")


def test_a_place_by_the_triggers_value_is_that_trigger():
    from module.domain.file_classify import AttemptFile, classify_attempt

    classification = classify_attempt([AttemptFile(1, "Show S01E11.mkv", 1000, FileKind.VIDEO)], "Show S01E11",
                                      {11: 11}, season=1)
    plan = plan_place(ATTEMPT, classification, [video(1, name="Show S01E11.mkv")], {11: target(11)}, "auto")
    assert isinstance(plan, OpPlan) and plan.trigger is OpTrigger.AUTO
    with pytest.raises(ValueError):
        plan_place(ATTEMPT, classification, [video(1, name="Show S01E11.mkv")], {11: target(11)}, "robot")


def test_a_ledger_file_or_plan_handed_values_holds_their_enums():
    from module.domain.ledger_plan import StepPlan

    f = LedgerFile(1, "video", "shelf", "a.mkv", edition_kind="tv")
    assert (f.kind, f.placement, f.edition_kind) == (FileKind.VIDEO, Placement.SHELF, EditionKind.TV)
    assert is_multi_version([f])
    step = StepPlan(1, "trash", None, None, "trash")
    assert (step.action, step.to_placement) == (StepAction.TRASH, Placement.TRASH)
    plan = OpPlan("reject", "owner", 1, (step,))
    assert (plan.kind, plan.trigger) == (OpKind.REJECT, OpTrigger.OWNER)
    for bad in (lambda: LedgerFile(1, "movie", "inbox", "a"), lambda: LedgerFile(1, "video", "attic", "a"),
                lambda: StepPlan(1, "copy", None, None, "trash"), lambda: OpPlan("place", "robot", 1, ())):
        with pytest.raises(ValueError):
            bad()
