"""Why a ledger op stopped is written and read back in one place
(``domain/stop_record.py``): the version center sends facts, rows of every
build read as the same facts, and the answers it offers for a stopped op are
the ones the executor accepts."""

from __future__ import annotations

from itertools import count
from typing import Optional

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from module.concurrency.mutation import checked_entry, serialized
from module.domain.ledger_states import (
    CloudOrigin,
    FileKind,
    OpKind,
    OpState,
    OpTrigger,
    Placement,
    Seen,
    StepAction,
    StepState,
)
from module.domain.models.episode_version import EpisodeSlot
from module.domain.models.ledger import CloudFile, LedgerOp, LedgerStep
from module.domain.models.series import Series
from module.domain.relocate import Place, Relocation
from module.domain.stop_record import (
    HeldName,
    OpenWrite,
    OpStop,
    Unprovable,
    Writes,
    read_op,
    read_step,
)
from module.services.ledger_center import attention
from module.services.ledger_executor import PASSES_FOR_OWNER, OwnerRefused
from module.services.ledger_ops import Result
from tests.inbox_helpers import ledger_session
from tests.ledger_ops_helpers import MKV, Owner
from tests.test_ledger.test_lost_ledger_writes import lose, ready
from tests.tidy_helpers import SEASON

SRT = "application/x-subrip"
NAMES = ["It's Show", "Show (Uncut)", "葬送のフリーレン"]


@pytest.fixture
async def ow(tmp_path):
    async with ledger_session(tmp_path / "stop.db") as session:
        yield Owner(session)


async def sent(ow) -> dict:
    """``GET /ledger/attention``, read by a session of its own as a request
    reads it."""
    async with AsyncSession(ow.session.bind, expire_on_commit=False) as fresh:
        return await attention(fresh)


async def sent_facts(ow) -> dict:
    """The one stopped op as the version center sends it."""
    (item,) = (await sent(ow))["ops"]
    return item


def stop_facts(step: Optional[int], *, dead_read: Optional[str] = None, read_in_place: bool = False,
               unprovable: Optional[str] = None) -> dict:
    return {"step": step, "dead_read": dead_read, "read_in_place": read_in_place, "unprovable": unprovable}


def step_of(item: dict, seq: int) -> dict:
    return next(s for s in item["steps"] if s["seq"] == seq)


async def titled(ow, title: str) -> None:
    """Every rule of the test is of a show called ``title``."""
    series = Series(canonical_title=title, normalized_title="show", season=1, root_path="Bangumi-dev/Show")
    ow.session.add(series)
    await ow.session.commit()
    ow._series = series.id


async def held_in_season(ow, name: str) -> str:
    return ow.drive.put_file(await ow.drive.ensure_folder(SEASON), name, size=1)


@pytest.mark.parametrize("title", NAMES)
async def test_a_stranger_under_the_official_name_is_named_and_kept(ow, title):
    await titled(ow, title)
    held = f"{title} S01E03.mp4"
    theirs = await held_in_season(ow, held)
    _, attempt = await ow.single()
    await ow.tidy_attempt(attempt)

    item = await sent_facts(ow)

    assert (item["error_code"], item["name_taken"], item["actions"]) == ("name_taken", held, ["retry", "discard"])
    (failed,) = [s for s in item["steps"] if s["state"] == "failed"]
    assert item["stop"] == stop_facts(failed["seq"])
    assert (await ow.op("discard", item["op_id"])).result is Result.DONE
    (kept,) = await ow.rows(CloudFile, CloudFile.file_id == theirs)
    assert (kept.placement, kept.seen_name) == (Placement.OFFICIAL, held)


@pytest.mark.parametrize("title", NAMES)
async def test_a_subtitle_on_a_taken_name_says_what_holds_it(ow, title):
    await titled(ow, title)
    held = f"{title} S01E03.eng.srt"
    theirs = await held_in_season(ow, held)
    files = {"[A] Show - 03 [1080p].mkv": (700, MKV), "[A] Show - 03 [1080p].eng.srt": (30, SRT)}
    _, attempt = await ow.single("[A] Show - 03 [1080p]", files=files)
    await ow.tidy_attempt(attempt)

    answer = await sent(ow)

    (waiting,) = answer["subtitles"]
    (subtitle,) = waiting["files"]
    assert answer["ops"] == []
    assert subtitle["blocked_by"] == {"name": held, "file_id": theirs, "in_ledger": False}


async def place_one(ow, on_move) -> tuple[str, str]:
    """One download the tidy places, ``on_move(video)`` run before its first
    move: ``(video file ID, its inbox folder)``."""
    _, attempt = await ow.single()
    (video,) = await ow.ledger(attempt)
    file_id = video.file_id
    inbox = ow.drive.nodes[file_id].parent_id

    def first_move(name, args):
        if name == "move" and args[0] == file_id:
            ow.drive.on_call = None
            on_move(file_id)

    ow.drive.on_call = first_move
    await ow.tidy_attempt(attempt)
    return file_id, inbox


async def test_a_file_lost_before_its_move(ow):
    def trash(file_id):
        ow.drive.nodes[file_id].trashed = True

    await place_one(ow, trash)

    item = await sent_facts(ow)

    assert (item["error_code"], item["name_taken"], item["stop"]) == ("file_lost", None, stop_facts(1))
    assert step_of(item, 1)["file"]["seen"] == "trashed"


async def test_a_refused_write(ow):
    await place_one(ow, lambda _: ow.drive.fail_next_write("refuse"))

    item = await sent_facts(ow)

    assert (item["error_code"], item["stop"]) == ("write_refused", stop_facts(1))
    assert step_of(item, 1)["open_write"] is None
    assert item["actions"] == ["retry", "discard"]


async def move_never_done(ow) -> tuple[str, str]:
    """A PLACE whose first move PikPak accepted and has not run, one pass
    in: ``(video file ID, its inbox folder)``."""
    return await place_one(ow, lambda _: ow.drive.fail_next_write("noop"))


async def passes(ow, n: int = PASSES_FOR_OWNER - 1) -> None:
    for _ in range(n):
        await ow.tidy_pass()


async def plant(ow, step_id: int, detail: str) -> None:
    with checked_entry("a step as an earlier executor left it"):
        async with serialized(ow.session):
            row = await ow.session.get(LedgerStep, step_id, populate_existing=True)
            row.detail = detail
            await ow.session.commit()


async def test_an_unconfirmed_write_reading_live(ow):
    _, inbox = await move_never_done(ow)
    await passes(ow)

    item = await sent_facts(ow)

    assert (item["error_code"], item["stop"], item["actions"]) == ("write_unconfirmed", stop_facts(1), ["retry"])
    assert step_of(item, 1)["open_write"] == {
        "segment": "move", "target": item["prepared_folder_id"], "source": inbox}


async def test_an_unconfirmed_write_reading_trashed_had_already_lost_its_proof(ow):
    file_id, _ = await move_never_done(ow)
    ow.drive.nodes[file_id].trashed = True
    await passes(ow)

    item = await sent_facts(ow)

    assert item["stop"] == stop_facts(1, dead_read="trashed", unprovable="proof_lost")


async def test_an_unconfirmed_write_an_earlier_build_sent(ow):
    await move_never_done(ow)
    (step, *_) = await ow.rows(LedgerStep)
    prepared = (await ow.ops())[-1].prepared_folder_id
    await plant(ow, step.id, f"may_land=move:{prepared}; open=move:{prepared}")
    await passes(ow, PASSES_FOR_OWNER)

    item = await sent_facts(ow)

    assert item["stop"] == stop_facts(1, unprovable="earlier_build")
    assert step_of(item, 1)["open_write"] == {"segment": "move", "target": prepared, "source": None}


async def test_a_file_not_visible_under_an_open_write_stops_nothing(ow):
    file_id, _ = await move_never_done(ow)
    ow.drive.blind(file_id, times=1000)
    await passes(ow, PASSES_FOR_OWNER + 1)

    assert (await sent(ow))["ops"] == []


async def test_a_file_gone_under_an_open_write_is_lost(ow):
    file_id, _ = await move_never_done(ow)
    ow.drive.vanish(file_id)
    await passes(ow)

    item = await sent_facts(ow)

    assert (item["error_code"], item["stop"]) == ("file_lost", stop_facts(1))
    assert step_of(item, 1)["open_write"] is None


@pytest.mark.parametrize(("table", "when", "read_in_place", "in_step"), [
    ("cloud_file", "OLD.id = {new} AND OLD.placement = 'prepared'", True, True),
    ("ledger_step", "NEW.state = 'sent' AND NEW.to_placement = 'official'", False, True),
    ("cloud_file", "OLD.id = {new} AND OLD.op_id IS NOT NULL AND NEW.op_id IS NULL", False, False),
], ids=["read in place", "never sent", "end of the op"])
async def test_a_write_the_database_lost(ow, table, when, read_in_place, in_step):
    slot, member, _, new, _ = await ready(ow)
    await lose(ow, table, when.format(new=new.id))
    decision = await ow.op("replace", slot.id, member.id, slot.version)
    assert decision.code == "ledger_write_lost"

    item = await sent_facts(ow)

    official = next(s["seq"] for s in item["steps"] if s["to_placement"] == "official")
    assert item["stop"] == stop_facts(official if in_step else None, read_in_place=read_in_place)


# Rows of every build


@pytest.mark.parametrize(("detail", "open_write", "unproven"), [
    ("may_land=move:D2", OpenWrite("*", None, None), True),
    ("may_land=*; open=*; waits=2", OpenWrite("*", None, None), True),
    ("may_land=move:D2; open=?move:D2@D1; waits=4", OpenWrite("move", "D2", "D1"), True),
    ("may_land=move:D2; open=move:D2", OpenWrite("move", "D2", None), True),
    ("may_land=move:D2; open=move:D2@D1", OpenWrite("move", "D2", "D1"), False),
    ("may_land=untrash; open=untrash@", OpenWrite("untrash", None, None), False),
    ("every_write_refused; open=none", None, False),
    ("owner retry after: write_refused: refused (may_land=move:D2; open=?move:D2@D1)",
     OpenWrite("move", "D2", "D1"), True),
    ("owner retry after: name_taken: 'a.mkv' (F1) holds the name in D2 (every_write_refused; open=none)", None, False),
], ids=["no open=", "open=*", "open=?", "no @", "proven", "untrash", "refused", "retried", "retried refused"])
def test_a_sent_step_of_any_build(detail, open_write, unproven):
    stop = read_step(StepState.SENT, detail)
    assert (stop.open_write, stop.may_land, stop.holder) == (open_write, True, None)
    assert Writes.read(StepState.SENT, detail).unproven is unproven


@pytest.mark.parametrize(("detail", "subtitle", "holder", "may_land"), [
    ("name_taken: \"It's S01E01.mkv\" (F1) holds the name in D1", False,
     HeldName("It's S01E01.mkv", "F1", "D1"), False),
    ("subtitle_failed: name_taken: 'a (1).ass' (F1) holds the name in D1", True,
     HeldName("a (1).ass", "F1", "D1"), False),
    ("name_taken: read back as 'x(1).mkv' in D1, not 'x.mkv' (every_write_refused; open=none)", False, None, False),
    ("write_refused: refused (may_land=move:D2; open=move:D2; writes_may_land)", False, None, True),
    ("subtitle_failed: write_refused: refused", True, None, False),
], ids=["quote", "subtitle", "no holder", "may land", "subtitle refused"])
def test_a_failed_step_of_any_build(detail, subtitle, holder, may_land):
    stop = read_step(StepState.FAILED, detail)
    assert (stop.subtitle_failed, stop.holder, stop.may_land) == (subtitle, holder, may_land)


@pytest.mark.parametrize(("state", "detail", "code"), [
    (StepState.FAILED, "subtitle_failed: name_taken: 'a.ass' (F1) holds the name in D1", "name_taken"),
    (StepState.FAILED, "subtitle_failed: write_refused: refused", "write_refused"),
    (StepState.FAILED, "file_lost: read trashed (may_land=none)", "file_lost"),
    (StepState.FAILED, None, None),
    (StepState.SENT, "may_land=move:D1; open=move:D1@D0", None),
])
def test_why_a_step_failed(state, detail, code):
    assert read_step(state, detail).code == code


UNCONFIRMED = "step 2: its move:D1 may still land and was not read landed in 4 passes"


@pytest.mark.parametrize(("code", "detail", "stop"), [
    ("write_unconfirmed", f"{UNCONFIRMED}; it reads trashed. Do not move the file yourself",
     OpStop(2, None, Seen.TRASHED, False, None)),
    ("write_unconfirmed", f"{UNCONFIRMED}; it reads not_visible. Do not move the file yourself",
     OpStop(2, None, Seen.NOT_VISIBLE, False, None)),
    ("write_unconfirmed", f"{UNCONFIRMED}; it reads confirmed_gone. Do not move the file yourself",
     OpStop(2, None, Seen.CONFIRMED_GONE, False, None)),
    ("write_unconfirmed", f"{UNCONFIRMED} (it was sent before each write went out once, so more than one may be "
                          "queued); it reads in D1 as 'x.mkv'.",
     OpStop(2, None, None, False, Unprovable.EARLIER_BUILD)),
    ("name_taken", "step 2: \"It's.mkv\" (F1) holds the official name in D1; nothing of the Season folder was moved",
     OpStop(2, "It's.mkv", None, False, None)),
    ("name_taken", "step 1: 'a (1).mkv' (F1), 'b.mkv' (F2) in the Season folder D1 holds the official name",
     OpStop(1, "a (1).mkv", None, False, None)),
    ("ledger_write_lost", "step 3: read back in D8 as 'x.mkv', but the official place of file 3 was not saved",
     OpStop(3, None, None, True, None)),
    ("ledger_write_lost", "step 3: its move:D8 was not noted, so it was not sent",
     OpStop(3, None, None, False, None)),
    ("ledger_write_lost", "op 1 freed 1 of the 2 cloud_file rows it holds", OpStop(None, None, None, False, None)),
    ("moved_elsewhere", "step 3: read back in D8 as 'x.mkv'", OpStop(3, None, None, False, None)),
    (None, None, OpStop(None, None, None, False, None)),
])
def test_an_op_of_any_build(code, detail, stop):
    assert read_op(code, detail) == stop


# What the owner may do with a stopped op

ONLY_RETRY = ["retry"]
BACK = ["retry", "rollback"]
MAY_LAND = "write_refused: refused (may_land=move:D1; open=move:D1; writes_may_land)"

# How the op's last step was left -> (the answers the page offers, the code
# rollback is refused with, the code discard is refused with).
SWAP = {
    "failed": (BACK, None, "cannot_discard"),
    "pending": (BACK, None, "cannot_discard"),
    "placed": (ONLY_RETRY, "already_placed", "cannot_discard"),
    "sent": (ONLY_RETRY, "write_in_flight", "cannot_discard"),
    "may_land": (ONLY_RETRY, "write_in_flight", "cannot_discard"),
    "rolling_back": (ONLY_RETRY, "already_rolling_back", "already_rolling_back"),
}
PLACE = {
    "failed": (["retry", "discard"], "cannot_roll_back", None),
    "pending": (["retry", "discard"], "cannot_roll_back", None),
    "placed": (ONLY_RETRY, "cannot_roll_back", "cannot_discard"),
    "sent": (ONLY_RETRY, "cannot_roll_back", "cannot_discard"),
    "may_land": (ONLY_RETRY, "cannot_roll_back", "cannot_discard"),
    "rolling_back": (ONLY_RETRY, "already_rolling_back", "already_rolling_back"),
}
TRASHING = {
    **{left: (ONLY_RETRY, "cannot_roll_back", "cannot_discard")
       for left in ("failed", "pending", "placed", "sent", "may_land")},
    "rolling_back": (ONLY_RETRY, "already_rolling_back", "already_rolling_back"),
}
PURGE = {
    **{left: (["retry", "discard"], "cannot_roll_back", None)
       for left in ("failed", "pending", "placed", "sent", "may_land")},
    "rolling_back": (ONLY_RETRY, "already_rolling_back", "already_rolling_back"),
}
RELOCATE = {
    **{left: (BACK, None, "cannot_discard") for left in ("failed", "pending", "placed")},
    "sent": (ONLY_RETRY, "write_in_flight", "cannot_discard"),
    "may_land": (ONLY_RETRY, "write_in_flight", "cannot_discard"),
    "rolling_back": (ONLY_RETRY, "already_rolling_back", "already_rolling_back"),
}
ANSWERS = {
    OpKind.PLACE: PLACE,
    OpKind.REPLACE: SWAP,
    OpKind.SWITCH: SWAP,
    OpKind.RESTORE: PLACE,
    OpKind.REJECT: TRASHING,
    OpKind.PURGE: PURGE,
    OpKind.RELOCATE: RELOCATE,
}


def test_every_op_kind_takes_a_stand():
    assert set(ANSWERS) == set(OpKind)


_files = count()


class Stopped:
    """Ops written as the executor leaves them ``needs_owner``."""

    def __init__(self, ow: Owner, slots: list[int], series_id: int):
        self.ow, self.slots, self.series_id = ow, slots, series_id

    def steps(self, kind: OpKind) -> list[tuple]:
        """``(file, kind, action, to, slot)``; the last step is the one the
        op stopped in."""
        one = self.slots[0]
        if kind in (OpKind.REJECT, OpKind.PURGE):
            return [("new", FileKind.VIDEO, StepAction.TRASH, Placement.TRASH, None)]
        if kind is OpKind.RESTORE:
            return [("old", FileKind.VIDEO, StepAction.UNTRASH, Placement.OFFICIAL, one)]
        first = {OpKind.PLACE: ("new", Placement.PREPARED), OpKind.RELOCATE: ("old", Placement.PREPARED)}.get(
            kind, ("old", Placement.RECOVERY))
        last = "old" if kind is OpKind.RELOCATE else "new"
        return [(first[0], FileKind.VIDEO, StepAction.MOVE, first[1], None),
                (last, FileKind.VIDEO, StepAction.MOVE, Placement.OFFICIAL, one)]

    def relocation(self) -> str:
        src = Place("Show", 1, None, 0, "Bangumi-dev/Show", SEASON, "S1")
        dst = Place("Show", 2, None, 0, "Bangumi-dev/Show", f"{SEASON}2", "S2")
        return Relocation(self.series_id, 1, src, dst, (), False).text()

    async def op(self, kind: OpKind, steps: list[tuple], left: str, relocation: Optional[str] = None) -> int:
        session = self.ow.session
        with checked_entry("an op as the executor left it"):
            async with serialized(session):
                op = LedgerOp(account_key=self.ow.drive.account_key, kind=kind, trigger=OpTrigger.OWNER,
                              state=OpState.PLANNED, relocation=relocation)
                session.add(op)
                await session.flush()
                files: dict[str, CloudFile] = {}
                for name, file_kind, *_ in steps:
                    if name not in files:
                        files[name] = CloudFile(account_key=self.ow.drive.account_key, file_id=f"T{next(_files)}",
                                                origin=CloudOrigin.LEGACY_KNOWN, kind=file_kind,
                                                placement=Placement.INBOX)
                        session.add(files[name])
                await session.flush()
                rows = []
                for seq, (name, _, action, to, slot) in enumerate(steps, start=1):
                    state, detail = StepState.VERIFIED, None
                    if seq == len(steps):
                        state = {"pending": StepState.PENDING, "placed": StepState.VERIFIED,
                                 "sent": StepState.SENT}.get(left, StepState.FAILED)
                        detail = MAY_LAND if left == "may_land" else None
                    rows.append(LedgerStep(op_id=op.id, seq=seq, file_ref=files[name].id, action=action,
                                           to_placement=to, target_slot_id=slot, state=state, detail=detail))
                    session.add(rows[-1])
                await session.flush()
                if left == "rolling_back":
                    session.add(LedgerStep(op_id=op.id, seq=len(steps) + 1, file_ref=rows[0].file_ref,
                                           action=rows[0].action, to_placement=Placement.INBOX,
                                           compensates=rows[0].id))
                for state in (OpState.RUNNING, OpState.NEEDS_OWNER):
                    op.state = state
                    await session.flush()
                await session.commit()
                return op.id

    async def check(self, kind: OpKind, steps: list[tuple], left: str, expected: tuple,
                    relocation: Optional[str] = None) -> None:
        """The page offers what ``expected`` says, and the executor takes
        exactly that."""
        offered, rollback, discard = expected
        for verb, refusal in (("retry", None), ("rollback", rollback), ("discard", discard)):
            op_id = await self.op(kind, steps, left, relocation)
            listed = {o["op_id"]: o for o in (await attention(self.ow.session))["ops"]}
            await self.ow.session.commit()
            assert listed[op_id]["actions"] == offered
            method, how = ("retry", {}) if verb == "retry" else ("rollback", {"discard": verb == "discard"})
            if verb == "discard" and kind is OpKind.PURGE:
                method, how = "give_up", {}
            try:
                await self.ow.run(self.ow.executor, method, op_id, **how)
                refused = None
            except OwnerRefused as error:
                refused = error.code
            assert refused == refusal, (verb, kind, left)
            assert (verb in offered) is (refused is None), (verb, kind, left)


@pytest.fixture
async def stopped(ow, monkeypatch):
    series = Series(canonical_title="Show", normalized_title="show", season=1, root_path="Bangumi-dev/Show")
    ow.session.add(series)
    await ow.session.flush()
    slots = [EpisodeSlot(series_id=series.id, season=1, episode_key=key, official_name=f"Show S01{key}")
             for key in ("E01", "E02")]
    ow.session.add_all(slots)
    await ow.session.commit()

    async def accepted_only(_op_id):
        return OpState.RUNNING

    monkeypatch.setattr(ow.executor, "run", accepted_only)
    return Stopped(ow, [s.id for s in slots], series.id)


@pytest.mark.parametrize("kind", list(OpKind))
async def test_the_page_offers_what_the_executor_accepts(stopped, kind):
    relocation = stopped.relocation() if kind is OpKind.RELOCATE else None
    for left, expected in ANSWERS[kind].items():
        await stopped.check(kind, stopped.steps(kind), left, expected, relocation)


async def test_a_swap_that_never_moved_the_official_video_cannot_go_back(stopped):
    into_season = stopped.steps(OpKind.REPLACE)[1:]
    await stopped.check(OpKind.REPLACE, into_season, "failed", (ONLY_RETRY, "cannot_roll_back", "cannot_discard"))


@pytest.mark.parametrize("shape", ["subtitles only", "two episodes"])
async def test_only_a_place_of_one_episode_video_is_discarded(stopped, shape):
    one, two = stopped.slots
    move = (StepAction.MOVE, Placement.OFFICIAL)
    steps = {
        "subtitles only": [("sub", FileKind.SUBTITLE, *move, one)],
        "two episodes": [("first", FileKind.VIDEO, *move, one), ("second", FileKind.VIDEO, *move, two)],
    }[shape]
    await stopped.check(OpKind.PLACE, steps, "failed", (ONLY_RETRY, "cannot_roll_back", "cannot_discard"))


@pytest.mark.parametrize("left", ["failed", "sent"])
async def test_a_relocate_with_no_readable_record_cannot_go_back(stopped, left):
    steps = stopped.steps(OpKind.RELOCATE)
    await stopped.check(OpKind.RELOCATE, steps, left, (ONLY_RETRY, "cannot_roll_back", "cannot_discard"), "{}")
