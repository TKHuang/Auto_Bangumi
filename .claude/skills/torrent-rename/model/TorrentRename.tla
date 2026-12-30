----------------------------- MODULE TorrentRename -----------------------------
(* Where one torrent's files are and what they are called, and its
   rename_status / renamed_at, while the settle runs and the owner edits the
   show at any moment. An edit only writes what is wanted; the settle alone
   moves and names files, and writes done only for what it read back.

   Edit: services/show_edit.py edit_show, one database turn, no lock and no
   downloader
     EditSaves   title, season, year or offset change, the versions of the
                 series and the card go up, ask_to_settle marks its rows
                 PENDING and leaves renamed_at
     A merge or undo that moves the row to a card of another show
     (services/bangumi_merge.py _rehouse) is an edit here: the write asks for
     the card it read too (record_settled).
   Settle: scheduler/jobs/rename.py -> services/renamer.py settle_series, one
   step of one show; steps run one after another in the downloader lane
     StepReads   _read: the rows to settle, their rule and the versions
     StepMoves   _move: one move_torrent; it may be refused, and its answer
                 may be lost whether qBittorrent took it or not
     MoveLands   qBittorrent moves the files, in its own time
     StepNames   _name_folder: torrents_rename_file, only for a complete
                 torrent in its folder; refused, taken, or the answer lost.
                 A release whose episode another one has (taken) keeps its
                 name and stands by
     StepLooks   held() again: _judge_named, _judge_gone, _judge_refused say
                 what is there, never what was asked for. A file somebody
                 deleted on the disk is told as gone, a conflict, although
                 its torrent stays and says that it is whole (DiskLoses). A
                 qBittorrent before 5.0 cannot show that: there the torrent's
                 word is taken (ReadsDisk = FALSE), since nothing is deleted
                 for it
     StepWrites  _record: one turn that finds the versions as StepReads read
                 them, or writes nothing (ChecksVersions)
     Crash       the app stops after any call; nothing was written
   A tick settles what is Due (repositories/torrent.py to_settle).
   Retry a conflict or error, rename again: ask_to_settle / PENDING.
   Another release takes the episode while this one never had it (OtherPlaced)
   and may lose it again: gone from qBittorrent, let go of, or its swap failed
   (OtherGone).

   Not here: how a row comes to a file. Every new download of a row begins with
   nothing of an older one on it (repositories/torrent.py _begin), so what
   Init says of status and renamedAt holds for each (test_submit_ends.py).

   The title stands for title, season and year: they name the folder and the
   file. The offset counts regular episodes only (domain/episode_naming.py
   offset_number): a special keeps its number, in its name as in the key of
   its episode slot (Number), which a version swap goes by. *)
EXTENDS Naturals

CONSTANTS
    Titles, Offsets, MaxEdits,
    ChecksVersions,  \* _record writes only while the show is as it was read
                     \* (FALSE: the write trusts what the step read)
    OneOffsetRule,   \* names count the offset as the slots do (FALSE: the
                     \* code before, whose names moved specials too)
    RecordsStandby,  \* what the settle decided of a release that stands by is
                     \* written down (FALSE: the code before, which left it
                     \* pending)
    WakesStandby,    \* one that stands by is due once its episode has no
                     \* file in use (FALSE: only an edit asks again)
    ReadsDisk        \* the disk says whether the file is there (FALSE: the
                     \* code before, which took its torrent's word)

Raw == <<0, 0>>
Names == {Raw} \cup (Titles \X Offsets)

VARIABLES title, offset, version, special,   \* what is wanted, of what
          taken,                             \* another release has the episode
          status, renamedAt, wasDone,        \* the torrent row
          stood,                             \* a step saw it stand by, and
                                             \* nothing asked again since
          held, complete, folder, moving, file,  \* qBittorrent and the disk
          lost,                              \* no file on the disk any more
          blind,                             \* a look called it done then
          step, want, seen, out              \* the settle step under way
wanted == <<title, offset, version, special, taken>>
row == <<status, renamedAt, wasDone, stood>>
files == <<held, complete, folder, moving, file>>
disk == <<files, lost, blind>>
settle == <<step, want, seen, out>>
vars == <<wanted, row, disk, settle>>

NoStep == step = "idle" /\ want = Raw /\ seen = 0 /\ out = "none"

\* The number of its episode slot, and the one its name gets.
Number == IF special THEN 0 ELSE offset
NameNumber == IF special /\ OneOffsetRule THEN 0 ELSE offset

Init ==
    /\ title \in Titles /\ offset \in Offsets /\ version = 0
    /\ special \in BOOLEAN /\ taken \in BOOLEAN
    /\ status = "pending" /\ renamedAt = FALSE /\ wasDone = FALSE /\ stood = FALSE
    /\ held = TRUE /\ complete \in BOOLEAN
    /\ folder = title /\ moving = 0 /\ file = Raw
    /\ lost = FALSE /\ blind = FALSE
    /\ NoStep

(* ---- the owner ---- *)

EditSaves(t, o) ==
    /\ version < MaxEdits /\ <<t, o>> # <<title, offset>>
    /\ title' = t /\ offset' = o /\ version' = version + 1
    /\ status' = "pending" /\ stood' = FALSE
    /\ UNCHANGED <<special, taken, renamedAt, wasDone, disk, settle>>

RenameAgain ==
    /\ status \in {"done", "standby"} /\ status' = "pending" /\ stood' = FALSE
    /\ UNCHANGED <<wanted, renamedAt, wasDone, disk, settle>>

RetryConflict ==
    /\ status \in {"conflict", "error"} /\ status' = "pending"
    /\ UNCHANGED <<wanted, renamedAt, wasDone, stood, disk, settle>>

\* The torrent leaves qBittorrent, its files stay on the disk.
Forgotten ==
    /\ held /\ complete /\ held' = FALSE /\ moving' = 0
    /\ UNCHANGED <<wanted, row, complete, folder, file, lost, blind, settle>>

\* The file leaves the disk, its torrent stays in qBittorrent.
DiskLoses ==
    /\ held /\ complete /\ ~lost /\ lost' = TRUE
    /\ UNCHANGED <<wanted, row, files, blind, settle>>

(* ---- the other releases of the episode ---- *)

\* Placed by a step or a swap of this show, so by no other step under way.
OtherPlaced ==
    /\ step = "idle" /\ ~taken /\ ~wasDone /\ taken' = TRUE
    /\ UNCHANGED <<title, offset, version, special, row, disk, settle>>

OtherGone ==
    /\ taken /\ taken' = FALSE /\ stood' = FALSE
    /\ UNCHANGED <<title, offset, version, special, status, renamedAt, wasDone, disk, settle>>

(* ---- qBittorrent ---- *)

Completes ==
    /\ held /\ ~complete /\ complete' = TRUE
    /\ UNCHANGED <<wanted, row, held, folder, moving, file, lost, blind, settle>>

MoveLands ==
    /\ moving # 0 /\ folder' = moving /\ moving' = 0
    /\ UNCHANGED <<wanted, row, held, complete, file, lost, blind, settle>>

(* ---- one settle step ---- *)

InPlace == folder = want[1] /\ moving = 0
SeenGone == ReadsDisk /\ held /\ complete /\ moving = 0 /\ lost

\* What a tick asks qBittorrent about: with nothing due it asks nothing.
Due ==
    \/ status \in {"pending", "error"}
    \/ WakesStandby /\ status = "standby" /\ ~taken

StepReads ==
    /\ step = "idle" /\ Due
    /\ held \/ renamedAt
    /\ step' = "read" /\ want' = <<title, NameNumber>> /\ seen' = version /\ out' = "none"
    /\ UNCHANGED <<wanted, row, disk>>

StepMoves ==
    /\ step = "read" /\ step' = "moved"
    /\ IF held /\ folder # want[1] /\ moving = 0
       THEN moving' \in {0, want[1]}
       ELSE UNCHANGED moving
    /\ UNCHANGED <<wanted, row, held, complete, folder, file, lost, blind, want, seen, out>>

StepNames ==
    /\ step = "moved" /\ step' = "named"
    /\ IF SeenGone
       THEN UNCHANGED file /\ out' = "conflict"
       ELSE IF held /\ InPlace /\ complete /\ taken
       THEN UNCHANGED file /\ out' = "standby"
       ELSE IF held /\ InPlace /\ complete /\ file # want
       THEN \/ file' = want /\ out' = "none"
            \/ UNCHANGED file /\ out' \in {"none", "conflict", "error"}
       ELSE /\ UNCHANGED file
            /\ IF held /\ moving = 0 /\ folder # want[1]
               THEN out' \in {"conflict", "error"}
               ELSE out' = "none"
    /\ UNCHANGED <<wanted, row, held, complete, folder, moving, lost, blind, want, seen>>

StepLooks ==
    /\ step = "named" /\ step' = "looked"
    /\ out' = CASE out # "none" -> out
                [] SeenGone -> "conflict"
                [] held /\ InPlace /\ complete /\ file = want -> "done"
                [] ~held /\ renamedAt ->
                       IF folder = want[1] /\ file = want /\ ~lost THEN "done" ELSE "conflict"
                [] OTHER -> "none"
    /\ blind' = (blind \/ (out' = "done" /\ lost))
    /\ UNCHANGED <<wanted, row, files, lost, want, seen>>

StepEnds == step' = "idle" /\ want' = Raw /\ seen' = 0 /\ out' = "none"

StepWrites ==
    /\ step = "looked" /\ StepEnds
    /\ IF out # "none" /\ (ChecksVersions => seen = version)
       THEN /\ status' = IF out = "standby" /\ ~RecordsStandby THEN status ELSE out
            /\ renamedAt' = (renamedAt \/ out = "done")
            /\ wasDone' = (wasDone \/ out = "done")
            /\ stood' = (out = "standby" /\ taken)
       ELSE UNCHANGED row
    /\ UNCHANGED <<wanted, disk>>

Crash ==
    /\ step # "idle" /\ StepEnds
    /\ UNCHANGED <<wanted, row, disk>>

Next ==
    \/ \E t \in Titles, o \in Offsets : EditSaves(t, o)
    \/ RenameAgain \/ RetryConflict \/ Forgotten \/ DiskLoses
    \/ OtherPlaced \/ OtherGone
    \/ Completes \/ MoveLands
    \/ StepReads \/ StepMoves \/ StepNames \/ StepLooks \/ StepWrites \/ Crash

(* ---- rules ---- *)

TypeOK ==
    /\ title \in Titles /\ offset \in Offsets /\ version \in 0..MaxEdits
    /\ special \in BOOLEAN /\ taken \in BOOLEAN /\ stood \in BOOLEAN
    /\ status \in {"pending", "done", "standby", "conflict", "error"}
    /\ folder \in Titles /\ moving \in {0} \cup Titles /\ file \in Names
    /\ step \in {"idle", "read", "moved", "named", "looked"}
    /\ want \in Names /\ out \in {"none", "done", "standby", "conflict", "error"}
    /\ lost \in BOOLEAN /\ blind \in BOOLEAN

\* A torrent marked done has its files in the show's folder ...
DoneInTheFolder ==
    status = "done" => folder = title /\ moving = 0

\* ... under the name of its episode slot, which the title, season and offset
\* give, at every moment.
DoneNamedForTheRule ==
    status = "done" => file = <<title, Number>>

\* ... and was there at the look that said so.
DoneOfAFileThere == ~blind

\* An episode that could be watched never loses the time it first could.
WatchableStays == wasDone => renamedAt

\* A release seen to stand by is not looked at again until something asks.
DecidedOnce == stood => ~Due

\* ... and is not left behind once its episode has no file in use.
StandbyTakesOver == status = "standby" /\ ~taken => Due

\* Witnesses, expected to fail: each of these states is reachable.
NeverDone == status # "done"
NeverDoneAfterTwoEdits == ~(status = "done" /\ wasDone /\ version = 2)
NeverDoneWithoutTheTorrent == ~(status = "done" /\ ~held /\ version > 0)
NeverStandsBy == status # "standby"
NeverDoneThenLost == ~(status = "conflict" /\ wasDone /\ lost /\ held)
=============================================================================
