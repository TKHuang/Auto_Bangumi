---------------------------- MODULE LedgerPlace ----------------------------
(* One PLACE op of the file ledger (U4): the official video V, another
   version S for .versions/ and a subtitle T, each moved by file ID into a
   shared folder and verified only from a read-back of that file.

   The cloud: a move is sent, then lands later (PikPak's batchMove answers
   at once and moves 1-2 s after), by file ID wherever the file is then, in
   no promised order; a move that lands on a taken name gets another name,
   "(1)" (auto_suffix). The owner may drop a file under a step's name at any
   time before the step's file lands, even between the executor's check of
   the folder and its move, and may move a file away while no move of it is
   in flight. The executor may crash after any action: the call it was
   about to make is lost, the database and the cloud stay.

   The executor keeps one write per file open (Writes.open) from before
   the call until a read shows it landed: while it is open it sends nothing
   of the file and judges nothing; a write that does not land stops the op
   for the owner (Unconfirmed, write_unconfirmed). One target per file
   cannot show what a late write breaks (LedgerSwap's prepare and place
   can); this model checks that the rule leaves PLACE safe and live.

   SHELVE_ONLY is the owner's shelve (Item 25, plan_shelve, and the shelves
   a legacy-fill runs after it committed): a PLACE of one other version S
   into .versions/, with no official video and no subtitle; the slot never
   changes.

   Discard is the owner's answer to a PLACE stopped before its video was
   official (Item 27, LedgerOps.discard): the op rolls back and one REJECT
   trashes its files; the file that holds the name is never touched. NO_DISCARD is the code
   before Item 27, which offered only a retry, and a retry stops on the
   same taken name.

   Adopt is the step after a discard (Item 31, services/name_holder.py):
   the file that held V's name (occupied["V"], the stop's name_taken) is
   taken as the episode's official video, only once a read of it by its ID
   shows it still there (LoseHolder: the owner trashes, deletes, moves or
   renames it at any time). The download V never plays for it. ADOPT_UNREAD
   is a strawman that takes the stop's file without that read.

   Before the op, the tidy reads the rule (title, season, offset) and then
   the cloud, out of the queue, and the owner may edit the rule meanwhile
   (EditRule; while the op is unfinished the edit is refused op_in_flight).
   Open is the one turn that reads the rule again, makes the episode's slot
   under its name and opens the PLACE (TidyService.tidy); STALE_RULE is the
   code before, which made the slot by the rule it had read.

   The owner may move or rename the Season folder, files and all, once the
   op is open (MoveDst). A tidy's PLACE reads the folder's path before a file
   goes in and again before it counts the file there (_off_its_place), since
   the move may land after the folder moved: the op stops destination_moved.
   DEST_UNREAD is the code before. The owner's shelve has no such path: it
   puts S beside the official video, wherever that folder is. A path that
   cannot be read waits and is not modelled.

   services/ledger_executor.py: Send is _check_name then _send (the step
   is marked sent with its write open, committed before the call), Read is
   the stat that opens every pass of _step with _open_write, its verified
   branch is verify_step with _bind_member, Stop is _stop, Unconfirmed is
   _unlanded, Commit is _commit with _project_torrent. Writes is in
   domain/stop_record.py. *)
EXTENDS Naturals

CONSTANTS TRUST_ANY_NAME,   \* bug: verify a file read in the folder whatever its name
          DONE_AT_PLACED,   \* bug: mark the torrent done once the episode plays
          SUB_REQUIRED,     \* bug: the subtitle is a required step
          SHELVE_ONLY,      \* the op holds S alone (the owner's shelve)
          NO_DISCARD,       \* before Item 27: a stopped PLACE offers only a retry
          ADOPT_UNREAD,     \* bug: take the file that held the name without reading it back
          DEST_UNREAD,      \* bug: a file goes into, and counts in, a Season folder that left its path
          STALE_RULE        \* bug: the slot and the op take the rule as the tidy first read it

Files == IF SHELVE_ONLY THEN {"S"} ELSE {"V", "S", "T"}
Videos == {"V", "S"} \cap Files
Pos == [f \in Files |-> IF f = "S" THEN 1 ELSE IF f = "V" THEN 2 ELSE 3]
Req == IF SUB_REQUIRED THEN Files ELSE Videos

VARIABLES loc, nm, inflight, calling, open, occupied, step, op, slot, done,
          nameStop, \* V's step stopped on a name another file held (name_taken)
          gone,     \* the owner took that file away since
          kept,     \* the ledger took that file as the official video
          keptLive, \* it was there when the ledger took it
          rule,     \* the rule as the owner last saved it (1, then 2)
          read,     \* the rule as the tidy read it
          named,    \* the rule the slot and the op were made by, 0 before
          away,     \* the owner moved the Season folder out of its path
          astray    \* a file was sent into, or counted in, the folder while away

tidy == <<rule, read, named>>
place == <<away, astray>>
vars == <<loc, nm, inflight, calling, open, occupied, step, op, slot, done, nameStop, gone, kept, keptLive,
          rule, read, named, away, astray>>
held == <<nameStop, gone, kept, keptLive, rule, read, named, away, astray>>

Init ==
  /\ loc = [f \in Files |-> "src"]
  /\ nm = [f \in Files |-> "ok"]
  /\ inflight = [f \in Files |-> 0]
  /\ calling = [f \in Files |-> FALSE]
  /\ open = [f \in Files |-> FALSE]
  /\ occupied = [f \in Files |-> FALSE]
  /\ step = [f \in Files |-> "pending"]
  /\ op = "reading"
  /\ slot = FALSE
  /\ done = FALSE
  /\ nameStop = FALSE
  /\ gone = FALSE
  /\ kept = FALSE
  /\ keptLive = FALSE
  /\ rule = 1 /\ read = 1 /\ named = 0
  /\ away = FALSE /\ astray = FALSE

EditRule ==
  /\ op = "reading" /\ rule = 1
  /\ rule' = 2
  /\ UNCHANGED <<loc, nm, inflight, calling, open, occupied, step, op, slot, done, nameStop, gone, kept, keptLive,
                 read, named>>
  /\ UNCHANGED place

\* The next pass starts over from the rule as it is.
ReadAgain ==
  /\ op = "reading" /\ read # rule
  /\ read' = rule
  /\ UNCHANGED <<loc, nm, inflight, calling, open, occupied, step, op, slot, done, nameStop, gone, kept, keptLive,
                 rule, named>>
  /\ UNCHANGED place

OpenOp ==
  /\ op = "reading"
  /\ STALE_RULE \/ read = rule
  /\ op' = "running" /\ named' = read
  /\ UNCHANGED <<loc, nm, inflight, calling, open, occupied, step, slot, done, nameStop, gone, kept, keptLive,
                 rule, read>>
  /\ UNCHANGED place

Open(f) == step[f] \in {"pending", "sent"}
\* The executor works on the first open step of the plan's order.
Cur(f) == Open(f) /\ \A g \in Files : Open(g) => Pos[f] <= Pos[g]
Live == op \in {"running", "placed"}

Stop(f) ==
  /\ step' = [step EXCEPT ![f] = "failed"]
  /\ op' = IF f \in Req THEN "needs_owner" ELSE op
  /\ UNCHANGED <<slot, done>>

\* _check_name lists the folder in full; a taken name stops the step.
\* Otherwise the step is marked sent with its write open (committed), then
\* the move is called; never while a write of the file is open.
Send(f) ==
  /\ Live /\ Cur(f) /\ loc[f] = "src" /\ ~calling[f] /\ ~open[f]
  /\ IF occupied[f]
       THEN /\ Stop(f) /\ UNCHANGED <<loc, nm, inflight, calling, open, occupied>>
            /\ nameStop' = (nameStop \/ f = "V")
            /\ UNCHANGED <<gone, kept, keptLive>> /\ UNCHANGED tidy /\ UNCHANGED place
       ELSE IF away /\ ~DEST_UNREAD
       THEN /\ Stop(f) /\ UNCHANGED <<loc, nm, inflight, calling, open, occupied>>
            /\ UNCHANGED held
       ELSE /\ step' = [step EXCEPT ![f] = "sent"]
            /\ calling' = [calling EXCEPT ![f] = TRUE]
            /\ open' = [open EXCEPT ![f] = TRUE]
            /\ astray' = (astray \/ away)
            /\ UNCHANGED <<loc, nm, inflight, occupied, op, slot, done>>
            /\ UNCHANGED <<nameStop, gone, kept, keptLive, away>> /\ UNCHANGED tidy

Call(f) ==
  /\ calling[f]
  /\ inflight' = [inflight EXCEPT ![f] = @ + 1]
  /\ calling' = [calling EXCEPT ![f] = FALSE]
  /\ UNCHANGED <<loc, nm, open, occupied, step, op, slot, done>>
  /\ UNCHANGED held

\* PikPak lands the move later, by file ID wherever the file is; a taken
\* name gives "(1)".
Land(f) ==
  /\ inflight[f] > 0
  /\ IF loc[f] = "dst"
       THEN UNCHANGED <<loc, nm>>
       ELSE /\ loc' = [loc EXCEPT ![f] = "dst"]
            /\ nm' = [nm EXCEPT ![f] = IF occupied[f] THEN "bad" ELSE "ok"]
  /\ inflight' = [inflight EXCEPT ![f] = @ - 1]
  /\ UNCHANGED <<calling, open, occupied, step, op, slot, done>>
  /\ UNCHANGED held

\* stat of the step's own file: verified only at the target under its name,
\* and only while the Season folder still is at its path;
\* while its write is open, only a read of it landed is judged.
Read(f) ==
  /\ Live /\ Cur(f) /\ ~calling[f] /\ loc[f] \in {"dst", "other"}
  /\ ~open[f] \/ loc[f] = "dst"
  /\ open' = [open EXCEPT ![f] = FALSE]
  /\ IF loc[f] = "dst" /\ (nm[f] = "ok" \/ TRUST_ANY_NAME) /\ (~away \/ DEST_UNREAD)
       THEN /\ step' = [step EXCEPT ![f] = "verified"]
            /\ slot' = (slot \/ f = "V")
            /\ op' = IF f = "V" /\ op = "running" THEN "placed" ELSE op
            /\ done' = (done \/ (DONE_AT_PLACED /\ f = "V"))
            /\ astray' = (astray \/ away)
       ELSE Stop(f) /\ UNCHANGED astray
  /\ UNCHANGED <<loc, nm, inflight, calling, occupied>>
  /\ UNCHANGED <<nameStop, gone, kept, keptLive, away>> /\ UNCHANGED tidy

\* _unlanded: the step's open write has not landed after the passes the
\* code allows (any bound); the op stops for the owner, the step sent.
Unconfirmed(f) ==
  /\ Live /\ Cur(f) /\ ~calling[f] /\ open[f] /\ loc[f] # "dst"
  /\ op' = "needs_owner"
  /\ UNCHANGED <<loc, nm, inflight, calling, open, occupied, step, slot, done>>
  /\ UNCHANGED held

Commit ==
  /\ Live
  /\ \A f \in Files : ~Open(f)
  /\ \A f \in Req : step[f] = "verified"
  /\ op' = "committed" /\ done' = TRUE
  /\ UNCHANGED <<loc, nm, inflight, calling, open, occupied, step, slot>>
  /\ UNCHANGED held

Drop(f) ==
  /\ ~occupied[f] /\ loc[f] # "dst"
  /\ occupied' = [occupied EXCEPT ![f] = TRUE]
  /\ UNCHANGED <<loc, nm, inflight, calling, open, step, op, slot, done>>
  /\ UNCHANGED held

\* The owner moves or renames the Season folder, files and all.
MoveDst ==
  /\ ~SHELVE_ONLY /\ Live /\ ~away
  /\ away' = TRUE
  /\ UNCHANGED <<loc, nm, inflight, calling, open, occupied, step, op, slot, done, nameStop, gone, kept, keptLive,
                 astray>>
  /\ UNCHANGED tidy

Steal(f) ==
  /\ loc[f] = "src" /\ inflight[f] = 0 /\ ~calling[f]
  /\ loc' = [loc EXCEPT ![f] = "other"]
  /\ UNCHANGED <<nm, inflight, calling, open, occupied, step, op, slot, done>>
  /\ UNCHANGED held

Crash ==
  /\ \E f \in Files : calling[f]
  /\ calling' = [f \in Files |-> FALSE]
  /\ UNCHANGED <<loc, nm, inflight, open, occupied, step, op, slot, done>>
  /\ UNCHANGED held

\* LedgerOps.discard: the op stopped for the owner before its video played,
\* with no write that may still land (writes_may_land); its files the
\* ledger still holds go back to the inbox (a compensating step undoes each
\* step, a verified one too) and then to the trash. A file the owner put
\* under a step's name (occupied) is never touched.
Discard ==
  /\ ~NO_DISCARD
  /\ op = "needs_owner" /\ ~slot
  /\ \A f \in Files : ~open[f] /\ inflight[f] = 0 /\ ~calling[f]
  /\ loc' = [f \in Files |-> IF loc[f] \in {"src", "dst"} THEN "trash" ELSE loc[f]]
  /\ step' = [f \in Files |-> IF loc[f] \in {"src", "dst"} THEN "undone" ELSE step[f]]
  /\ op' = "discarded"
  /\ UNCHANGED <<nm, inflight, calling, open, occupied, slot, done>>
  /\ UNCHANGED held

\* The owner trashes, deletes, moves or renames the file under V's name.
LoseHolder ==
  /\ "V" \in Files /\ occupied["V"] /\ ~gone
  /\ gone' = TRUE
  /\ UNCHANGED <<loc, nm, inflight, calling, open, occupied, step, op, slot, done, nameStop, kept, keptLive>>
  /\ UNCHANGED tidy /\ UNCHANGED place

\* NameHolders.adopt after the discard's REJECT committed, or the tick's
\* run_once for a discard from before: the stop's file is the slot's
\* official video once its stat shows it live in the Season folder under
\* the name the stop read (a read that shows it gone is noted, and the
\* file is never taken). Only for an episode with no official video.
Adopt ==
  /\ op = "discarded" /\ nameStop /\ ~slot /\ ~kept
  /\ ADOPT_UNREAD \/ ~gone
  /\ kept' = TRUE
  /\ keptLive' = ~gone
  /\ UNCHANGED <<loc, nm, inflight, calling, open, occupied, step, op, slot, done, nameStop, gone>>
  /\ UNCHANGED tidy /\ UNCHANGED place

Next ==
  \/ EditRule \/ ReadAgain \/ OpenOp \/ MoveDst
  \/ \E f \in Files : Send(f) \/ Call(f) \/ Land(f) \/ Read(f) \/ Unconfirmed(f) \/ Drop(f) \/ Steal(f)
  \/ Commit
  \/ Crash
  \/ Discard
  \/ LoseHolder
  \/ Adopt

Spec == Init /\ [][Next]_vars

\* A verified step's file is in the target folder under the step's name (#3).
VerifiedIsThere == \A f \in Files : step[f] = "verified" => loc[f] = "dst" /\ nm[f] = "ok"
\* #12: the op is committed only once every required video is verified.
CommittedHasEveryVideo == op = "committed" => \A f \in Videos : step[f] = "verified"
\* #12: the torrent is done only from a committed op.
DoneOnlyCommitted == done => op = "committed"
\* The slot plays only a verified official video.
SlotPlaysVerified == slot => "V" \in Files /\ step["V"] = "verified"
\* The owner's shelve never changes what the episode plays.
ShelveKeepsTheSlot == SHELVE_ONLY => ~slot
\* #13: only a video's step stops the op for the owner, or a write of any
\* file that may still land (its step still sent).
OnlyVideosStopTheOp == op = "needs_owner" => \/ \E f \in Videos : step[f] = "failed"
                                            \/ \E f \in Files : open[f] /\ step[f] = "sent"
\* At most one write of a file is in flight or under way.
OneWriteInFlight == \A f \in Files : inflight[f] + (IF calling[f] THEN 1 ELSE 0) <= 1

\* Item 27: a PLACE whose video stopped on a name another file holds, with
\* nothing of it landed, always has an exit that ends it; a retry would
\* only stop on the same name.
NameTakenHasExit ==
  (op = "needs_owner" /\ \E f \in Videos : step[f] = "failed" /\ occupied[f] /\ loc[f] = "src")
    => ENABLED Discard
\* A discarded op never made its video play or its torrent done.
DiscardedNeverPlays == op = "discarded" => ~slot /\ ~done

\* Item 31: the ledger takes the file that held the name only after the
\* owner's discard, and only as it was there when read; the download never
\* plays for it.
KeptIsTheHolder == kept => keptLive
KeptAfterDiscard == kept => op = "discarded" /\ nameStop /\ ~slot /\ ~done
\* After a discard on a taken name, a file still under the name can always
\* be taken: the episode is not left with no official video for good.
KeptHolderHasExit == (op = "discarded" /\ nameStop /\ ~gone /\ ~kept) => ENABLED Adopt

\* The owner never sees an episode named or keyed by a rule they had changed
\* before the tidy opened its op.
NamedByTheRuleAsItIs == named # 0 => named = rule
\* Nor a video taken for official in a folder they moved out of the library's
\* path: no file is sent into it, and none that landed there counts.
NothingCountsInAMovedFolder == ~astray

NeverEdited == ~(rule = 2 /\ named = 2)
NeverLandedInAMovedFolder ==
  ~(away /\ op = "needs_owner" /\ "V" \in Files /\ step["V"] = "failed" /\ loc["V"] = "dst" /\ nm["V"] = "ok")
NeverCommitted == op # "committed"
NeverKept == ~kept
NeverNeedsOwner == op # "needs_owner"
NeverCommittedWithoutSubtitle == ~(op = "committed" /\ "T" \in Files /\ step["T"] = "failed")
NeverSuffixed == \A f \in Files : nm[f] = "ok"
NeverDiscarded == op # "discarded"
NeverWaitsForLanding == ~(op = "needs_owner" /\ \E f \in Files : open[f] /\ step[f] = "sent")
=============================================================================
