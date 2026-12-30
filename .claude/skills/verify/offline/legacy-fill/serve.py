"""An offline AutoBangumi for the owner's legacy-fill: the real FastAPI app,
routes, login, middleware, Alembic and SQLite, on FakeDrive. Both downloader
entry points are faked: the ledger's drive (``ledger._drive``) and the
general ``create_downloader`` that the cards' ``cloud_status`` scan calls; the
real PikPak downloader and session constructors raise. Run it only inside
the network sandbox (``features/legacy-fill.md``), from a fresh empty
working directory, with ``PYTHONPATH=<checkout>/backend/src``.

    serve.py PORT [--ui DIST] [--qb] [--item25] [--item27] [--unmatched] [--item31] [--card-status] [--relocate]
             [--removals]
             [--packs incomplete|complete|gap|two|lost|lost-two|lost-incomplete|held]

``--ui`` serves a built WebUI (``webui/dist``); ``--qb`` sets the downloader
to qBittorrent, where the ledger is off. ``--item25`` adds E12 (another old
episode whose video is gone, for Needs you) and two swaps from before the
ledger on E06: ``#1`` failed ``name_taken`` and superseded by ``#2`` (done),
and ``#3`` failed holding a retired file in the trash. Prints ``fixture
ready``.

``--item27`` adds prod's Item 27 states: E13–E15 each a download whose
official name a file the ledger does not know holds, so the tidy's PLACE
stopped ``name_taken`` (prod ops 24–31); E16 played a ledger video whose
torrent was then deleted while another group's release waited, the old file
no longer in PikPak (prod slot 923); E17 and E18 an old version with no file,
looked at, with one release waiting (Fill all); E19 the same orphan as E16
whose waiting download brings a TV and an uncensored cut (Place this on the
TV cut must place the TV cut).

``--unmatched`` adds two single-file downloads PikPak saved under their
info-hash with no extension, each stuck ``unmatched_files`` as prod left
attempts 1014 and 1015 before the hash-named root was paired: E20 (an
``.mp4`` of the manifest's size, due for its next check, which the next
ledger pass completes and places) and E21 (one byte short, a long name, its
checks stopped: it stays for the owner).

``--item31`` adds prod series 105 (转生就是剑 第二季, bangumi 111) as an
earlier build left it: one card with ten downloads, E22 placed; E23–E31
each held under its official name by a file the ledger did not know, each
PLACE stopped ``name_taken`` and discarded by the owner with a build that
never took the kept file (prod ops 36–44). Every E23–E31 slot has no active
member, so the card reads 1/10. ``/__verify/recover/0`` runs one ledger
pass, which takes the kept files; ``/__verify/kept-trash/<n>`` and
``kept-gone/<n>`` trash or delete one kept file first.

``--card-status`` seeds only one card of three placed episodes (E01–E03,
3/3) and starts the scheduler with the app's own schedules
(``program._add_all_schedules``; every job but ``cloud_status`` idles), so
the cards' scan warms up at once. The general downloader answers the scan
from ``/__verify/cloud/...``: ``state/<n>/<state>`` (E<n>'s last finished
task), ``answer``, ``hang`` (the scan waits until ``release``), ``fail`` (it
raises), and ``scan`` (wakes ``cloud_status`` and waits for that run).
``/__verify/cloud/finish/<n>`` finishes the live download of E<n> in the
drive; ``/__verify/recover/0`` then completes it.

``--relocate`` seeds only one card of four placed episodes (E01–E04 in
``Show/Season 1``) for a card edit that moves them (a RELOCATE op, Wave 2).
A ``PATCH`` of its season answers 202 and opens the op; no scheduler runs,
so each ``/__verify/recover/0`` is one ledger pass that moves it on.
``/__verify/occupy-to/<n>`` first puts a file the ledger does not know
under ``Show S02E<n>.mkv`` in ``Show/Season 2``, so the move of E<n> stops
``name_taken`` and the op waits under Needs you.

``--removals`` seeds only one card with a feed of its own (E03 and E04
placed, a 2160p of E03 waiting in the inbox), and a download with no file
list whose card was deleted with its files: it ended, the owner had moved its
E06 out and put a file of the same size in, so nothing proves which files are
its own and it waits under Needs you. ``/__verify/refuse-trash/0`` makes
PikPak refuse the next file it is asked to trash.

``--packs`` seeds only one show of twelve episodes playing since before the
ledger (AVC 8-bit) and a collection (HEVC 10-bit) of the whole season:
``incomplete`` PikPak handed over one hash-named file the size of E07 (the
real case); ``complete`` all twelve wait; ``gap`` as ``complete`` without old
E03 and E08, which the tidy fills; ``two`` two incomplete packs; ``lost`` as
``complete`` with old E02's video gone from the Season folder (the tidy's look
says ``no_file``); ``lost-two`` two such packs; ``lost-incomplete`` as
``incomplete`` with it gone and nobody having looked; ``held`` the same with
old E07's video gone, so the one file that arrived may be the only one of its
episode. A re-download's wake sends through this drive;
``/__verify/pack-finish/<partial|full>`` ends the first pack's live task,
``/__verify/refuse-send/0`` makes PikPak refuse the next send and
``/__verify/recover/0`` runs one ledger pass.

``/__verify/lose-record/<n>`` makes SQLite drop, with no error, every write
that records E<n>'s new official video (prod op 116), until
``/__verify/keep-records/0``. In the same way ``lose-shelf`` drops the record
of its old video's place on the shelf, ``lose-end`` only the end of the op
(the official file's claim), and ``lose-back`` the old video's record back in
the Season folder, once the new video vanished and the op rolled back.
``lose-rename`` and ``lose-move`` drop the sent mark of a file on its way
through ``prepared/`` (its rename, or its last move) in the step that takes
the old video to the shelf or one of a rollback: the write is not sent."""

import argparse
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import uvicorn
from fastapi import HTTPException
from sqlalchemy import delete, select, text, update

parser = argparse.ArgumentParser()
parser.add_argument("port", type=int)
parser.add_argument("--ui")
parser.add_argument("--qb", action="store_true")
parser.add_argument("--item25", action="store_true")
parser.add_argument("--item27", action="store_true")
parser.add_argument("--unmatched", action="store_true")
parser.add_argument("--item31", action="store_true")
parser.add_argument("--card-status", action="store_true")
parser.add_argument("--relocate", action="store_true")
parser.add_argument("--removals", action="store_true")
parser.add_argument("--packs", choices=("incomplete", "complete", "gap", "two", "lost", "lost-two",
                                        "lost-incomplete", "held"))
args = parser.parse_args()
assert not any(Path.cwd().iterdir()) or (Path.cwd() / "config").is_dir(), "start in a fresh directory"

from module.conf import settings  # noqa: E402
from module.services import downloader  # noqa: E402
from module.services.downloader import factory  # noqa: E402
from module.services.downloader.pikpak import adapter  # noqa: E402
from module.services.downloader.pikpak import session as pikpak_session  # noqa: E402
from tests.fake_drive import FakeDrive  # noqa: E402
from tests.inbox_helpers import INBOX, LIBRARY  # noqa: E402
from tests.ledger_ops_helpers import MKV  # noqa: E402
from tests.legacy_binding_helpers import Librarian  # noqa: E402
from tests.pack_helpers import Packs  # noqa: E402
from tests.tidy_helpers import SEASON  # noqa: E402

SRT = "application/x-subrip"
drive = FakeDrive()
factory_events: list[dict] = []
tripwires: list[str] = []
episodes: dict[int, dict] = {}
settings.downloader.type = "qbittorrent" if args.qb else "pikpak"
settings.downloader.path = LIBRARY
settings.downloader.inbox_path = INBOX
settings.downloader.host_ = "127.0.0.1:1"
settings.downloader.username_ = ""
settings.downloader.password_ = ""


cloud: dict = {"states": {}, "mode": "answer", "release": None, "scans": 0}


class FakeDownloader:
    async def get_hash_status_map(self, torrents):
        factory_events.append({"event": "get_hash_status_map", "count": len(torrents)})
        if cloud["mode"] == "fail":
            raise RuntimeError("PikPak unreachable (fixture)")
        if cloud["mode"] == "hang":
            cloud["release"] = asyncio.Event()
            await cloud["release"].wait()
        return dict(cloud["states"])

    async def torrents_info(self, tracked, status_filter=None):
        """The Torrents list of a card: each tracked task in its cloud state."""
        factory_events.append({"event": "torrents_info", "count": len(tracked)})
        states = cloud["states"]
        return [SimpleNamespace(key=t.key, hash=t.hash, state=states[t.key],
                                progress=1.0 if states[t.key] == "completed" else 0)
                for t in tracked if t.key in states]

    def __getattr__(self, name):
        raise AssertionError(f"unexpected use of the general downloader: {name}")


def make_general(_settings):
    factory_events.append({"event": "create_downloader"})
    return FakeDownloader()


def refuse_real(*_args, **_kwargs):
    tripwires.append("a real downloader or PikPak session was constructed")
    raise AssertionError(tripwires[-1])


original = factory.create_downloader
factory.create_downloader = downloader.create_downloader = make_general
adapter.PikPakDownloader.__init__ = refuse_real
pikpak_session.PikPakSession.__init__ = refuse_real

from main import app  # noqa: E402
from module.concurrency.mutation import checked_entry, serialized  # noqa: E402
from module.api import static  # noqa: E402
from module.api.v1 import ledger, program  # noqa: E402
from module.database.engine import AsyncSessionLocal  # noqa: E402
from module.database.migrate import run_migrations  # noqa: E402
from module.domain.models.bangumi import Bangumi  # noqa: E402
from module.domain.models.episode_version import (  # noqa: E402
    EpisodeSlot,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from module.domain.models.ledger import (  # noqa: E402
    CloudFile,
    DownloadAttempt,
    LedgerOp,
    LedgerStep,
    LegacyBindCandidate,
)
from module.domain.models.rss import RSSItem  # noqa: E402
from module.domain.models.torrent import Torrent  # noqa: E402
from module.repositories.ledger import LedgerRepository  # noqa: E402
from module.repositories.user import UserRepository  # noqa: E402
from module.scheduler.engine import AsyncScheduler  # noqa: E402
from module.scheduler.jobs import cloud_status as cloud_status_jobs  # noqa: E402
from module.scheduler.jobs import rss_refresh  # noqa: E402
from module.security.password import hash_password  # noqa: E402
from module.services import (  # noqa: E402
    bangumi_rules,
    card_status,
    download_removal,
    torrent_status,
)
from module.services.inbox import InboxService  # noqa: E402
from module.services.ledger_runtime import ledger_tick  # noqa: E402
from module.services.name_holder import NameHolders, Outcome  # noqa: E402
from module.services.shown import shown_now  # noqa: E402

for loaded in tuple(sys.modules.values()):
    if loaded is not None and getattr(loaded, "__name__", "").startswith("module."):
        if vars(loaded).get("create_downloader") is original:
            loaded.create_downloader = make_general
assert torrent_status.create_downloader is make_general
assert cloud_status_jobs.create_downloader is make_general
ledger._drive = lambda: drive
bangumi_rules._ledger_drive = lambda: drive
download_removal.ledger_drive = lambda _config: drive

BOUND = 6
OLD_SUBTITLE = 3


@asynccontextmanager
async def fixture_lifespan(_app):
    await run_migrations()
    async with AsyncSessionLocal() as session:
        await UserRepository(session).create({"username": "admin", "password": hash_password("adminadmin")})
        await session.commit()
        lib = Librarian(session, drive=drive)
        alone = args.card_status or args.relocate or args.packs or args.removals
        for number in () if alone else range(1, 13 if args.item25 else 12):
            old = await lib.old_episode(number=number)
            if number != BOUND:
                drive.vanish(old.file_id)
            files = {f"[A] Show - {number:02d} [{label}].mkv": (size, MKV)
                     for label, size in (("TV", 900), ("Uncensored", 1000))}
            files.update({f"[A] Show - {number:02d} [{label}].eng.srt": (size, SRT)
                          for label, size in (("TV", 31), ("Uncensored", 42))})
            old_subtitle = None
            if number == OLD_SUBTITLE:
                old_subtitle = drive.put_file(lib.folder(SEASON), f"Show S01E{number:02d}.eng.srt", size=12,
                                              mime_type=SRT)
            _, attempt = await lib.single(f"[A] Show - {number:02d}", files=files, salt=f"cuts{number}")
            tidied = await lib.tidy_attempt(attempt)
            assert tidied.waiting_slots == [old.slot_id]
            episodes[number] = {"slot": old.slot_id, "old_member": old.member_id, "old_file": old.file_id,
                                "old_subtitle": old_subtitle}
        app.state.season_id = lib.folder(SEASON)
        app.state.other_id = lib.make(f"{LIBRARY}/Show/Season 2")
        if args.item25:
            await old_swaps(session, lib)
        if args.item27:
            await item27(session, lib)
        if args.unmatched:
            await unmatched(session, lib)
        if args.item31:
            await item31(session, lib)
        if args.card_status:
            await card(session, lib)
        if args.relocate:
            await relocate(session, lib)
        if args.packs:
            await packs_show(session, args.packs)
        if args.removals:
            await removals(session, lib)
    drive.calls.clear()
    drive.write_calls.clear()
    scheduler = AsyncScheduler()
    if args.card_status:
        await scheduler.start()
        program.set_scheduler(scheduler)
        await program._add_all_schedules()
    print("fixture ready", flush=True)
    yield
    if args.card_status:
        await scheduler.stop()
    assert not tripwires, tripwires


async def old_swaps(session, lib):
    """Item 25: prod's swap #1 failed name_taken and #4 then finished the
    same switch; here #1 and #2 on E06. #3 failed after it trashed a video."""
    slot = await session.get(EpisodeSlot, episodes[BOUND]["slot"])
    waiting = (await session.scalars(select(SlotMember).where(SlotMember.slot_id == slot.id,
                                                               SlotMember.id != slot.active_member_id))).all()
    retired = drive.put_file(lib.folder(SEASON), "Show S01E06 [old v1].mkv", size=650, mime_type=MKV)
    drive.nodes[retired].trashed = True
    target = waiting[0].id
    session.add_all([
        VersionSwap(slot_id=slot.id, from_member_id=slot.active_member_id, to_member_id=target,
                    trigger=SwapTrigger.CONFLICT_RESOLVE, step=SwapStep.FAILED, error_code="name_taken",
                    retired_file_id="F-superseded", retired_action="trash"),
        VersionSwap(slot_id=slot.id, from_member_id=slot.active_member_id, to_member_id=target,
                    trigger=SwapTrigger.CONFLICT_RESOLVE, step=SwapStep.DONE),
    ])
    await session.flush()
    session.add(VersionSwap(slot_id=slot.id, from_member_id=slot.active_member_id, to_member_id=waiting[-1].id,
                            trigger=SwapTrigger.AUTO_UPGRADE, step=SwapStep.FAILED, error_code="name_taken",
                            retired_file_id=retired, retired_action="trash"))
    await session.commit()
    episodes[BOUND]["retired"] = retired


async def item27(session, lib):
    """Item 27: E13–E15 stopped ``name_taken``, E16 the orphan of prod slot
    923, E17 and E18 fillable with one release each."""
    season = lib.make(SEASON)
    for number in (13, 14, 15):
        theirs = drive.put_file(season, f"Show S01E{number}.mkv", size=321, mime_type=MKV)
        _, attempt = await lib.single(f"[A] Show - {number} [1080p].mkv", salt=f"taken{number}")
        await lib.tidy_attempt(attempt)
        episodes[number] = {"slot": (await lib.slot(f"E{number}")).id, "theirs": theirs, "attempt": attempt}
    first, attempt = await lib.placed("[A] Show - 16 [1080p].mkv", salt="orphan16")
    (played,) = await lib.ledger(attempt)
    _, later = await lib.single("[B] Show - 16 [1080p].mkv", group="B", salt="orphan16b")
    await lib.tidy_attempt(later)
    async with serialized(session):
        await session.execute(delete(Torrent).where(Torrent.id == first.id))
        await session.commit()
    drive.vanish(played.file_id)
    episodes[16] = {"slot": (await lib.slot("E16")).id, "attempt": later}
    for number in (17, 18):
        old = await lib.old_episode(number=number)
        drive.vanish(old.file_id)
        _, attempt = await lib.single(f"[A] Show - {number} [1080p].mkv", salt=f"fill{number}")
        await lib.tidy_attempt(attempt)
        await lib.audit(old.slot_id)
        episodes[number] = {"slot": old.slot_id, "old_member": old.member_id}
    first, attempt = await lib.placed("[A] Show - 19 [1080p].mkv", salt="orphan19")
    (played,) = await lib.ledger(attempt)
    cuts = {f"[B] Show - 19 [{label}].mkv": (size, MKV) for label, size in (("TV", 900), ("Uncensored", 1000))}
    _, later = await lib.single("[B] Show - 19", files=cuts, group="B", salt="orphan19b")
    await lib.tidy_attempt(later)
    async with serialized(session):
        await session.execute(delete(Torrent).where(Torrent.id == first.id))
        await session.commit()
    drive.vanish(played.file_id)
    cut_ids = {"TV" if "[TV]" in f.source_rel_path else "Uncensored": f.file_id for f in await lib.ledger(later)}
    episodes[19] = {"slot": (await lib.slot("E19")).id, "attempt": later, "cuts": cut_ids}


async def unmatched(session, lib):
    """Prod's attempts 1014 and 1015 before the fix: inventorying,
    ``unmatched_files``, the hash-named root foreign, checked 160 times."""
    cases = (
        (20, "[Sub] Show - 20 [1080p][CHT].mp4", 139425227, 139425227, "video/mp4", False),
        (21, "[Lilith-Raws] Show With A Very Long Title That Wraps On A Phone - 21 [Baha][WEB-DL][1080p]"
             "[AVC AAC][CHT][MKV].mkv", 618329368, 618329367, "video/x-matroska", True),
    )
    for number, name, size, saved, mime, stopped in cases:
        torrent = await lib.torrent(name, length=size, salt=f"hash{number}")
        attempt = await lib.attempt(await lib.call("submit", torrent.id))
        lib.drive.finish_task(attempt.pikpak_task_id, {torrent.hash: (saved, mime)})
        note = {"since": "2026-12-07T08:00:00+00:00", "tries": 160, "foreign": [torrent.hash],
                "foreign_sizes": {torrent.hash: saved}}
        if stopped:
            note["message"] = ("unmatched_files: the same for 1:00:00 after the task completed; no automatic check "
                               "until the owner checks again")
        async with serialized(session):
            await session.execute(update(DownloadAttempt).where(DownloadAttempt.id == attempt.id).values(
                state="inventorying", problem="unmatched_files", problem_detail=json.dumps(note),
                next_check_at=None if stopped else datetime(2026, 12, 9, 0, 0)))
            await session.commit()
        episodes[number] = {"attempt": attempt.id, "hash": torrent.hash, "root": attempt.root_file_id}


KEPT = range(23, 32)


async def item31(session, lib):
    """Prod series 105 before Item 31: E22 placed, E23–E31 discarded on a
    taken name and their kept files unknown to the ledger."""
    season = lib.make(SEASON)
    first, attempt = await lib.placed("[R] Show - 22 [1080p].mkv", salt="series105")
    episodes[22] = {"slot": (await lib.slot("E22")).id, "bangumi": first.bangumi_id, "attempt": attempt}
    for number in KEPT:
        theirs = drive.put_file(season, f"Show S01E{number}.mkv", size=400 + number, mime_type=MKV)
        _, attempt = await lib.later(first, f"[R] Show - {number} [1080p].mkv")
        await lib.tidy_attempt(attempt)
        episodes[number] = {"slot": (await lib.slot(f"E{number}")).id, "theirs": theirs, "attempt": attempt}
    stopped = [o.id for o in await lib.ops() if o.state == "needs_owner" and o.error_code == "name_taken"]
    assert len(stopped) == len(KEPT), stopped
    adopt = NameHolders.adopt

    async def before_item31(self, slot_id):
        return Outcome.NONE

    NameHolders.adopt = before_item31
    try:
        for op_id in stopped:
            decision = await lib.op("discard", op_id)
            assert decision.result.value == "done", decision
    finally:
        NameHolders.adopt = adopt
    for number in KEPT:
        assert (await lib.slot(f"E{number}")).active_member_id is None


async def card(session, lib):
    """One card of three placed episodes; every PikPak task completed. A
    re-download's wake sends through this drive and its torrent files."""
    first, attempt = await lib.placed("[C] Show - 01 [1080p].mkv", salt="card")
    rows = [(first, attempt)]
    for number in (2, 3):
        torrent, later = await lib.later(first, f"[C] Show - {number:02d} [1080p].mkv")
        await lib.tidy_attempt(later)
        rows.append((torrent, later))
    for number, (torrent, attempt) in enumerate(rows, start=1):
        task = (await lib.attempt(attempt)).pikpak_task_id
        episodes[number] = {"torrent": torrent.id, "hash": torrent.hash, "bangumi": first.bangumi_id,
                            "name": torrent.name, "attempt": attempt, "task": task}
        cloud["states"][task] = "completed"
    send_through(lib)

    async def idle():
        pass

    real_job = program.cloud_status_job

    async def counted():
        try:
            await real_job()
        finally:
            cloud["scans"] += 1

    program.rename_job = program.rss_refresh_job = program.enrichment_retry_job = idle
    program.cloud_status_job = counted


def send_through(lib):
    """A re-download's wake sends through this drive and these torrent files."""
    def inbox_for(session, config):
        return InboxService(session, drive, library_path=config.downloader.path,
                            inbox=config.downloader.inbox_path, fetcher=lib.fetch)

    rss_refresh.inbox_service = inbox_for


# Design case 1070: the collection's sizes and, for the old episodes, what played.
PACK_SIZES = (111126127, 139411523, 123530701, 135755190, 123636538, 124303440, 178104299, 130817897, 114213389,
              133253489, 124683280, 174480647)
OLD_SIZES = (124176000, 153166000, 136135000, 148228000, 136473000, 137659000, 194931000, 144201000, 126500000,
             139429000, 134533000, 168740000)
seeded_packs: list[dict] = []


async def packs_show(session, mode):
    lib = Packs(session, drive=drive)
    send_through(lib)
    gone = 7 if mode == "held" else 2 if mode.startswith("lost") else None
    for number in range(1, 13):
        if mode == "gap" and number in (3, 8):
            continue
        old = await lib.old_episode(number, size=OLD_SIZES[number - 1])
        row = await lib.torrent_row(old.torrent.id)
        row.name = f"[A] Show - {number:02d} [1080P AVC 8bit][CHT&JPN].mp4"
        row.downloaded, row.renamed_at = True, datetime(2026, 12, 20)
        await session.commit()
        episodes[number] = {"slot": old.slot_id, "old_member": old.member_id, "old_file": old.file_id}
        if number == gone:
            drive.vanish(old.file_id)
    app.state.season_id = lib.folder(SEASON)
    for group in ("P", "Q") if mode in ("two", "lost-two") else ("P",):
        name = f"[{group}] Show [01-12][WebRip][1080P][HEVC-10bit][AAC][CHT&JPN]"
        files = {f"[{group}] Show - {n:02d} [WebRip 1080P HEVC-10bit AAC][CHT&JPN].mp4": PACK_SIZES[n - 1]
                 for n in range(1, 13)}
        torrent = await lib.torrent(name, files, group=group)
        if mode in ("incomplete", "two", "lost-incomplete", "held"):
            await lib.partial(torrent, {torrent.hash: (PACK_SIZES[6], MKV)})
        else:
            attempt = await lib.complete(torrent, {path: (size, MKV) for path, size in files.items()}, root_name=name)
            await lib.sent(torrent.id)
            await lib.tidy_attempt(attempt)
        seeded_packs.append({"torrent": torrent.id, "hash": torrent.hash, "name": name, "files": files})


async def relocate(session, lib):
    """One card of four placed episodes in ``Show/Season 1``."""
    first, attempt = await lib.placed("[C] Show - 01 [1080p].mkv", salt="relocate")
    episodes[1] = {"torrent": first.id, "bangumi": first.bangumi_id, "attempt": attempt}
    for number in (2, 3, 4):
        torrent, later = await lib.later(first, f"[C] Show - {number:02d} [1080p].mkv")
        await lib.tidy_attempt(later)
        episodes[number] = {"torrent": torrent.id, "bangumi": first.bangumi_id, "attempt": later}


async def removals(session, lib):
    """A card to unsubscribe with its files, and a removed download whose
    files nothing proves its own."""
    first, _ = await lib.placed("[A] Show - 03 [1080p].mkv", salt="removal")
    for name, size in (("[A] Show - 04 [1080p].mkv", 710), ("[A] Show - 03 [2160p].mkv", 720)):
        _, attempt = await lib.later(first, name, size=size)
        await lib.tidy_attempt(attempt)
    feed = RSSItem(url="https://feed.invalid/rss?show", name="Show feed")
    session.add(feed)
    await session.flush()
    await session.execute(update(Bangumi).where(Bangumi.id == first.bangumi_id).values(rss_id=feed.id))
    await session.commit()

    lib.fail_fetch = True
    torrent = await lib.torrent("[P] Show [05-06]", {"a/[P] Show - 05.mkv": 700, "a/[P] Show - 06.mkv": 701}, group="P")
    attempt = await lib.attempt(await lib.call("submit", torrent.id))
    root = drive.finish_task(attempt.pikpak_task_id, {"[P] Show - 05.mkv": (700, MKV), "[P] Show - 06.mkv": (701, MKV)},
                             root_name="[P] Show [05-06]")
    own = {drive.nodes[file_id].name: file_id for file_id in drive.nodes if drive.nodes[file_id].parent_id == root}
    drive.nodes[own["[P] Show - 06.mkv"]].parent_id = lib.make("Personal")
    mine = drive.put_file(root, "home video.mkv", size=701, mime_type=MKV)
    shown = await shown_now(session, cards=[torrent.bangumi_id])
    await session.commit()
    with checked_entry("serve: delete a card"):
        assert (await bangumi_rules.delete_rule(session, torrent.bangumi_id, True, shown)).status
    for _ in range(4):
        await lib.call("run_once")
        lib.clock.tick(minutes=16)
    lib.fail_fetch = False
    episodes[5] = {"attempt": attempt.id, "own": own["[P] Show - 05.mkv"], "mine": mine}


app.router.lifespan_context = fixture_lifespan


LOST_WRITES = {
    "lose-record": "NEW.placement = 'official' AND OLD.placement = 'prepared'",
    "lose-shelf": "NEW.placement = 'shelf' AND OLD.placement = 'recovery'",
    "lose-end": "NEW.op_id IS NULL AND OLD.op_id IS NOT NULL AND OLD.placement = 'official'",
    "lose-back": "NEW.placement = 'official' AND OLD.placement = 'recovery'",
}
LOST_MARKS = {"lose-rename": "rename", "lose-move": "move"}


@app.get("/__verify/state")
async def state():
    async with AsyncSessionLocal() as session:
        ops = (await session.scalars(select(LedgerOp).order_by(LedgerOp.id))).all()
        steps = (await session.scalars(select(LedgerStep).order_by(LedgerStep.id))).all()
        audits = (await session.scalars(select(LegacyBindCandidate))).all()
        members = (await session.scalars(select(SlotMember))).all()
        files = (await session.scalars(select(CloudFile.file_id))).all()
        torrents = (await session.scalars(select(Torrent).order_by(Torrent.id))).all()
        return {
            "torrents": [[t.id, t.rename_status, t.renamed_file_count] for t in torrents],
            "episodes": episodes, "season": app.state.season_id, "other_season": app.state.other_id,
            "paths": {key: drive.path_of(key) for key, node in drive.nodes.items() if not node.gone},
            "writes": drive.write_calls, "calls": drive.calls, "overlaps": drive.overlapping_writes,
            "factory": factory_events, "tripwires": tripwires, "ledger_files": files,
            "ops": [{"id": o.id, "kind": o.kind, "trigger": o.trigger, "state": o.state, "code": o.error_code,
                     "prepared": o.prepared_folder_id,
                     "scope": json.loads(o.season_scope) if o.season_scope else None,
                     "slot": next((s.target_slot_id for s in steps if s.op_id == o.id and s.target_slot_id), None)}
                    for o in ops],
            "steps": [[s.op_id, s.file_ref, s.state] for s in steps],
            "audits": {a.slot_member_id: json.loads(a.evidence_note) for a in audits},
            "members": [[m.id, m.slot_id, m.file_ref, m.disposition] for m in members],
        }


def _cloud_now() -> dict:
    snapshot = card_status.CLOUD_STATUS.snapshot
    return {"mode": cloud["mode"], "scans": cloud["scans"], "states": cloud["states"],
            "published": {h: seen.state for h, seen in snapshot.items()},
            "seen_at": {h: seen.started_at.isoformat() for h, seen in snapshot.items()},
            "last_error": card_status.CLOUD_STATUS.last_error}


@app.get("/__verify/cloud")
async def cloud_state():
    return _cloud_now()


@app.post("/__verify/cloud/state/{number}/{state}")
async def cloud_set(number: int, state: str):
    cloud["states"][episodes[number]["task"]] = state
    return _cloud_now()


@app.post("/__verify/cloud/finish/{number}")
async def cloud_finish(number: int):
    """PikPak finishes E<n>'s live download (a re-download's new task)."""
    async with AsyncSessionLocal() as session:
        attempt = await LedgerRepository(session).live_attempt(episodes[number]["torrent"])
        if attempt is None or attempt.pikpak_task_id is None:
            raise HTTPException(409, "no live download with a task")
        drive.finish_task(attempt.pikpak_task_id, {episodes[number]["name"]: (710, MKV)})
        episodes[number]["task"] = attempt.pikpak_task_id
        cloud["states"][attempt.pikpak_task_id] = "completed"
        return {"attempt": attempt.id}


@app.post("/__verify/cloud/{action}")
async def cloud_control(action: str):
    if action in ("answer", "hang", "fail"):
        cloud["mode"] = action
    elif action == "release":
        cloud["mode"] = "answer"
        if cloud["release"] is not None:
            cloud["release"].set()
    elif action == "scan":
        before = cloud["scans"]
        program.get_scheduler().wake("cloud_status")
        if cloud["mode"] == "hang":
            await asyncio.sleep(0.3)
        else:
            async with asyncio.timeout(10):
                while cloud["scans"] == before:
                    await asyncio.sleep(0.02)
    else:
        raise HTTPException(404)
    return _cloud_now()


@app.post("/__verify/pack-finish/{kind}")
async def pack_finish(kind: str):
    """PikPak ends the first pack's live download, with every file or with one."""
    pack = seeded_packs[0]
    async with AsyncSessionLocal() as session:
        attempt = await LedgerRepository(session).live_attempt(pack["torrent"])
        if attempt is None or attempt.pikpak_task_id is None:
            raise HTTPException(409, "no live download with a task")
    if kind == "full":
        drive.finish_task(attempt.pikpak_task_id, {p: (s, MKV) for p, s in pack["files"].items()},
                          root_name=pack["name"])
    else:
        drive.finish_task(attempt.pikpak_task_id, {pack["hash"]: (PACK_SIZES[6], MKV)})
    return {"attempt": attempt.id}


@app.post("/__verify/{action}/{number}")
async def control(action: str, number: int):
    """The owner's hand in PikPak and the drive's answers; the sandbox keeps
    this fixture route on 127.0.0.1."""
    season = app.state.season_id
    if action == "clear":
        drive.calls.clear()
        drive.write_calls.clear()
    elif action == "occupy":
        return {"id": drive.put_file(season, f"Show S01E{number:02d}.mp4", size=321, mime_type="video/mp4")}
    elif action == "occupy-to":
        return {"id": drive.put_file(app.state.other_id, f"Show S02E{number:02d}.mkv", size=321, mime_type=MKV)}
    elif action == "subtitle":
        return {"id": drive.put_file(season, f"Show S01E{number:02d}.eng.srt", size=12, mime_type=SRT)}
    elif action == "unreadable":
        drive.break_listing(season)
    elif action == "readable":
        drive.mend_listing(season)
    elif action == "swap-seasons":
        here, there = drive.nodes[season], drive.nodes[app.state.other_id]
        here.name, there.name = there.name, here.name
    elif action == "refuse-move":
        def refuse_once(name, call):
            if name == "move" and call[1] == season:
                drive.on_call = None
                drive.fail_next_write("refuse")
        drive.on_call = refuse_once
    elif action == "refuse-send":
        def refuse_next_send(name, call):
            if name == "submit":
                drive.on_call = None
                drive.fail_next_write("rejected")
        drive.on_call = refuse_next_send
    elif action == "refuse-trash":
        def refuse_next_trash(name, call):
            if name == "trash":
                drive.on_call = None
                drive.fail_next_write("refuse")
        drive.on_call = refuse_next_trash
    elif action == "refuse-folder":
        def refuse_folder_once(name, call):
            if name == "ensure_folder":
                drive.on_call = None
                drive.fail_next_write("refuse")
        drive.on_call = refuse_folder_once
    elif action == "recover":
        async with AsyncSessionLocal() as session:
            await ledger_tick(session, settings, drive)
    elif action in LOST_WRITES:
        slot = int(episodes[number]["slot"])
        async with AsyncSessionLocal() as session, serialized(session):
            await session.execute(text(
                f"CREATE TRIGGER lost_record BEFORE UPDATE ON cloud_file WHEN {LOST_WRITES[action]} "
                f"AND NEW.slot_id = {slot} BEGIN SELECT RAISE(IGNORE); END"))
            new = await session.scalar(select(CloudFile.file_id).where(
                CloudFile.slot_id == slot, CloudFile.placement == "inbox"))
            await session.commit()
        if action == "lose-back":
            def vanish_new(name, call):
                if name == "move" and call[0] == episodes[number]["old_file"]:
                    drive.on_call = None
                    drive.nodes[new].trashed = True
            drive.on_call = vanish_new
    elif action in LOST_MARKS:
        slot = int(episodes[number]["slot"])
        async with AsyncSessionLocal() as session, serialized(session):
            await session.execute(text(
                "CREATE TRIGGER lost_record BEFORE UPDATE ON ledger_step WHEN NEW.state = 'sent' "
                f"AND NEW.detail LIKE '%open={LOST_MARKS[action]}:%' "
                "AND (NEW.to_placement = 'shelf' OR NEW.compensates IS NOT NULL) AND NEW.file_ref IN "
                f"(SELECT id FROM cloud_file WHERE slot_id = {slot}) BEGIN SELECT RAISE(IGNORE); END"))
            await session.commit()
    elif action == "keep-records":
        async with AsyncSessionLocal() as session, serialized(session):
            await session.execute(text("DROP TRIGGER IF EXISTS lost_record"))
            await session.commit()
    elif action == "kept-trash":
        drive.nodes[episodes[number]["theirs"]].trashed = True
    elif action == "kept-gone":
        drive.vanish(episodes[number]["theirs"])
    elif action == "drop-scope":
        async with AsyncSessionLocal() as session, serialized(session):
            await session.execute(update(LedgerOp).where(LedgerOp.id == number).values(season_scope=None))
            await session.commit()
    elif action == "late-occupy":
        def occupy_before_the_move(name, call):
            if name == "move" and call[1] == season:
                drive.on_call = None
                drive.put_file(season, f"Show S01E{number:02d}.mp4", mime_type="video/mp4")
        drive.on_call = occupy_before_the_move
    else:
        raise HTTPException(404)
    return {}


if args.ui:
    app.router.routes[:] = [r for r in app.router.routes if getattr(r, "name", None) != "index"]
    static.mount_webui(app, args.ui)

uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
