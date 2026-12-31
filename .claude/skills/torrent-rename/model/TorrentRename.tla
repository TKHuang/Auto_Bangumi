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
     StepReads   _read: the rows to settle, their rule, the versions and the
                 folders AutoBangumi named for the torrent (put_in)
     StepMoves   _move: one move_torrent; it may be refused, and its answer
                 may be lost whether qBittorrent took it or not. The turn
                 before it writes the folder down (moves_to), if it finds
                 the show unchanged
     MoveLands   qBittorrent moves the files, in its own time
     StepNames   _name_folder: torrents_rename_file, only for a complete
                 torrent in its folder; refused, taken, or the answer lost.
                 A release whose episode another one has (taken) keeps its
                 name and stands by
     StepLooks   held() again: _judge_named, _judge_absent, _judge_refused say
                 what is there, never what was asked for. A file somebody
                 deleted on the disk is told as gone, a conflict, although
                 its torrent stays and says that it is whole (DiskLoses,
                 until the owner puts it back: DiskGains). A
                 qBittorrent before 5.0 cannot show that: there the torrent's
                 word is taken (ReadsDisk = FALSE), since nothing is deleted
                 for it
     StepWrites  _record: one turn that finds the versions as StepReads read
                 them, or writes nothing (ChecksVersions). One told as gone,
                 or as the owner's own, is not there to watch: renamed_at is
                 cleared (ClearsLost). That it was seen once is a fact of its
                 own (wasNamed: Torrent.was_named), by which its file is
                 still looked for once its torrent left qBittorrent
     Crash       the app stops after any call; what a turn wrote stays
   Whose the torrent is (HeldTorrent.ours): AutoBangumi's when it has its
   category or is in a folder AutoBangumi named for it. The owner may have
   added it for themselves, or take it over (OwnerTakes), give it to
   AutoBangumi (HandsOver) or only take the category away (Uncategorised).
   The owner's own is neither moved nor named, and the row says so (told
   owners, a conflict).
   Another torrent may name the same file and may have written it (OtherNames,
   OtherLeaves): it is neither moved nor named then, an error that is tried
   again (FileIdentity.shared, RenameOutcome.SHARED).
   The disk of the library may go away and come back (DiskGoes, DiskComes).
   Every call that looks raises then (LibraryAway): the step ends and writes
   nothing. Not here: a disk that goes while qBittorrent moves files.
   A tick settles what is Due (repositories/torrent.py to_settle).
   Retry a conflict or error, rename again: ask_to_settle / PENDING.
   Another release takes the episode while this one does not have it, or lost
   it (OtherPlaced), and may lose it again: gone from qBittorrent, let go of,
   or its swap failed (OtherGone).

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
    ReadsDisk,       \* the disk says whether the file is there (FALSE: the
                     \* code before, which took its torrent's word)
    AsksWhose,       \* the owner's own torrent is left alone (FALSE: the
                     \* code before, which went by the info-hash)
    WritesFolderFirst, \* the folder of a move is written down before the
                     \* move is sent (FALSE: only what was read back is)
    SparesSharedFile, \* a file another torrent may have written stays
                     \* (FALSE: the code before)
    WaitsForDisk,    \* a disk that is away says nothing (FALSE: the code
                     \* before, which read every file on it as gone)
    ClearsLost,      \* a release told as gone is not there to watch any more
                     \* (FALSE: the code before, which kept renamed_at)
    Happens          \* what of "owner", "other" and "away" may happen

Mine == 9            \* a folder of the owner's
Raw == <<0, 0>>
Names == {Raw} \cup (Titles \X Offsets)

VARIABLES title, offset, version, special,   \* what is wanted, of what
          taken,                             \* another release has the episode
          status, renamedAt, wasNamed,       \* the torrent row
          told,                              \* the last word on its file was
                                             \* that it is gone
          stood,                             \* a step saw it stand by, and
                                             \* nothing asked again since
          held, complete, folder, moving, file,  \* qBittorrent and the disk
          lost,                              \* no file on the disk any more
          blind,                             \* a look called it done then
          category, theirs,                  \* AutoBangumi's in qBittorrent;
                                             \* the owner made it their own
          named, putIn,                      \* the folders the row names, and
                                             \* those the step read
          other,                             \* another torrent has the file
          away,                              \* the disk of the library is
          wrong,                             \* what a step did or said wrong
          step, want, seen, out              \* the settle step under way
wanted == <<title, offset, version, special, taken>>
row == <<status, renamedAt, wasNamed, told, stood>>
files == <<held, complete, folder, moving, file>>
whose == <<category, theirs, named, other, away, wrong>>
disk == <<files, lost, blind, whose>>
settle == <<step, want, seen, out, putIn>>
vars == <<wanted, row, disk, settle>>

NoStep == step = "idle" /\ want = Raw /\ seen = 0 /\ out = "none" /\ putIn = {}

\* The number of its episode slot, and the one its name gets.
Number == IF special THEN 0 ELSE offset
NameNumber == IF special /\ OneOffsetRule THEN 0 ELSE offset

Init ==
    /\ title \in Titles /\ offset \in Offsets /\ version = 0
    /\ special \in BOOLEAN /\ taken \in BOOLEAN
    /\ status = "pending" /\ renamedAt = FALSE /\ wasNamed = FALSE /\ told = FALSE /\ stood = FALSE
    /\ held = TRUE /\ complete \in BOOLEAN
    /\ folder = title /\ moving = 0 /\ file = Raw
    /\ lost = FALSE /\ blind = FALSE
    /\ category = TRUE /\ theirs = FALSE /\ named = {title}
    /\ other = FALSE /\ away = FALSE /\ wrong = "nothing"
    /\ NoStep

(* ---- the owner ---- *)

EditSaves(t, o) ==
    /\ version < MaxEdits /\ <<t, o>> # <<title, offset>>
    /\ title' = t /\ offset' = o /\ version' = version + 1
    /\ status' = "pending" /\ stood' = FALSE
    /\ UNCHANGED <<special, taken, renamedAt, wasNamed, told, disk, settle>>

RenameAgain ==
    /\ status \in {"done", "standby"} /\ status' = "pending" /\ stood' = FALSE
    /\ UNCHANGED <<wanted, renamedAt, wasNamed, told, disk, settle>>

RetryConflict ==
    /\ status \in {"conflict", "error"} /\ status' = "pending"
    /\ UNCHANGED <<wanted, renamedAt, wasNamed, told, stood, disk, settle>>

\* The torrent leaves qBittorrent, its files stay on the disk.
Forgotten ==
    /\ held /\ complete /\ held' = FALSE /\ moving' = 0
    /\ UNCHANGED <<wanted, row, complete, folder, file, lost, blind, whose, settle>>

\* The file leaves the disk, its torrent stays in qBittorrent.
DiskLoses ==
    /\ held /\ complete /\ ~lost /\ ~away /\ lost' = TRUE
    /\ UNCHANGED <<wanted, row, files, blind, whose, settle>>

DiskGains ==
    /\ held /\ lost /\ ~away /\ lost' = FALSE
    /\ UNCHANGED <<wanted, row, files, blind, whose, settle>>

\* The owner makes it their own: out of the category, into their folder.
OwnerTakes ==
    /\ "owner" \in Happens /\ held /\ complete /\ moving = 0 /\ ~theirs /\ ~away /\ ~lost
    /\ category' = FALSE /\ theirs' = TRUE /\ folder' = Mine
    /\ UNCHANGED <<wanted, row, held, complete, moving, file, lost, blind, named, other, away, wrong, settle>>

HandsOver ==
    /\ theirs /\ held /\ category' = TRUE /\ theirs' = FALSE
    /\ UNCHANGED <<wanted, row, files, lost, blind, named, other, away, wrong, settle>>

Uncategorised ==
    /\ "owner" \in Happens /\ held /\ category /\ folder # Mine /\ category' = FALSE
    /\ UNCHANGED <<wanted, row, files, lost, blind, theirs, named, other, away, wrong, settle>>

OtherNames ==
    /\ "other" \in Happens /\ held /\ complete /\ moving = 0 /\ ~other /\ other' = TRUE
    /\ UNCHANGED <<wanted, row, files, lost, blind, category, theirs, named, away, wrong, settle>>

OtherLeaves ==
    /\ other /\ other' = FALSE
    /\ UNCHANGED <<wanted, row, files, lost, blind, category, theirs, named, away, wrong, settle>>

DiskGoes ==
    /\ "away" \in Happens /\ ~away /\ moving = 0 /\ away' = TRUE
    /\ UNCHANGED <<wanted, row, files, lost, blind, category, theirs, named, other, wrong, settle>>

DiskComes ==
    /\ away /\ away' = FALSE
    /\ UNCHANGED <<wanted, row, files, lost, blind, category, theirs, named, other, wrong, settle>>

(* ---- the other releases of the episode ---- *)

\* Placed by a step or a swap of this show, so by no other step under way.
OtherPlaced ==
    /\ step = "idle" /\ ~taken /\ ~renamedAt /\ taken' = TRUE
    /\ UNCHANGED <<title, offset, version, special, row, disk, settle>>

OtherGone ==
    /\ taken /\ taken' = FALSE /\ stood' = FALSE
    /\ UNCHANGED <<title, offset, version, special, status, renamedAt, wasNamed, told, disk, settle>>

(* ---- qBittorrent ---- *)

Completes ==
    /\ held /\ ~complete /\ complete' = TRUE
    /\ UNCHANGED <<wanted, row, held, folder, moving, file, lost, blind, whose, settle>>

MoveLands ==
    /\ moving # 0 /\ folder' = moving /\ moving' = 0
    /\ UNCHANGED <<wanted, row, held, complete, file, lost, blind, whose, settle>>

(* ---- one settle step ---- *)

StepEnds == step' = "idle" /\ want' = Raw /\ seen' = 0 /\ out' = "none" /\ putIn' = {}

InPlace == folder = want[1] /\ moving = 0
Unseen == away /\ ~WaitsForDisk
SeenGone == ReadsDisk /\ held /\ complete /\ moving = 0 /\ (lost \/ Unseen)
Ours == category \/ ~AsksWhose \/ folder \in putIn
Spared == other /\ SparesSharedFile
Sees == ~(away /\ WaitsForDisk)
\* The first thing that was wrong stays.
Wrong(what, happened) == wrong' = IF happened /\ wrong = "nothing" THEN what ELSE wrong

\* What a tick asks qBittorrent about: with nothing due it asks nothing.
Due ==
    \/ status \in {"pending", "error"}
    \/ WakesStandby /\ status = "standby" /\ ~taken

\* A torrent with an error was in qBittorrent, as one that was named.
StepReads ==
    /\ step = "idle" /\ Due
    /\ held \/ wasNamed \/ status = "error"
    /\ step' = "read" /\ want' = <<title, NameNumber>> /\ seen' = version /\ out' = "none"
    /\ putIn' = named \cup {title}
    /\ UNCHANGED <<wanted, row, disk>>

\* A call that has to look at a disk that is away.
Raises ==
    /\ step \in {"read", "moved", "named"} /\ ~Sees /\ StepEnds
    /\ UNCHANGED <<wanted, row, disk>>

StepMoves ==
    /\ step = "read" /\ Sees
    /\ IF held /\ Ours /\ folder # want[1] /\ moving = 0
       THEN IF seen # version
            THEN StepEnds /\ UNCHANGED <<moving, named, wrong>>
            ELSE /\ step' = "moved" /\ UNCHANGED <<want, seen, out, putIn>>
                 /\ named' = IF WritesFolderFirst THEN ({folder} \cap putIn) \cup {want[1]} ELSE named
                 \* Another file may have its name there.
                 /\ moving' \in IF Spared \/ (taken /\ file = want) THEN {0} ELSE {0, want[1]}
                 /\ Wrong("moved the owner's", theirs /\ moving' # 0)
       ELSE step' = "moved" /\ UNCHANGED <<moving, named, wrong, want, seen, out, putIn>>
    /\ UNCHANGED <<wanted, row, held, complete, folder, file, lost, blind, category, theirs, other, away>>

StepNames ==
    /\ step = "moved" /\ step' = "named" /\ Sees
    /\ IF held /\ ~Ours
       THEN UNCHANGED file /\ out' = "gone" /\ Wrong("called it the owner's", ~theirs)
       ELSE IF SeenGone
       THEN UNCHANGED file /\ out' = "gone" /\ Wrong("called it gone", ~lost)
       ELSE IF held /\ complete /\ moving = 0 /\ Spared
       THEN UNCHANGED <<file, wrong>> /\ out' = "error"
       ELSE IF held /\ InPlace /\ complete /\ taken
       THEN UNCHANGED <<file, wrong>> /\ out' = "standby"
       ELSE IF held /\ InPlace /\ complete /\ file # want
       THEN \/ file' = want /\ out' = "none" /\ Wrong("took the other's file", other)
            \/ UNCHANGED <<file, wrong>> /\ out' \in {"none", "conflict", "error"}
       ELSE /\ UNCHANGED <<file, wrong>>
            /\ IF held /\ moving = 0 /\ folder # want[1]
               THEN out' \in {"conflict", "error"}
               ELSE out' = "none"
    /\ UNCHANGED <<wanted, row, held, complete, folder, moving, lost, blind, category, theirs, named, other, away,
                   want, seen, putIn>>

StepLooks ==
    /\ step = "named" /\ step' = "looked" /\ Sees
    /\ out' = CASE out # "none" -> out
                [] SeenGone -> "gone"
                [] held /\ Ours /\ InPlace /\ complete /\ file = want -> "done"
                [] ~held /\ (wasNamed \/ status = "error") ->
                       IF wasNamed /\ ~taken /\ folder = want[1] /\ file = want /\ ~lost /\ ~Unseen
                       THEN "done" ELSE "conflict"
                [] OTHER -> "none"
    /\ blind' = (blind \/ (out' = "done" /\ lost))
    /\ Wrong("called it gone", out = "none" /\ SeenGone /\ ~lost)
    /\ UNCHANGED <<wanted, row, files, lost, category, theirs, named, other, away, want, seen, putIn>>

\* Of a torrent in its folder the row names that folder alone from then on.
StepWrites ==
    /\ step = "looked" /\ StepEnds
    /\ IF ChecksVersions => seen = version
       THEN /\ named' = IF held /\ Ours /\ InPlace THEN {want[1]} ELSE named
            /\ IF out # "none"
               THEN /\ status' = CASE out = "gone" -> "conflict"
                                   [] out = "standby" /\ ~RecordsStandby -> status
                                   [] OTHER -> out
                    /\ renamedAt' = (out = "done" \/ (renamedAt /\ ~(out = "gone" /\ ClearsLost)))
                    /\ wasNamed' = (wasNamed \/ out = "done" \/ (out = "gone" /\ ClearsLost))
                    /\ told' = (out = "gone" \/ (told /\ out # "done"))
                    /\ stood' = (out = "standby" /\ taken)
               ELSE UNCHANGED row
       ELSE UNCHANGED <<row, named>>
    /\ UNCHANGED <<wanted, files, lost, blind, category, theirs, other, away, wrong>>

Crash ==
    /\ step # "idle" /\ StepEnds
    /\ UNCHANGED <<wanted, row, disk>>

Next ==
    \/ \E t \in Titles, o \in Offsets : EditSaves(t, o)
    \/ RenameAgain \/ RetryConflict \/ Forgotten \/ DiskLoses \/ DiskGains
    \/ OwnerTakes \/ HandsOver \/ Uncategorised
    \/ OtherNames \/ OtherLeaves \/ DiskGoes \/ DiskComes
    \/ OtherPlaced \/ OtherGone
    \/ Completes \/ MoveLands
    \/ StepReads \/ StepMoves \/ StepNames \/ StepLooks \/ StepWrites \/ Raises \/ Crash

(* ---- rules ---- *)

TypeOK ==
    /\ title \in Titles /\ offset \in Offsets /\ version \in 0..MaxEdits
    /\ special \in BOOLEAN /\ taken \in BOOLEAN /\ stood \in BOOLEAN
    /\ status \in {"pending", "done", "standby", "conflict", "error"}
    /\ folder \in Titles \cup {Mine} /\ moving \in {0} \cup Titles /\ file \in Names
    /\ step \in {"idle", "read", "moved", "named", "looked"}
    /\ want \in Names /\ out \in {"none", "done", "standby", "conflict", "error", "gone"}
    /\ {renamedAt, wasNamed, told, lost, blind, category, theirs, other, away} \subseteq BOOLEAN
    /\ named \subseteq Titles \cup {Mine} /\ putIn \subseteq Titles \cup {Mine}

\* A torrent marked done has its files in the show's folder, unless the owner
\* took them to theirs since (a step says done only of one InPlace) ...
DoneInTheFolder ==
    status = "done" => folder \in {title, Mine} /\ moving = 0

\* ... under the name of its episode slot, which the title, season and offset
\* give, at every moment.
DoneNamedForTheRule ==
    status = "done" => file = <<title, Number>>

\* ... and was there at the look that said so.
DoneOfAFileThere == ~blind

\* The owner's own torrent is neither moved nor named ...
LeavesTheOwners == wrong # "moved the owner's"

\* ... and AutoBangumi's is never taken for one, whatever became of a move.
OursStaysOurs == wrong # "called it the owner's"

\* A file another torrent may have written is not taken from it.
LeavesTheOthersFile == wrong # "took the other's file"

\* A file is called gone only when it is.
GoneIsGone == wrong # "called it gone"

\* An episode that could be watched never loses the time it first could, but
\* for a look that found its file gone ...
WatchableStays == wasNamed /\ ~told => renamedAt

\* ... and then it is not one to watch, until a look finds it again.
LostIsNotWatchable == told => ~renamedAt

\* A release seen to stand by is not looked at again until something asks.
DecidedOnce == stood => ~Due

\* ... and is not left behind once its episode has no file in use.
StandbyTakesOver == status = "standby" /\ ~taken => Due

\* Witnesses, expected to fail: each of these states is reachable.
NeverDone == status # "done"
NeverDoneAfterTwoEdits == ~(status = "done" /\ version = 2)
NeverDoneWithoutTheTorrent == ~(status = "done" /\ ~held /\ version > 0)
NeverStandsBy == status # "standby"
NeverTheOwners == ~(status = "conflict" /\ theirs)
NeverDoneThenLost == ~(out = "gone" /\ renamedAt /\ lost)
NeverFoundAgain == ~(out = "done" /\ told)
NeverReplacedAfterItsLoss == ~(told /\ lost /\ taken)
=============================================================================
