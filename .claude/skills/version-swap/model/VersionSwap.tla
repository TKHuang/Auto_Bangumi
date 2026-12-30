------------------------------ MODULE VersionSwap ------------------------------
(* One version swap of one episode slot: the old release A holds the official
   name, the swap puts release B, whose file is in the Season folder, there.
   Download-Before-Delete, with a crash possible between any cloud change and
   the database write that records it.

   Executor: services/version_swap.py VersionSwapService.advance_swap_step.
   Each step reads the stored step and the cloud, calls the downloader, then
   writes with advance_swap (a CAS from the step it read). A crash after a
   cloud change and before its write is the next action not happening; the
   rerun is the same step action enabled again from the state left behind.

     requested   (waits)      the settle has not named A for the show as it
                              is now, or still moves B (services/renamer.py)
                 ReqInSeason  B, in the Season folder, is verified -> staged,
                              in the turn that finds the show as it was
                              checked: an edit meanwhile waits again
     staged      (waits)      B is downloading again (a qBittorrent recheck)
                 StTimeout    ... past the time limit, nothing recorded ->
                              failed timeout, nothing retired
                 StLost       B is gone after it was verified -> failed
                              source_dead; a recorded id stays recorded (the
                              listing cannot tell A still there from A
                              retired and still listed)
                 StNotOwner   the file holding the name is not A's download
                              -> failed retire_refused, nothing retired
                 StShared     another card has A's torrent too -> the same
                 StRecord     write the id of the file holding the name
                 StRetire     retire_file on that id (cloud only)
                 StRefused    retire_file answers REFUSED -> failed
                 StDone       the recorded file no longer holds the name ->
                              old_retired
     old_retired OrPlace      place_file B onto the free name (cloud only);
                              while the retired file is still listed
                              (ghost) it waits, and place_file answers
                              CONFLICT
                 OrRecord     B holds the name -> placed, active := B
                 OrTaken      another file holds the name, or the retired
                              file is still listed past the settle time ->
                              failed name_taken
     placed      Finish       -> done
   Environment: B is rechecked and downloads again (Recheck), that download
   finishes or dies, the time limit passes, the user cancels (requested), the
   user pins the slot (API: only with no swap in flight, else 409), another
   file takes a free name (Intrude), the verified B vanishes in staged, before
   or after A is retired (Vanish), the owner moves A aside and puts a file of
   their own, Y, under the name (Usurp), the listing stops showing the file
   the retire moved to the recycle bin (GhostFades: PikPak keeps listing it
   for a moment), the settle time after the retire passes (SettlePasses).
   The owner edits title, season, year or offset (Edit), so another name is
   the official one and A has the old one until the show's settle names it
   (Settles); past requested the edit is refused (show_edit.py, 409
   swap_in_flight). An edit after the swap ended is not of this model. *)
EXTENDS Naturals

CONSTANTS
    AllowIntruder, \* another program may take the official name while free
    RerunRefusesNewHolder, \* the code before the fix: a rerun of staged that
                           \* found another file under the name failed as
                           \* retire_refused, though A was already retired
    ChecksBeforeRetire,    \* staged checks B is still there and the file
                           \* under the name is A's download before it
                           \* records and retires it (FALSE: the code before)
    ChecksComplete,        \* requested and staged wait while B downloads
                           \* again (FALSE: the code before, which took a
                           \* rechecked file's announced size as on disk)
    WaitsOutGhost,         \* old_retired waits while only the retired
                           \* file's id still lists under the name (FALSE:
                           \* the code before, which failed name_taken)
    LostKeepsRecordedId,   \* staged keeps the recorded id on source_dead
                           \* (FALSE: the code before, which kept it only
                           \* when the listing no longer showed that file)
    WaitsForSettle,        \* requested waits until the show is settled
                           \* (FALSE: the code before)
    EditWaitsForSwap,      \* an edit past requested is refused
    ChecksSharers          \* staged refuses to retire a file whose torrent
                           \* another card has too (FALSE: the code before)

Inflight == {"requested", "staged", "old_retired", "placed"}

VARIABLES step, err, active, recorded, oldFile, newFile, name,
          retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
          victim, usurped, strangerTrashed, retiredWith, ghost, settleUp
vars == <<step, err, active, recorded, oldFile, newFile, name,
          retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
          victim, usurped, strangerTrashed, retiredWith, ghost, settleUp>>
others == <<victim, usurped, strangerTrashed, retiredWith, ghost, settleUp>>

Init ==
    /\ step = "none" /\ err = "none" /\ active = "A"
    /\ recorded = FALSE
    /\ oldFile = "official" /\ name = "A" /\ newFile = "ready"
    /\ retires = 0 /\ intruded = FALSE /\ timeUp = FALSE
    /\ verifyBad \in BOOLEAN /\ refuse \in BOOLEAN /\ shared \in BOOLEAN
    /\ pinned = FALSE /\ trigger = "none"
    /\ victim = "none" /\ usurped = FALSE /\ strangerTrashed = FALSE
    /\ retiredWith = "none" /\ ghost = FALSE /\ settleUp = FALSE

(* ---- starting a swap ---- *)

\* renamer decide -> Replace, or reconcile_slots: desired_member is the
\* pinned member first, so an automatic swap starts only on an unpinned slot.
AutoStart ==
    /\ step = "none" /\ ~pinned
    /\ step' = "requested" /\ trigger' = "auto"
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned>>
    /\ UNCHANGED others

\* POST /episodes/{slot}/switch keeping the active member: 409 while a swap
\* is in flight.
Pin ==
    /\ step \notin Inflight /\ ~pinned
    /\ pinned' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, trigger>>
    /\ UNCHANGED others

(* ---- requested ---- *)

ReqInSeason ==
    /\ step = "requested"
    /\ ChecksComplete => newFile = "ready"
    /\ WaitsForSettle => oldFile # "stale"
    /\ IF verifyBad
       THEN step' = "failed" /\ err' = "verify"
       ELSE step' = "staged" /\ err' = err
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

(* ---- staged: record the file in use, then retire it by that id ---- *)

\* The files under the name staged takes for A's: only A's own download, or
\* without the check any file there (Y, the owner's own file).
Holders == IF ChecksBeforeRetire THEN {"A"} ELSE {"A", "Y"}
\* B is still a verified file, whole on disk (without the checks: not looked
\* at, or a file downloading again taken as there).
NewThere ==
    ChecksBeforeRetire =>
        \/ newFile = "ready"
        \/ ~ChecksComplete /\ newFile = "downloading"

\* A was retired: its id stays recorded and the name no longer holds it.
ARetired == recorded /\ name # victim

StLost ==
    /\ ChecksBeforeRetire
    /\ step = "staged" /\ newFile = "lost"
    /\ step' = "failed" /\ err' = "source_dead"
    /\ IF LostKeepsRecordedId \/ (ARetired /\ ~ghost)
       THEN UNCHANGED <<recorded, victim>>
       ELSE recorded' = FALSE /\ victim' = "none"
    /\ UNCHANGED <<active, oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger, usurped, strangerTrashed,
                   retiredWith, ghost, settleUp>>

StTimeout ==
    /\ ChecksComplete
    /\ step = "staged" /\ ~recorded /\ timeUp /\ newFile \in {"downloading", "dead"}
    /\ step' = "failed" /\ err' = "timeout"
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

StNotOwner ==
    /\ ChecksBeforeRetire
    /\ step = "staged" /\ ~recorded /\ name = "Y" /\ NewThere
    /\ step' = "failed" /\ err' = "refused"
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger, others>>

StShared ==
    /\ ChecksSharers /\ shared
    /\ step = "staged" /\ ~recorded /\ name \in Holders /\ NewThere
    /\ step' = "failed" /\ err' = "refused"
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger, others>>

StRecord ==
    /\ ChecksSharers => ~shared
    /\ step = "staged" /\ ~recorded /\ name \in Holders /\ NewThere
    /\ recorded' = TRUE /\ victim' = name
    /\ UNCHANGED <<step, err, active, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
                   usurped, strangerTrashed, retiredWith, ghost, settleUp>>

\* PikPak keeps listing the file it moved to the recycle bin for a moment.
StRetire ==
    /\ step = "staged" /\ recorded /\ name = victim /\ ~refuse /\ NewThere
    /\ name' = "free" /\ retires' = retires + 1 /\ retiredWith' = newFile
    /\ ghost' = TRUE
    /\ IF victim = "A"
       THEN oldFile' = "trash" /\ UNCHANGED strangerTrashed
       ELSE strangerTrashed' = TRUE /\ UNCHANGED oldFile
    /\ UNCHANGED <<step, err, active, recorded, newFile,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger, victim, usurped,
                   settleUp>>

StRefused ==
    /\ step = "staged" /\ recorded /\ name = victim /\ refuse
    /\ step' = "failed" /\ err' = "refused" /\ recorded' = FALSE /\ victim' = "none"
    /\ UNCHANGED <<active, oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger, usurped, strangerTrashed,
                   retiredWith, ghost, settleUp>>

\* No file held the name (nothing to retire), or the recorded one is gone,
\* even when another file has taken the name since (that is name_taken next).
StDone ==
    /\ step = "staged" /\ NewThere
    /\ \/ ~recorded /\ name = "free"
       \/ recorded /\ name # victim
    /\ RerunRefusesNewHolder => name # "X"
    /\ step' = "old_retired"
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

StRerunRefused ==
    /\ RerunRefusesNewHolder
    /\ step = "staged" /\ recorded /\ name = "X"
    /\ step' = "failed" /\ err' = "refused" /\ recorded' = FALSE
    /\ UNCHANGED <<active, oldFile, newFile, name, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

(* ---- old_retired: place B, then record it ---- *)

OrPlace ==
    /\ step = "old_retired" /\ name = "free" /\ ~ghost /\ newFile = "ready"
    /\ name' = "B" /\ newFile' = "official"
    /\ UNCHANGED <<step, err, active, recorded, oldFile, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

OrRecord ==
    /\ step = "old_retired" /\ name = "B"
    /\ step' = "placed" /\ active' = "B"
    /\ UNCHANGED <<err, recorded, oldFile, newFile, name, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

\* Another file under the name fails at once. A name held only by the retired
\* file still listed fails only past the settle time (before the fix: at once).
OrTaken ==
    /\ step = "old_retired"
    /\ \/ name = "X"
       \/ ghost /\ (settleUp \/ ~WaitsOutGhost)
    /\ step' = "failed" /\ err' = "name_taken"
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Finish ==
    /\ step = "placed" /\ step' = "done"
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

(* ---- environment ---- *)

DownloadDone ==
    /\ newFile = "downloading" /\ newFile' = "ready"
    /\ UNCHANGED <<step, err, active, recorded, oldFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

DownloadDies ==
    /\ newFile = "downloading" /\ newFile' = "dead"
    /\ UNCHANGED <<step, err, active, recorded, oldFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

TimePasses ==
    /\ ~timeUp /\ step \in {"requested", "staged"} /\ timeUp' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile, name,
                   retires, intruded, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Cancel ==
    /\ step = "requested" /\ step' = "cancelled"
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Intrude ==
    /\ AllowIntruder /\ ~intruded /\ name = "free"
    /\ name' = "X" /\ intruded' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile,
                   retires, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Vanish ==
    /\ step = "staged" /\ newFile \in {"ready", "downloading"}
    /\ newFile' = "lost"
    /\ UNCHANGED <<step, err, active, recorded, oldFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger, others>>

\* A qBittorrent recheck: B in the Season folder downloads again.
Recheck ==
    /\ step \in {"requested", "staged"} /\ newFile = "ready"
    /\ newFile' = "downloading"
    /\ UNCHANGED <<step, err, active, recorded, oldFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

GhostFades ==
    /\ ghost /\ ghost' = FALSE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
                   victim, usurped, strangerTrashed, retiredWith, settleUp>>

SettlePasses ==
    /\ step = "old_retired" /\ ~settleUp /\ settleUp' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
                   victim, usurped, strangerTrashed, retiredWith, ghost>>

Usurp ==
    /\ ~usurped /\ ~recorded /\ name = "A"
    /\ step \in {"none", "requested", "staged"}
    /\ name' = "Y" /\ oldFile' = "aside" /\ usurped' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, newFile, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger, victim,
                   strangerTrashed, retiredWith, ghost, settleUp>>

\* Another name is the official one; A's file still has the old one.
Edit ==
    /\ name = "A"
    /\ step \in {"none", "requested"} \/ (~EditWaitsForSwap /\ step = "staged")
    /\ name' = "free" /\ oldFile' = "stale"
    /\ UNCHANGED <<step, err, active, recorded, newFile, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Settles ==
    /\ oldFile = "stale" /\ name = "free"
    /\ name' = "A" /\ oldFile' = "official"
    /\ UNCHANGED <<step, err, active, recorded, newFile, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Next ==
    \/ AutoStart \/ Pin \/ Edit \/ Settles
    \/ ReqInSeason
    \/ StLost \/ StTimeout \/ StNotOwner \/ StShared \/ StRecord \/ StRetire \/ StRefused \/ StDone \/ StRerunRefused
    \/ OrPlace \/ OrRecord \/ OrTaken \/ Finish
    \/ DownloadDone \/ DownloadDies \/ TimePasses \/ Cancel \/ Intrude \/ Vanish \/ Recheck
    \/ Usurp \/ GhostFades \/ SettlePasses

(* ---- rules ---- *)

TypeOK ==
    /\ step \in Inflight \cup {"none", "done", "failed", "cancelled"}
    /\ active \in {"A", "B"}
    /\ name \in {"A", "B", "X", "Y", "free"}
    /\ oldFile \in {"official", "stale", "trash", "aside"}
    /\ newFile \in {"downloading", "ready", "dead", "official", "lost"}
    /\ victim \in {"none", "A", "Y"}
    /\ retiredWith \in {"none", "downloading", "ready", "dead", "official", "lost"}
    /\ ghost \in BOOLEAN /\ settleUp \in BOOLEAN

\* The two failures after A was retired, both keeping its id: name_taken,
\* and source_dead when B vanished after the retire.
KeptRetiredId == err = "name_taken" \/ (err = "source_dead" /\ ARetired)

\* I1: one active member, and with no swap in flight and the show settled its
\* file holds the official name (a failure after the retire aside, see I9;
\* and unless the owner put a file of their own there).
OneActiveNamed ==
    (/\ step \in {"none", "done", "failed", "cancelled"}
     /\ ~KeptRetiredId /\ ~usurped /\ oldFile # "stale")
        => name = active

\* I3: the file in use is retired only while B is a verified file, whole on
\* disk.
DownloadBeforeDelete ==
    oldFile = "trash" => retiredWith = "ready"

\* I6: an automatic swap never runs on a pinned slot.
PinnedNeverAuto ==
    (trigger = "auto" /\ step \in Inflight) => ~pinned

\* I8: a rerun never retires a second file.
RerunAddsNothing == retires <= 1

\* I9: a failed swap leaves A active and its file where it was (under the
\* name, or where the owner moved it), except the two failures after the
\* retire, which keep A's id: the page says what became of it.
FailedKeepsTheOld ==
    step = "failed" =>
        /\ active = "A"
        /\ (oldFile # "trash" \/ KeptRetiredId)

\* Only A's own download is ever retired, never a file the owner put under
\* the name.
RetiresOnlyTheOld == ~strangerTrashed

\* A swap that is done left no second file of the episode behind.
DoneRetiresTheOld == step = "done" => oldFile = "trash"

\* A file another card has too is never retired.
KeepsSharedFile == shared => oldFile # "trash"

\* name_taken means a file holds the name: never the retired file still
\* listed for a moment after the retire (only once the settle time passed).
NameTakenOnlyWhenTaken ==
    (err = "name_taken" /\ name = "free") => settleUp

\* Witnesses, expected to fail: each of these states is reachable.
NeverDone == step # "done"
NeverNameTaken == err # "name_taken"
NeverLostAfterRetire == ~(step = "failed" /\ err = "source_dead" /\ ARetired)
=============================================================================
