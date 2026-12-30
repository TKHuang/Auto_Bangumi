---------------------------- MODULE LedgerRelocate ----------------------------
(* One RELOCATE op of a series (services/relocate.py, the executor with the
   RELOCATE rules of domain/op_kinds.py): the series' placed files move by
   file ID from the old Season folder to the new one under new names, every
   file first into the op's own
   prepared/ folder under a name of its own (phase 1), then each to its new
   place under its new name (phase 2), renamed in prepared/ right before it
   leaves; a rename onto a name another file holds in prepared/ is refused
   (file_name_duplicated, write_refused). PikPak
   lands a move late, may never confirm one (write_unconfirmed), and lands a
   move onto a taken name as "(1)". Before the commit the owner may drop a
   file under a new name, or move one of the series' files away; the tidy
   may place a new episode; the owner may move the new Season folder out of
   its path (a move into it and the commit first read it up its chain:
   destination_moved); the owner may retry or roll back a stopped op.
   After the commit, the cleanup trashes the old Season folder only when two
   looks a day apart found no file in it (services/empty_folder.py, the rule
   an inbox folder goes by), and notes it trashed only once a read shows
   it so (the trash may land late or never); one that still reads live is
   looked at from the start. The old show folder then goes the same way. The owner may put a file of their own into that folder until
   the trash is sent, and one listing PikPak calls complete may leave it out
   (the model assumes PikPak never does so for a whole day). A file that
   arrives after the second look goes with the folder: PikPak has no
   conditional trash. So does one that arrived after the first look and that
   the second leaves out (LATE_UNSEEN TRUE, an accepted finding): no read
   shows it before the trash. A series without a Mikan id is unique by its identity
   (normalized title, season, cour): the series' row has the old one until
   the commit, and the op's relocation holds the new one (series.py
   get_by_fallback, identity_holder), so a feed item of either (Feed) finds
   this series and never makes another. The executor keeps no memory between
   actions (a crash anywhere is a no-op): every decision reads the database
   (step states) and the cloud (loc).

   Not modelled (tests/test_ledger/test_relocate.py covers them): an old
   video the owner bound (its confirmed season scope, and the rollback of one
   the op put in the new folder), the cleanup's path check of the old folder
   (kept:moved), its pending:trash_sent mark kept across reads that tell
   nothing, the read by its ID of each file the ledger knew there, and an old
   folder the show is edited back to (kept:in_ledger). *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    SAME_FOLDER,   \* an offset-only edit: the old and the new Season folder are one; V1's new name is V2's old one
    SHELF_AND_SUB, \* the files are V1 (official), its subtitle S and a shelved version B in .versions/, not V1 and V2
    DIRECT_ORDER,  \* strawman: each file straight to its new place, one after the other (no evacuation to prepared/ first)
    FLIP_AT_OPEN,  \* strawman (shape B): the rule and slot keys change when the op opens, not in its commit turn
    TIDY_GATED,    \* the tidy leaves a series with an unfinished RELOCATE alone (TidyService's series gate)
    PER_FILE_COMP, \* strawman: the other kinds' compensations (KindRules), one step per file from its first step, later file first
    CLEAN_UNWALKED, \* strawman: the cleanup trashes the old Season folder without a full walk
    CLEAN_ONE_LOOK, \* strawman (before 2026-12-30): one empty listing is enough
    LATE_UNSEEN,   \* TRUE: the second listing, too, may leave out a file, one that arrived after the first look
    PREP_NEW_NAMES, \* strawman (before 9582763b): phase 1 names each file its new name in prepared/
    IDENTITY_UNHELD, \* strawman (before 2026-12-30): the new identity is neither checked at the open nor held until the end
    CLEAN_UNREAD,  \* strawman (before 2026-12-30, the old show folder): a sent trash is noted as done
    CLEAN_GIVES_UP, \* strawman (before 2026-12-31): a folder that reads live after its trash is kept for good
    DEST_UNCHECKED  \* strawman (before a810299b): no read of the new Season folder's path before a move into it or the commit

Files == IF SHELF_AND_SUB THEN {"V1", "S", "B"} ELSE {"V1", "V2"}
Old   == "S1"
New   == IF SAME_FOLDER THEN "S1" ELSE "S2"
OldShelf == "S1/.versions"
NewShelf == IF SAME_FOLDER THEN "S1/.versions" ELSE "S2/.versions"
Prep  == "prep"
Away  == "away"

Home(f, season, shelf) == IF f = "B" THEN shelf ELSE season
OldName == [f \in Files |-> CASE f = "V1" -> "e1" [] f = "V2" -> "e2" [] f = "S" -> "e1.srt" [] f = "B" -> "e1 - B"]
NewName == [f \in Files |-> IF SAME_FOLDER
                              THEN (CASE f = "V1" -> "e2" [] f = "V2" -> "e3" [] f = "S" -> "e2.srt" [] f = "B" -> "e2 - B")
                              ELSE (CASE f = "V1" -> "n1" [] f = "V2" -> "n2" [] f = "S" -> "n1.srt" [] f = "B" -> "n1 - B")]
OldPos(f) == <<Home(f, Old, OldShelf), OldName[f]>>
NewPos(f) == <<Home(f, New, NewShelf), NewName[f]>>
PrepPos(f) == IF PREP_NEW_NAMES THEN <<Prep, NewName[f]>> ELSE <<Prep, f>>   \* staging_name: unique per file
AwayPos(f) == <<Away, OldName[f]>>
Suffixed(p) == <<p[1], "taken(1)">>

Order == IF SHELF_AND_SUB THEN <<"V1", "S", "B">> ELSE <<"V1", "V2">>
K == Len(Order)

\* The op's steps, in order (domain/relocate.py plan_relocate).
Forward ==
    IF DIRECT_ORDER
    THEN [i \in 1..K |-> [f |-> Order[i], from |-> OldPos(Order[i]), to |-> NewPos(Order[i])]]
    ELSE [i \in 1..(2 * K) |->
            IF i <= K THEN [f |-> Order[i], from |-> OldPos(Order[i]), to |-> PrepPos(Order[i])]
            ELSE [f |-> Order[i - K], from |-> PrepPos(Order[i - K]), to |-> NewPos(Order[i - K])]]
N == Len(Forward)

VARIABLES
    loc,        \* each file's place in the cloud; "X" the owner's file, "T" the tidy's new episode, "O" the owner's in the old folder
    inflight,   \* a write PikPak accepted and has not landed: the place it goes, or <<>>
    step,       \* forward step states
    comp,       \* compensation steps (a sequence of [f, from, to, st])
    opState,    \* "none" "planned" "running" "needs_owner" "rolling_back" "committed" "rolled_back"
    stopCode,   \* why the op stopped
    stopHolder, \* the file that held the name of a name_taken stop
    rule,       \* the series' season/offset/title: "old" or "new"
    keys,       \* the slots' (season, episode_key): "old" or "new"
    dropped,    \* the owner dropped a file
    tidied,     \* the tidy placed the new episode
    away,       \* the series' file the owner moved out of the library, or ""
    cleanup,    \* what is noted of the old Season folder: "none" "empty_once" "sent" "kept" "trashed"
    omitted,    \* a listing PikPak called complete left a file out
    old,        \* that folder in the cloud: "live", "sent" (its trash is accepted), "gone"
    other,      \* the identity another series was made with: "none" "old" "new"
    binned,     \* the files that were in the old Season folder when it was trashed
    newMoved,   \* the owner moved the new Season folder out of its path (by its ID, files and all)
    intoMoved   \* a move into the new Season folder was sent after it left its path

vars == <<loc, inflight, step, comp, opState, stopCode, stopHolder, rule, keys, dropped, tidied, away,
          cleanup, omitted, old, other, binned, newMoved, intoMoved>>
ops == <<step, comp, opState, stopCode, stopHolder, rule, keys>>
world == <<dropped, tidied, away, cleanup, omitted, old, other, binned, newMoved, intoMoved>>

All == Files \cup {"X", "T", "O"}
Absent == <<"", "">>

Init ==
    /\ loc = [g \in All |-> IF g \in Files THEN OldPos(g) ELSE Absent]
    /\ inflight = [g \in Files |-> <<>>]
    /\ step = [i \in 1..N |-> "pending"]
    /\ comp = << >>
    /\ opState = "none"
    /\ stopCode = "" /\ stopHolder = ""
    /\ rule = "old" /\ keys = "old"
    /\ dropped = FALSE /\ tidied = FALSE /\ away = ""
    /\ cleanup = "none" /\ omitted = FALSE /\ old = "live" /\ other = "none" /\ binned = {}
    /\ newMoved = FALSE /\ intoMoved = FALSE

HolderOf(p, f) == {g \in All \ {f} : loc[g] = p}
\* Leaving prepared/ under another name: the rename there first, onto a name
\* another file holds in prepared/ (refused, file_name_duplicated).
PrepClash(f, to) == IF loc[f][1] = Prep /\ to[1] # Prep /\ to[2] # loc[f][2]
                    THEN HolderOf(<<Prep, to[2]>>, f) ELSE {}
IntoNew(to) == to # <<>> /\ to[1] \in {New, NewShelf}
Unfinished == opState \in {"planned", "running", "needs_owner", "rolling_back"}

\* The edit: preflight passed, op written with every step and its claims.
Open ==
    /\ opState = "none"
    /\ IDENTITY_UNHELD \/ other # "new"        \* 409 identity_taken
    /\ opState' = "planned"
    /\ IF FLIP_AT_OPEN THEN rule' = "new" /\ keys' = "new" ELSE UNCHANGED <<rule, keys>>
    /\ UNCHANGED <<loc, inflight, step, comp, stopCode, stopHolder>> /\ UNCHANGED world

Start ==
    /\ opState = "planned"
    /\ opState' = "running"
    /\ UNCHANGED <<loc, inflight, step, comp, stopCode, stopHolder, rule, keys>> /\ UNCHANGED world

Stop(code, holder) ==
    /\ opState' = "needs_owner" /\ stopCode' = code /\ stopHolder' = holder

\* The first forward step not verified, as the executor reads it.
Next1 == CHOOSE i \in 1..N : step[i] # "verified" /\ \A j \in 1..(i-1) : step[j] = "verified"

\* One pass of the executor on the current step: a step it sent is read back
\* (verified once landed, else it waits); a pending one is checked, then sent.
Work ==
    /\ opState = "running"
    /\ \E i \in 1..N : step[i] # "verified"
    /\ LET i == Next1
           s == Forward[i]
           f == s.f IN
       IF step[i] = "sent"
       THEN /\ inflight[f] = <<>>
            /\ IF loc[f] = s.to
               THEN /\ step' = [step EXCEPT ![i] = "verified"] /\ UNCHANGED <<opState, stopCode, stopHolder>>
               ELSE IF loc[f] = Suffixed(s.to)
               THEN /\ Stop("name_taken", "suffix") /\ step' = [step EXCEPT ![i] = "failed"]
               ELSE /\ Stop("moved_elsewhere", "") /\ step' = [step EXCEPT ![i] = "failed"]
            /\ UNCHANGED inflight
       ELSE IF loc[f] = s.to
       THEN /\ step' = [step EXCEPT ![i] = "verified"]
            /\ UNCHANGED <<opState, stopCode, stopHolder, inflight>>
       ELSE IF loc[f] # s.from
       THEN /\ Stop("moved_elsewhere", "") /\ step' = [step EXCEPT ![i] = "failed"] /\ UNCHANGED inflight
       ELSE IF PrepClash(f, s.to) # {}
       THEN /\ Stop("write_refused", CHOOSE g \in PrepClash(f, s.to) : TRUE)
            /\ step' = [step EXCEPT ![i] = "failed"] /\ UNCHANGED inflight
       ELSE IF s.to[1] # Prep /\ HolderOf(s.to, f) # {}
       THEN /\ Stop("name_taken", CHOOSE g \in HolderOf(s.to, f) : TRUE)
            /\ step' = [step EXCEPT ![i] = "failed"] /\ UNCHANGED inflight
       ELSE IF ~DEST_UNCHECKED /\ newMoved /\ IntoNew(s.to)
       THEN /\ Stop("destination_moved", "")
            /\ step' = [step EXCEPT ![i] = "failed"] /\ UNCHANGED inflight
       ELSE /\ step' = [step EXCEPT ![i] = "sent"]
            /\ inflight' = [inflight EXCEPT ![f] = s.to]
            /\ UNCHANGED <<opState, stopCode, stopHolder>>
    /\ intoMoved' = (intoMoved \/ (step'[Next1] = "sent" /\ step[Next1] = "pending" /\ newMoved
                                   /\ IntoNew(Forward[Next1].to)))
    /\ UNCHANGED <<loc, comp, rule, keys>>
    /\ UNCHANGED <<dropped, tidied, away, cleanup, omitted, old, other, binned, newMoved>>

\* PikPak runs an accepted move; onto a taken name it lands as "(1)".
Land(f) ==
    /\ inflight[f] # <<>>
    /\ LET p == inflight[f] IN
       loc' = [loc EXCEPT ![f] = IF HolderOf(p, f) # {} THEN Suffixed(p) ELSE p]
    /\ inflight' = [inflight EXCEPT ![f] = <<>>]
    /\ UNCHANGED ops /\ UNCHANGED world

\* A move PikPak accepted is not read back within PASSES_FOR_OWNER passes:
\* the op stops write_unconfirmed and its step stays sent.
Unconfirmed(f) ==
    /\ opState \in {"running", "rolling_back"}
    /\ inflight[f] # <<>>
    /\ Stop("write_unconfirmed", "")
    /\ UNCHANGED <<loc, inflight, step, comp, rule, keys>> /\ UNCHANGED world

\* The commit turn: every step verified; the rule and every slot key flip
\* together. The database refuses an identity another series has.
Commit ==
    /\ opState = "running"
    /\ \A i \in 1..N : step[i] = "verified"
    /\ DEST_UNCHECKED \/ ~newMoved
    /\ other # "new"
    /\ opState' = "committed"
    /\ rule' = "new" /\ keys' = "new"
    /\ UNCHANGED <<loc, inflight, step, comp, stopCode, stopHolder>> /\ UNCHANGED world

\* Every step verified, but the new Season folder left its path: the op
\* stops before its commit (_destination_held).
HoldCommit ==
    /\ opState = "running"
    /\ \A i \in 1..N : step[i] = "verified"
    /\ ~DEST_UNCHECKED /\ newMoved
    /\ Stop("destination_moved", "")
    /\ UNCHANGED <<loc, inflight, step, comp, rule, keys>> /\ UNCHANGED world

\* The owner's retry: failed steps are sent again from where things are read now.
Retry ==
    /\ opState = "needs_owner"
    /\ comp = << >>
    /\ step' = [i \in 1..N |-> IF step[i] = "failed" THEN "pending" ELSE step[i]]
    /\ opState' = "running" /\ stopCode' = "" /\ stopHolder' = ""
    /\ UNCHANGED <<loc, inflight, comp, rule, keys>> /\ UNCHANGED world

\* The owner's rollback of a stopped op with no step sent (writes_may_land).
Touched(i) == step[i] \notin {"pending"}
RevTouched == SelectSeq([k \in 1..N |-> N + 1 - k], LAMBDA i : Touched(i))
Rollback ==
    /\ opState = "needs_owner"
    /\ comp = << >>
    /\ \A i \in 1..N : step[i] # "sent"
    /\ \E i \in 1..N : Touched(i)
    /\ comp' = IF PER_FILE_COMP
               THEN \* one step per touched file, back from wherever, to its old place; later file first
                    LET fs == {Forward[i].f : i \in {j \in 1..N : Touched(j)}}
                        order == SelectSeq([k \in 1..K |-> Order[K + 1 - k]], LAMBDA g : g \in fs) IN
                    [k \in 1..Len(order) |-> [f |-> order[k], from |-> <<"*", "*">>, to |-> OldPos(order[k]),
                                              st |-> "pending"]]
               ELSE [k \in 1..Len(RevTouched) |->
                       [f |-> Forward[RevTouched[k]].f, from |-> Forward[RevTouched[k]].to,
                        to |-> Forward[RevTouched[k]].from, st |-> "pending"]]
    /\ opState' = "rolling_back" /\ stopCode' = "" /\ stopHolder' = ""
    /\ UNCHANGED <<loc, inflight, step, rule, keys>> /\ UNCHANGED world

NextC == CHOOSE k \in 1..Len(comp) : comp[k].st # "verified" /\ \A j \in 1..(k-1) : comp[j].st = "verified"

CompWork ==
    /\ opState = "rolling_back"
    /\ \E k \in 1..Len(comp) : comp[k].st # "verified"
    /\ LET k == NextC
           c == comp[k]
           f == c.f IN
       IF c.st = "sent"
       THEN /\ inflight[f] = <<>>
            /\ IF loc[f] = c.to
               THEN /\ comp' = [comp EXCEPT ![k].st = "verified"] /\ UNCHANGED <<opState, stopCode, stopHolder>>
               ELSE /\ Stop("comp_blocked", "") /\ comp' = [comp EXCEPT ![k].st = "pending"]
            /\ UNCHANGED inflight
       ELSE IF loc[f] = c.to
       THEN /\ comp' = [comp EXCEPT ![k].st = "verified"]
            /\ UNCHANGED <<opState, stopCode, stopHolder, inflight>>
       ELSE IF loc[f] = Suffixed(c.to) \/ (c.from # <<"*", "*">> /\ loc[f] \notin {c.from, Suffixed(c.from)})
                \/ loc[f][1] = Away
       THEN /\ Stop("comp_blocked", "") /\ UNCHANGED <<comp, inflight>>
       ELSE IF PrepClash(f, c.to) # {}
       THEN /\ Stop("write_refused", CHOOSE g \in PrepClash(f, c.to) : TRUE) /\ UNCHANGED <<comp, inflight>>
       ELSE IF c.to[1] # Prep /\ HolderOf(c.to, f) # {}
       THEN /\ Stop("name_taken", CHOOSE g \in HolderOf(c.to, f) : TRUE) /\ UNCHANGED <<comp, inflight>>
       ELSE /\ comp' = [comp EXCEPT ![k].st = "sent"]
            /\ inflight' = [inflight EXCEPT ![f] = c.to]
            /\ UNCHANGED <<opState, stopCode, stopHolder>>
    /\ UNCHANGED <<loc, step, rule, keys>> /\ UNCHANGED world

RetryComp ==
    /\ opState = "needs_owner" /\ comp # << >>
    /\ opState' = "rolling_back" /\ stopCode' = "" /\ stopHolder' = ""
    /\ UNCHANGED <<loc, inflight, step, comp, rule, keys>> /\ UNCHANGED world

RolledBack ==
    /\ opState = "rolling_back"
    /\ \A k \in 1..Len(comp) : comp[k].st = "verified"
    /\ opState' = "rolled_back"
    /\ UNCHANGED <<loc, inflight, step, comp, stopCode, stopHolder, rule, keys>> /\ UNCHANGED world

\* The owner drops a file of their own under a new name before the commit.
Drop ==
    /\ ~dropped /\ opState \in {"planned", "running", "needs_owner"}
    /\ \E f \in Files : HolderOf(NewPos(f), "X") = {} /\ loc' = [loc EXCEPT !["X"] = NewPos(f)]
    /\ dropped' = TRUE
    /\ UNCHANGED <<inflight>> /\ UNCHANGED ops
    /\ UNCHANGED <<tidied, away, cleanup, omitted, old, other, binned, newMoved, intoMoved>>

\* The owner moves one of the series' files out of the library before the
\* commit (no move of it in flight: PikPak would then land that move after).
MoveAway ==
    /\ away = "" /\ Unfinished
    /\ \E f \in Files :
        /\ inflight[f] = <<>>
        /\ loc' = [loc EXCEPT ![f] = AwayPos(f)]
        /\ away' = f
    /\ UNCHANGED <<inflight>> /\ UNCHANGED ops
    /\ UNCHANGED <<dropped, tidied, cleanup, omitted, old, other, binned, newMoved, intoMoved>>

\* The owner moves the new Season folder, files and all, out of the path the
\* edit names before the commit (no move into it in flight).
MoveNew ==
    /\ ~newMoved /\ Unfinished
    /\ \A f \in Files : ~IntoNew(inflight[f])
    /\ newMoved' = TRUE
    /\ UNCHANGED <<loc, inflight, intoMoved>> /\ UNCHANGED ops
    /\ UNCHANGED <<dropped, tidied, away, cleanup, omitted, old, other, binned>>

\* The tidy places a new episode into the Season folder the rule names now.
TidyPlace ==
    /\ ~tidied /\ opState # "none"
    /\ TIDY_GATED => opState \in {"committed", "rolled_back"}
    /\ LET p == <<IF rule = "new" THEN New ELSE Old, "e9">> IN
       /\ HolderOf(p, "T") = {}
       /\ loc' = [loc EXCEPT !["T"] = p]
    /\ tidied' = TRUE
    /\ UNCHANGED <<inflight>> /\ UNCHANGED ops
    /\ UNCHANGED <<dropped, away, cleanup, omitted, old, other, binned, newMoved, intoMoved>>

\* The owner puts a file of their own into the old Season folder, or had one
\* there: any time until its trash is sent.
DropOld ==
    /\ opState = "committed" /\ ~SAME_FOLDER /\ old = "live" /\ cleanup \in {"none", "empty_once"}
    /\ loc["O"] = Absent
    /\ loc' = [loc EXCEPT !["O"] = <<Old, "mine">>]
    /\ UNCHANGED <<inflight>> /\ UNCHANGED ops /\ UNCHANGED world

\* After the commit (clean_old_folders): one look at the old Season folder,
\* .versions/ too. A file it shows keeps the folder for good; found empty
\* twice, its trash is noted as sent, then sent once. The first look may leave
\* out what is there, the second only what came after a first that did not
\* (LATE_UNSEEN). A read then says how the trash ended: still live, the two
\* looks start over.
InOld == {g \in All : loc[g][1] \in {Old, OldShelf}}
Clean ==
    /\ opState = "committed" /\ cleanup \in {"none", "empty_once"} /\ ~SAME_FOLDER /\ old # "gone"
    /\ \E misses \in IF omitted \/ InOld = {} \/ (cleanup = "empty_once" /\ ~LATE_UNSEEN)
                      THEN {FALSE} ELSE BOOLEAN :
        /\ omitted' = (omitted \/ misses)
        /\ IF ~CLEAN_UNWALKED /\ ~misses /\ InOld # {}
           THEN cleanup' = "kept" /\ UNCHANGED old
           ELSE IF CLEAN_UNWALKED \/ CLEAN_ONE_LOOK \/ cleanup = "empty_once"
           THEN cleanup' = "sent" /\ old' = "sent"
           ELSE cleanup' = "empty_once" /\ UNCHANGED old
    /\ UNCHANGED <<loc, inflight>> /\ UNCHANGED ops
    /\ UNCHANGED <<dropped, tidied, away, other, binned, newMoved, intoMoved>>

LandTrash ==
    /\ old = "sent"
    /\ old' = "gone" /\ binned' = InOld
    /\ UNCHANGED <<loc, inflight>> /\ UNCHANGED ops
    /\ UNCHANGED <<dropped, tidied, away, cleanup, omitted, other, newMoved, intoMoved>>

\* The trash never reached PikPak, or was not taken.
LoseTrash ==
    /\ old = "sent"
    /\ old' = "live"
    /\ UNCHANGED <<loc, inflight>> /\ UNCHANGED ops
    /\ UNCHANGED <<dropped, tidied, away, cleanup, omitted, other, binned, newMoved, intoMoved>>

ReadTrash ==
    /\ cleanup = "sent" \/ (cleanup \in {"none", "empty_once"} /\ old = "gone")
    /\ cleanup' = IF old = "gone" \/ CLEAN_UNREAD THEN "trashed" ELSE IF CLEAN_GIVES_UP THEN "kept" ELSE "none"
    /\ UNCHANGED <<loc, inflight>> /\ UNCHANGED ops
    /\ UNCHANGED <<dropped, tidied, away, omitted, old, other, binned, newMoved, intoMoved>>

\* A feed item of an identity (resolve_series_for_rss): the series that has
\* it, or is being moved to it, is found; else another series is made. An
\* offset edit leaves the identity as it is.
Feed ==
    /\ other = "none" /\ ~SAME_FOLDER
    /\ \E id \in {"old", "new"} \ {rule} :
        /\ IDENTITY_UNHELD \/ ~Unfinished
        /\ other' = id
    /\ UNCHANGED <<loc, inflight>> /\ UNCHANGED ops
    /\ UNCHANGED <<dropped, tidied, away, cleanup, omitted, old, binned, newMoved, intoMoved>>

Next ==
    \/ Open \/ Start \/ Work \/ Commit \/ HoldCommit \/ Retry \/ Rollback \/ CompWork \/ RetryComp \/ RolledBack
    \/ Drop \/ MoveAway \/ MoveNew \/ TidyPlace \/ DropOld \/ Clean \/ LandTrash \/ LoseTrash \/ ReadTrash \/ Feed
    \/ \E f \in Files : Land(f) \/ Unconfirmed(f)

Spec == Init /\ [][Next]_vars

\* ---- Rules ----

\* The series' rule and its slots' keys name where the episodes are: they
\* change together, and only in the commit turn.
KeysFlipWithRule == keys = rule
RuleNewOnlyCommitted == rule = "new" => opState = "committed"

\* A committed op left every file at its new place under its new name, but
\* one the owner moved out of the library (MovedNeverFollowed keeps it there).
CommittedIsWhole == opState = "committed" => \A f \in Files \ {away} : loc[f] = NewPos(f)

\* Nothing the series owns is left in the old Season folder once committed.
NoneLeftBehind ==
    (opState = "committed" /\ ~SAME_FOLDER) => \A g \in Files \cup {"T"} : loc[g][1] \notin {Old, OldShelf}

\* A rolled-back op put every file back, and the rule never changed.
RolledBackIsWhole == opState = "rolled_back" => (\A f \in Files \ {away} : loc[f] = OldPos(f)) /\ rule = "old"

\* The op never stops on a name its own file holds.
NeverBlockedBySelf == ~(opState = "needs_owner" /\ stopHolder \in Files)

\* A file of the owner is never moved by the op.
ForeignUntouched == dropped => loc["X"][1] \in {New, NewShelf}

\* A file the owner moved out of the library stays where the owner put it.
MovedNeverFollowed == away # "" => loc[away] = AwayPos(away)

\* The cleanup trashes the old Season folder only when no file is in it.
CleanOnlyEmpty == binned = {}

\* The owner is told the old folder went to the trash only when it did.
TrashedReadsSo == cleanup = "trashed" => old = "gone"

\* The cleanup keeps the old Season folder for good only for a file in it.
KeptForAFile == cleanup = "kept" => InOld # {}

\* A move whose files are all in place can always be saved: no other show has
\* taken the identity it needs. No two shows ever have one identity.
CommitCanBeSaved ==
    ~(opState = "running" /\ (\A i \in 1..N : step[i] = "verified") /\ other = "new")
OneShowPerIdentity == other # rule

\* No move goes into the new Season folder once it left the path the edit
\* names, and the op never commits with it there.
NothingIntoMovedFolder == ~intoMoved
CommittedInPlace == opState = "committed" => ~newMoved

\* ---- Witnesses (expected to fail) ----
NeverCommitted == opState # "committed"
NeverRolledBack == opState # "rolled_back"
NeverNameTaken == ~(opState = "needs_owner" /\ stopCode = "name_taken")
NeverMovedElsewhere == ~(opState = "needs_owner" /\ stopCode = "moved_elsewhere")
NeverUnconfirmed == ~(opState = "needs_owner" /\ stopCode = "write_unconfirmed")
NeverCleaned == cleanup # "trashed"
NeverTrashNotTaken == ~(cleanup \in {"none", "empty_once"} /\ old = "sent")
NeverKeptAtTheSecondLook == ~(cleanup = "kept" /\ omitted)
NeverOldIdentityFree == ~(opState = "committed" /\ other = "old")
NeverDestinationMoved == ~(opState = "needs_owner" /\ stopCode = "destination_moved")

=============================================================================
