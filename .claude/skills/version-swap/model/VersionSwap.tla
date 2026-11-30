------------------------------ MODULE VersionSwap ------------------------------
(* One version swap of one episode slot: the old release A holds the official
   name, the swap puts release B there. Download-Before-Delete, with a crash
   possible between any cloud change and the database write that records it.

   Executor: services/version_swap.py VersionSwapService.advance_swap_step.
   Each step reads the stored step and the cloud, calls the downloader, then
   writes with advance_swap (a CAS from the step it read). A crash after a
   cloud change and before its write is the next action not happening; the
   rerun is the same step action enabled again from the state left behind.

     requested   ReqInSeason  B is already in the Season folder -> staged
                 ReqStage     no staged task found (inspect_staged) ->
                              stage_torrent (cloud only)
                 ReqRecord    a staged task exists -> fetching (+ task id)
     fetching    FetchReady   complete, verified -> staged
                 FetchFail    dead / time up / verify mismatch -> failed,
                              the staged task and file cleaned
     staged      StRecord     write the id of the file holding the name
                 StRetire     retire_file on that id (cloud only)
                 StRefused    retire_file answers REFUSED -> failed
                 StDone       the recorded file no longer holds the name ->
                              old_retired
     old_retired OrPlace      place_file B onto the free name (cloud only)
                 OrRecord     B holds the name -> placed, active := B
                 OrTaken      another file holds the name -> failed name_taken
     placed      Finish       -> done
   Environment: the download finishes or dies, the time limit passes, the user
   cancels (requested / fetching), the user pins the slot (API: only with no
   swap in flight, else 409), another file takes a free name (Intrude). *)
EXTENDS Naturals

CONSTANTS
    InSeason,      \* B was downloaded into the Season folder (auto upgrade)
    AdoptStaged,   \* requested looks for a staged task before staging again
    AllowIntruder, \* another program may take the official name while free
    RerunRefusesNewHolder  \* the code before the fix: a rerun of staged that
                           \* found another file under the name failed as
                           \* retire_refused, though A was already retired

Inflight == {"requested", "fetching", "staged", "old_retired", "placed"}

VARIABLES step, err, active, recorded, taskRec, oldFile, newFile, name,
          tasks, retires, intruded, timeUp, verifyBad, refuse, pinned, trigger
vars == <<step, err, active, recorded, taskRec, oldFile, newFile, name,
          tasks, retires, intruded, timeUp, verifyBad, refuse, pinned, trigger>>

Init ==
    /\ step = "none" /\ err = "none" /\ active = "A"
    /\ recorded = FALSE /\ taskRec = FALSE
    /\ oldFile = "official" /\ name = "A"
    /\ newFile = IF InSeason THEN "ready" ELSE "none"
    /\ tasks = 0 /\ retires = 0 /\ intruded = FALSE /\ timeUp = FALSE
    /\ verifyBad \in BOOLEAN /\ refuse \in BOOLEAN
    /\ pinned = FALSE /\ trigger = "none"

(* ---- starting a swap ---- *)

\* renamer decide -> Replace, or reconcile_slots: desired_member is the
\* pinned member first, so an automatic swap starts only on an unpinned slot.
AutoStart ==
    /\ step = "none" /\ ~pinned
    /\ step' = "requested" /\ trigger' = "auto"
    /\ UNCHANGED <<err, active, recorded, taskRec, oldFile, newFile, name, tasks,
                   retires, intruded, timeUp, verifyBad, refuse, pinned>>

\* POST /episodes/{slot}/switch keeping the active member: 409 while a swap
\* is in flight.
Pin ==
    /\ step \notin Inflight /\ ~pinned
    /\ pinned' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, taskRec, oldFile, newFile, name,
                   tasks, retires, intruded, timeUp, verifyBad, refuse, trigger>>

(* ---- requested ---- *)

ReqInSeason ==
    /\ step = "requested" /\ InSeason
    /\ IF verifyBad
       THEN step' = "failed" /\ err' = "verify"
       ELSE step' = "staged" /\ err' = err
    /\ UNCHANGED <<active, recorded, taskRec, oldFile, newFile, name, tasks,
                   retires, intruded, timeUp, verifyBad, refuse, pinned, trigger>>

ReqStage ==
    /\ step = "requested" /\ ~InSeason /\ ~taskRec
    /\ AdoptStaged => newFile = "none"
    /\ newFile' = "downloading" /\ tasks' = tasks + 1
    /\ UNCHANGED <<step, err, active, recorded, taskRec, oldFile, name, retires,
                   intruded, timeUp, verifyBad, refuse, pinned, trigger>>

ReqRecord ==
    /\ step = "requested" /\ ~InSeason /\ newFile # "none"
    /\ step' = "fetching" /\ taskRec' = TRUE
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name, tasks, retires,
                   intruded, timeUp, verifyBad, refuse, pinned, trigger>>

(* ---- fetching ---- *)

FetchReady ==
    /\ step = "fetching" /\ newFile = "ready" /\ ~timeUp /\ ~verifyBad
    /\ step' = "staged"
    /\ UNCHANGED <<err, active, recorded, taskRec, oldFile, newFile, name, tasks,
                   retires, intruded, timeUp, verifyBad, refuse, pinned, trigger>>

FetchFail ==
    /\ step = "fetching"
    /\ \/ newFile = "dead" \/ timeUp \/ (newFile = "ready" /\ verifyBad)
    /\ step' = "failed"
    /\ err' = IF timeUp THEN "timeout"
              ELSE IF newFile = "dead" THEN "source_dead" ELSE "verify"
    /\ newFile' = "cleaned"
    /\ UNCHANGED <<active, recorded, taskRec, oldFile, name, tasks, retires,
                   intruded, timeUp, verifyBad, refuse, pinned, trigger>>

(* ---- staged: record the file in use, then retire it by that id ---- *)

StRecord ==
    /\ step = "staged" /\ ~recorded /\ name = "A"
    /\ recorded' = TRUE
    /\ UNCHANGED <<step, err, active, taskRec, oldFile, newFile, name, tasks,
                   retires, intruded, timeUp, verifyBad, refuse, pinned, trigger>>

StRetire ==
    /\ step = "staged" /\ recorded /\ name = "A" /\ ~refuse
    /\ oldFile' = "trash" /\ name' = "free" /\ retires' = retires + 1
    /\ UNCHANGED <<step, err, active, recorded, taskRec, newFile, tasks,
                   intruded, timeUp, verifyBad, refuse, pinned, trigger>>

StRefused ==
    /\ step = "staged" /\ recorded /\ name = "A" /\ refuse
    /\ step' = "failed" /\ err' = "refused" /\ recorded' = FALSE
    /\ newFile' = IF InSeason THEN newFile ELSE "cleaned"
    /\ UNCHANGED <<active, taskRec, oldFile, name, tasks, retires, intruded,
                   timeUp, verifyBad, refuse, pinned, trigger>>

\* No file held the name (nothing to retire), or the recorded one is gone,
\* even when another file has taken the name since (that is name_taken next).
StDone ==
    /\ step = "staged" /\ name # "A"
    /\ RerunRefusesNewHolder => name # "X"
    /\ step' = "old_retired"
    /\ UNCHANGED <<err, active, recorded, taskRec, oldFile, newFile, name, tasks,
                   retires, intruded, timeUp, verifyBad, refuse, pinned, trigger>>

StRerunRefused ==
    /\ RerunRefusesNewHolder
    /\ step = "staged" /\ recorded /\ name = "X"
    /\ step' = "failed" /\ err' = "refused" /\ recorded' = FALSE
    /\ UNCHANGED <<active, taskRec, oldFile, newFile, name, tasks, retires,
                   intruded, timeUp, verifyBad, refuse, pinned, trigger>>

(* ---- old_retired: place B, then record it ---- *)

OrPlace ==
    /\ step = "old_retired" /\ name = "free" /\ newFile = "ready"
    /\ name' = "B" /\ newFile' = "official"
    /\ UNCHANGED <<step, err, active, recorded, taskRec, oldFile, tasks, retires,
                   intruded, timeUp, verifyBad, refuse, pinned, trigger>>

OrRecord ==
    /\ step = "old_retired" /\ name = "B"
    /\ step' = "placed" /\ active' = "B"
    /\ UNCHANGED <<err, recorded, taskRec, oldFile, newFile, name, tasks, retires,
                   intruded, timeUp, verifyBad, refuse, pinned, trigger>>

OrTaken ==
    /\ step = "old_retired" /\ name = "X"
    /\ step' = "failed" /\ err' = "name_taken"
    /\ UNCHANGED <<active, recorded, taskRec, oldFile, newFile, name, tasks,
                   retires, intruded, timeUp, verifyBad, refuse, pinned, trigger>>

Finish ==
    /\ step = "placed" /\ step' = "done"
    /\ UNCHANGED <<err, active, recorded, taskRec, oldFile, newFile, name, tasks,
                   retires, intruded, timeUp, verifyBad, refuse, pinned, trigger>>

(* ---- environment ---- *)

DownloadDone ==
    /\ newFile = "downloading" /\ newFile' = "ready"
    /\ UNCHANGED <<step, err, active, recorded, taskRec, oldFile, name, tasks,
                   retires, intruded, timeUp, verifyBad, refuse, pinned, trigger>>

DownloadDies ==
    /\ newFile = "downloading" /\ newFile' = "dead"
    /\ UNCHANGED <<step, err, active, recorded, taskRec, oldFile, name, tasks,
                   retires, intruded, timeUp, verifyBad, refuse, pinned, trigger>>

TimePasses ==
    /\ ~timeUp /\ step \in {"requested", "fetching"} /\ timeUp' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, taskRec, oldFile, newFile, name,
                   tasks, retires, intruded, verifyBad, refuse, pinned, trigger>>

Cancel ==
    /\ step \in {"requested", "fetching"} /\ step' = "cancelled"
    /\ UNCHANGED <<err, active, recorded, taskRec, oldFile, newFile, name, tasks,
                   retires, intruded, timeUp, verifyBad, refuse, pinned, trigger>>

Intrude ==
    /\ AllowIntruder /\ ~intruded /\ name = "free"
    /\ name' = "X" /\ intruded' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, taskRec, oldFile, newFile, tasks,
                   retires, timeUp, verifyBad, refuse, pinned, trigger>>

Next ==
    \/ AutoStart \/ Pin
    \/ ReqInSeason \/ ReqStage \/ ReqRecord
    \/ FetchReady \/ FetchFail
    \/ StRecord \/ StRetire \/ StRefused \/ StDone \/ StRerunRefused
    \/ OrPlace \/ OrRecord \/ OrTaken \/ Finish
    \/ DownloadDone \/ DownloadDies \/ TimePasses \/ Cancel \/ Intrude

(* ---- rules ---- *)

TypeOK ==
    /\ step \in Inflight \cup {"none", "done", "failed", "cancelled"}
    /\ active \in {"A", "B"}
    /\ name \in {"A", "B", "X", "free"}
    /\ oldFile \in {"official", "trash"}
    /\ newFile \in {"none", "downloading", "ready", "dead", "official", "cleaned"}

\* I1: one active member, and with no swap in flight its file holds the
\* official name (name_taken aside, see I9).
OneActiveNamed ==
    (step \in {"none", "done", "failed", "cancelled"} /\ err # "name_taken")
        => name = active

\* I3: the file in use is retired only once B is a verified file.
DownloadBeforeDelete ==
    oldFile = "trash" => newFile \in {"ready", "official"}

\* I6: an automatic swap never runs on a pinned slot.
PinnedNeverAuto ==
    (trigger = "auto" /\ step \in Inflight) => ~pinned

\* I8: a rerun never stages twice or retires a second file.
RerunAddsNothing ==
    tasks <= 1 /\ retires <= 1

\* I9: a failed swap leaves A active and in place, except name_taken.
FailedKeepsTheOld ==
    step = "failed" =>
        /\ active = "A"
        /\ (oldFile = "official" \/ err = "name_taken")

\* Bounds the noadopt config, where a rerun may stage without end.
StagedAtMostTwice == tasks <= 2

\* Witnesses, expected to fail: each of these states is reachable.
NeverDone == step # "done"
NeverNameTaken == err # "name_taken"
=============================================================================
