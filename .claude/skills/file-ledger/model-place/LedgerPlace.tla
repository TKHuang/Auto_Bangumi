---------------------------- MODULE LedgerPlace ----------------------------
(* One PLACE op of the file ledger (U4): the official video V, another
   version S for .versions/ and a subtitle T, each moved by file ID into a
   shared folder and verified only from a read-back of that file.

   The cloud: a move is sent, then lands later (PikPak's batchMove answers
   at once and moves 1-2 s after); a move that lands on a taken name gets
   another name, "(1)" (auto_suffix). The owner may drop a file under a
   step's name at any time before the step's file lands, even between the
   executor's check of the folder and its move, and may move a file away
   before it is sent. The executor may crash after any action: the call it
   was about to make is lost, the database and the cloud stay.

   services/ledger_executor.py: Send is _check_name then _send (the step
   is marked sent and committed before the call), Read is the stat that
   opens every pass of _step, its verified branch is verify_step with
   _bind_member, Stop is _stop, Commit is _commit with _project_torrent. *)
EXTENDS Naturals

CONSTANTS TRUST_ANY_NAME,   \* bug: verify a file read in the folder whatever its name
          DONE_AT_PLACED,   \* bug: mark the torrent done once the episode plays
          SUB_REQUIRED      \* bug: the subtitle is a required step

Files == {"V", "S", "T"}
Pos == [f \in Files |-> IF f = "S" THEN 1 ELSE IF f = "V" THEN 2 ELSE 3]
Req == IF SUB_REQUIRED THEN Files ELSE {"V", "S"}

VARIABLES loc, nm, inflight, calling, occupied, step, op, slot, done

vars == <<loc, nm, inflight, calling, occupied, step, op, slot, done>>

Init ==
  /\ loc = [f \in Files |-> "src"]
  /\ nm = [f \in Files |-> "ok"]
  /\ inflight = [f \in Files |-> FALSE]
  /\ calling = [f \in Files |-> FALSE]
  /\ occupied = [f \in Files |-> FALSE]
  /\ step = [f \in Files |-> "pending"]
  /\ op = "running"
  /\ slot = FALSE
  /\ done = FALSE

Open(f) == step[f] \in {"pending", "sent"}
\* The executor works on the first open step of the plan's order.
Cur(f) == Open(f) /\ \A g \in Files : Open(g) => Pos[f] <= Pos[g]
Live == op \in {"running", "placed"}

Stop(f) ==
  /\ step' = [step EXCEPT ![f] = "failed"]
  /\ op' = IF f \in Req THEN "needs_owner" ELSE op
  /\ UNCHANGED <<slot, done>>

\* _check_name lists the folder in full; a taken name stops the step.
\* Otherwise the step is marked sent (committed), then the move is called.
\* A pass that finds the file still where it was sends it again.
Send(f) ==
  /\ Live /\ Cur(f) /\ loc[f] = "src" /\ ~calling[f]
  /\ IF occupied[f]
       THEN /\ Stop(f) /\ UNCHANGED <<loc, nm, inflight, calling, occupied>>
       ELSE /\ step' = [step EXCEPT ![f] = "sent"]
            /\ calling' = [calling EXCEPT ![f] = TRUE]
            /\ UNCHANGED <<loc, nm, inflight, occupied, op, slot, done>>

Call(f) ==
  /\ calling[f]
  /\ inflight' = [inflight EXCEPT ![f] = TRUE]
  /\ calling' = [calling EXCEPT ![f] = FALSE]
  /\ UNCHANGED <<loc, nm, occupied, step, op, slot, done>>

\* PikPak lands the move later; a taken name gives "(1)".
Land(f) ==
  /\ inflight[f] /\ loc[f] = "src"
  /\ loc' = [loc EXCEPT ![f] = "dst"]
  /\ nm' = [nm EXCEPT ![f] = IF occupied[f] THEN "bad" ELSE "ok"]
  /\ inflight' = [inflight EXCEPT ![f] = FALSE]
  /\ UNCHANGED <<calling, occupied, step, op, slot, done>>

\* stat of the step's own file: verified only at the target under its name.
Read(f) ==
  /\ Live /\ Cur(f) /\ ~calling[f] /\ loc[f] \in {"dst", "other"}
  /\ IF loc[f] = "dst" /\ (nm[f] = "ok" \/ TRUST_ANY_NAME)
       THEN /\ step' = [step EXCEPT ![f] = "verified"]
            /\ slot' = (slot \/ f = "V")
            /\ op' = IF f = "V" /\ op = "running" THEN "placed" ELSE op
            /\ done' = (done \/ (DONE_AT_PLACED /\ f = "V"))
       ELSE Stop(f)
  /\ UNCHANGED <<loc, nm, inflight, calling, occupied>>

Commit ==
  /\ Live
  /\ \A f \in Files : ~Open(f)
  /\ \A f \in Req : step[f] = "verified"
  /\ op' = "committed" /\ done' = TRUE
  /\ UNCHANGED <<loc, nm, inflight, calling, occupied, step, slot>>

Drop(f) ==
  /\ ~occupied[f] /\ loc[f] # "dst"
  /\ occupied' = [occupied EXCEPT ![f] = TRUE]
  /\ UNCHANGED <<loc, nm, inflight, calling, step, op, slot, done>>

Steal(f) ==
  /\ loc[f] = "src" /\ ~inflight[f] /\ ~calling[f]
  /\ loc' = [loc EXCEPT ![f] = "other"]
  /\ UNCHANGED <<nm, inflight, calling, occupied, step, op, slot, done>>

Crash ==
  /\ \E f \in Files : calling[f]
  /\ calling' = [f \in Files |-> FALSE]
  /\ UNCHANGED <<loc, nm, inflight, occupied, step, op, slot, done>>

Next ==
  \/ \E f \in Files : Send(f) \/ Call(f) \/ Land(f) \/ Read(f) \/ Drop(f) \/ Steal(f)
  \/ Commit
  \/ Crash

Spec == Init /\ [][Next]_vars

\* A verified step's file is in the target folder under the step's name (#3).
VerifiedIsThere == \A f \in Files : step[f] = "verified" => loc[f] = "dst" /\ nm[f] = "ok"
\* #12: the op is committed only once every required video is verified.
CommittedHasEveryVideo == op = "committed" => \A f \in {"V", "S"} : step[f] = "verified"
\* #12: the torrent is done only from a committed op.
DoneOnlyCommitted == done => op = "committed"
\* The slot plays only a verified official video.
SlotPlaysVerified == slot => step["V"] = "verified"
\* #13: only a video's step stops the op for the owner.
OnlyVideosStopTheOp == op = "needs_owner" => \E f \in {"V", "S"} : step[f] = "failed"

NeverCommitted == op # "committed"
NeverNeedsOwner == op # "needs_owner"
NeverCommittedWithoutSubtitle == ~(op = "committed" /\ step["T"] = "failed")
NeverSuffixed == \A f \in Files : nm[f] = "ok"
=============================================================================
