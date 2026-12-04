----------------------------- MODULE LedgerSwap -----------------------------
(* One owner decision on an episode slot (U5a): REPLACE (a new release from
   the inbox), SWITCH (a version from .versions/) or REJECT (a release to the
   trash), as services/ledger_ops.py opens it and LedgerExecutor runs it.

   REPLACE and SWITCH: prepare the new video into ops/<op>/prepared/, set the
   old official video aside into ops/<op>/recovery/ (never the trash), place
   the new one under the official name, then shelve the old one into
   .versions/ (decision 1: kept, never trashed). When the new video cannot
   go in (the name is taken, or the owner moved it away) and nothing is in
   flight, the op compensates: the old video goes back from recovery/
   (rolled_back); if that is blocked too, it stays in recovery/ for the
   owner (needs_owner). REJECT trashes the release; its torrent is never
   marked renamed (#14).

   The page sent the slot version it showed; a slot changed since is a
   conflict and nothing runs (stale-view).

   The cloud: a move is sent, then lands later; one that lands on a taken
   name gets "(1)". The drive may also refuse a call outright (HTTP 403):
   nothing lands, and once the file still reads where it was and the drive
   refused every write of the step so far (every_write_refused, kept in the
   step's detail across passes, taken off before each write is sent and put
   back only on a refusal), the step gives up (write_refused): the official
   move rolls the op back, any other step stops it for the owner. A write
   the drive accepted, never answered or a crash cut off may still land: no
   later refusal makes the op compensate while it may. After MaxRefusals
   refusals in a row such a step stops for the owner instead (Exit,
   writes_may_land), who may retry it but never roll it back (OwnerRollback)
   while a write of the official move may land. The op never stays running
   with nothing left to send. The owner may save another video under the official
   name at any time, and may move the new video away before it lands. The
   executor may crash after any action: the call it was about to make is
   lost, the database (the step marked sent) and the cloud stay; a rerun
   reads each file by its ID (stat) and resends a move that never landed.

   services/ledger_executor.py: Send is _check_name / _guard_official then
   _send (taking every_write_refused off), Refuse is _send's DriveError
   (putting it back when it was on), GiveUp is _settled then _stop, Exit is
   _settled after REFUSALS_FOR_OWNER refusals, OwnerRollback is
   LedgerExecutor.rollback (writes_may_land), Read is the stat that opens each pass of _step, the place branch
   is verify_step with _bind_member (the slot follows), Back is _compensate
   after _roll_back_after, the tail's Read is _commit with _project_torrent. *)
EXTENDS Naturals, FiniteSets

CONSTANTS TRASH_OLD,       \* bug: the old official video goes to the trash (before the ledger, #9)
          NO_COMPENSATE,   \* bug: a new video that cannot go in leaves the episode empty
          IGNORE_SHOWN,    \* bug: a decision from a stale page runs anyway
          DONE_ON_REJECT,  \* bug: a rejected release's torrent is marked renamed
          REFUSED_WAITS,   \* bug: a required step the drive refused waits, running, for ever
          FORGETS_LANDING, \* bug: a later pass forgets an earlier write of the step may still land
          UNPROVEN_WAITS,  \* bug: a step whose earlier write may land waits on refusals for ever
          BLIND_ROLLBACK   \* bug: the owner rolls back while the official move may still land

Files == {"Old", "New", "Stranger"}
Ours == {"Old", "New"}
Kinds == {"replace", "switch", "reject"}
Terminal == {"committed", "rolled_back", "needs_owner", "conflict", "stranded"}
\* REFUSALS_FOR_OWNER in the code (4); any bound shows the exit.
MaxRefusals == 2

\* allRefused: the steps whose every write so far the drive refused
\* (every_write_refused in the step's detail); clean: the file's call being
\* made was sent with it on. refusals: refusals in a row of the current
\* step; mayLand: the op stopped for the owner while a write of the step
\* that stopped may still land (writes_may_land); stoppedAt: that step.
VARIABLES kind, loc, nm, inflight, calling, pc, st, slot, done, version, stale, refused, allRefused, clean,
          refusals, mayLand, stoppedAt

vars == <<kind, loc, nm, inflight, calling, pc, st, slot, done, version, stale, refused, allRefused, clean,
          refusals, mayLand, stoppedAt>>

NewFrom == IF kind = "switch" THEN "shelf" ELSE "inbox"
OldShelf == IF TRASH_OLD THEN "trash" ELSE "shelf"

F(s) == IF s \in {"prepare", "place", "trash"} THEN "New" ELSE "Old"
Src(s) == CASE s = "prepare" -> NewFrom
            [] s = "aside" -> "season"
            [] s = "place" -> "prepared"
            [] s = "tail" -> "recovery"
            [] s = "back" -> "recovery"
            [] s = "trash" -> "inbox"
Dst(s) == CASE s = "prepare" -> "prepared"
            [] s = "aside" -> "recovery"
            [] s = "place" -> "season"
            [] s = "tail" -> OldShelf
            [] s = "back" -> "season"
            [] s = "trash" -> "trash"
Steps == {"prepare", "aside", "place", "tail", "back", "trash"}

\* Some file holds the official name in the Season folder.
NameHeld == \E f \in Files : loc[f] = "season" /\ nm[f] = "ok"
StrangerHolds == loc["Stranger"] = "season"

Init ==
  /\ kind \in Kinds
  /\ loc = [f \in Files |-> CASE f = "Old" -> "season"
                              [] f = "New" -> IF kind = "switch" THEN "shelf" ELSE "inbox"
                              [] OTHER -> "elsewhere"]
  /\ nm = [f \in Files |-> "ok"]
  /\ inflight = [f \in Files |-> "none"]
  /\ calling = [f \in Files |-> "none"]
  /\ pc = "open"
  /\ st = "todo"
  /\ slot = "Old"
  /\ done = FALSE
  /\ version = 0
  /\ stale = FALSE
  /\ refused = "none"
  /\ allRefused = Steps
  /\ clean = [f \in Files |-> FALSE]
  /\ refusals = 0
  /\ mayLand = FALSE
  /\ stoppedAt = "none"

First == IF kind = "reject" THEN "trash" ELSE "prepare"

\* ledger_ops: the decision names the version its page showed (0).
Decide ==
  /\ pc = "open"
  /\ IF version = 0 \/ IGNORE_SHOWN
       THEN /\ pc' = First /\ st' = "todo" /\ stale' = (version # 0)
       ELSE /\ pc' = "conflict" /\ UNCHANGED <<st, stale>>
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, slot, done, version, refused, allRefused, clean, refusals,
                 mayLand>>

\* Another change of the slot (a refresh, another tab) before the decision.
Interfere ==
  /\ pc = "open" /\ version = 0
  /\ version' = 1
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, pc, st, slot, done, stale, refused, allRefused, clean,
                 refusals, mayLand>>

Go(s) == pc' = s /\ st' = "todo"
\* _stop: writes_may_land when a write of the step the drive did not refuse
\* has not put its file where it was going (Writes.may_land_beyond).
Stop == pc' = "needs_owner" /\ UNCHANGED st
        /\ mayLand' = (st = "sent" /\ pc \notin allRefused /\ loc[F(pc)] # Dst(pc))
\* _roll_back_after: a new video that cannot go in, by what the executor
\* knows (never what is in flight): its official move never sent, every
\* write of it refused, or the file lost; the old video comes back from
\* recovery/. Any other stop of the official move waits for the owner.
CannotPlace == IF NO_COMPENSATE THEN Stop ELSE Go("back") /\ UNCHANGED mayLand

\* _check_name / _guard_official, then the step is marked sent (committed)
\* and the move is called. A sent step whose file is still at its source is
\* sent again by a later pass.
Send(s) ==
  /\ pc = s /\ loc[F(s)] = Src(s) /\ calling[F(s)] = "none" /\ refusals < MaxRefusals
  /\ IF s \in {"aside", "place", "back"} /\ StrangerHolds
       THEN /\ IF s = "place" /\ st = "todo" THEN CannotPlace ELSE Stop
            /\ UNCHANGED <<calling, allRefused, clean>>
       ELSE /\ st' = "sent"
            /\ calling' = [calling EXCEPT ![F(s)] = s]
            /\ allRefused' = allRefused \ {s}
            /\ clean' = [clean EXCEPT ![F(s)] = s \in allRefused]
            /\ UNCHANGED <<pc, mayLand>>
  /\ UNCHANGED <<kind, loc, nm, inflight, slot, done, version, stale, refused, refusals>>

Call(f) ==
  /\ calling[f] # "none"
  /\ inflight' = [inflight EXCEPT ![f] = calling[f]]
  /\ calling' = [calling EXCEPT ![f] = "none"]
  /\ refusals' = 0
  /\ UNCHANGED <<kind, loc, nm, pc, st, slot, done, version, stale, refused, allRefused, clean, mayLand>>

\* The drive refuses the call (HTTP 403): nothing is in flight, nothing lands;
\* every_write_refused goes back on when it was on as the call was sent.
Refuse(f) ==
  /\ calling[f] # "none"
  /\ refused' = calling[f]
  /\ calling' = [calling EXCEPT ![f] = "none"]
  /\ allRefused' = IF clean[f] THEN allRefused \cup {calling[f]} ELSE allRefused
  /\ clean' = [clean EXCEPT ![f] = FALSE]
  /\ refusals' = IF refusals < MaxRefusals THEN refusals + 1 ELSE refusals
  /\ UNCHANGED <<kind, loc, nm, inflight, pc, st, slot, done, version, stale, mayLand>>

\* _refused_for_good: after the settle delays the file still reads at its
\* source and the drive refused every write of the step (it knows nothing
\* of what is in flight): the official move rolls back as when it was never
\* sent, any other step stops for the owner.
GiveUp(s) ==
  /\ pc = s /\ st = "sent" /\ refused = s
  /\ calling[F(s)] = "none" /\ loc[F(s)] = Src(s)
  /\ FORGETS_LANDING \/ s \in allRefused
  /\ IF REFUSED_WAITS THEN pc' = "stranded" /\ UNCHANGED <<st, mayLand>>
     ELSE IF s = "place" THEN CannotPlace ELSE Stop
  /\ refusals' = 0
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, slot, done, version, stale, refused, allRefused, clean>>

\* _settled after REFUSALS_FOR_OWNER refusals in a row of a step whose
\* earlier write may still land: it stops for the owner, never compensated.
Exit(s) ==
  /\ pc = s /\ st = "sent" /\ refused = s /\ refusals = MaxRefusals
  /\ calling[F(s)] = "none" /\ loc[F(s)] = Src(s)
  /\ s \notin allRefused
  /\ IF UNPROVEN_WAITS THEN pc' = "stranded" /\ UNCHANGED <<st, mayLand>> ELSE Stop
  /\ refusals' = 0
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, slot, done, version, stale, refused, allRefused, clean>>

\* LedgerExecutor.rollback of an op that stopped at its official move: the
\* old video comes back from recovery/; refused while a write of the
\* official move may still land (writes_may_land, a step sent).
OwnerRollback ==
  /\ pc = "needs_owner" /\ stoppedAt = "place" /\ kind # "reject"
  /\ slot = "Old" /\ loc["Old"] = "recovery"
  /\ \A f \in Files : calling[f] = "none"
  /\ BLIND_ROLLBACK \/ ~mayLand
  /\ Go("back") /\ refusals' = 0
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, slot, done, version, stale, refused, allRefused, clean, mayLand>>

\* PikPak lands the move later, in order: a move of a file no longer where
\* the call found it does nothing; a taken official name gives "(1)".
Land(f) ==
  /\ inflight[f] # "none"
  /\ LET s == inflight[f] IN
       IF loc[f] = Src(s)
         THEN /\ loc' = [loc EXCEPT ![f] = Dst(s)]
              /\ nm' = [nm EXCEPT ![f] = IF Dst(s) = "season" /\ NameHeld THEN "bad" ELSE "ok"]
         ELSE UNCHANGED <<loc, nm>>
  /\ inflight' = [inflight EXCEPT ![f] = "none"]
  /\ UNCHANGED <<kind, calling, pc, st, slot, done, version, stale, refused, allRefused, clean, refusals,
                 mayLand>>

\* stat of the step's own file: verified only at its target, under its name;
\* a file gone elsewhere (the owner moved it) is lost.
Read(s) ==
  /\ pc = s /\ calling[F(s)] = "none" /\ loc[F(s)] # Src(s)
  /\ st = "sent" \/ loc[F(s)] = "other"
  /\ IF loc[F(s)] = Dst(s) /\ nm[F(s)] = "ok"
       THEN /\ CASE s = "prepare" -> Go("aside") /\ UNCHANGED <<slot, done>>
                   [] s = "aside" -> Go("place") /\ UNCHANGED <<slot, done>>
                   [] s = "place" -> Go("tail") /\ slot' = "New" /\ UNCHANGED done
                   [] s = "tail" -> pc' = "committed" /\ done' = TRUE /\ UNCHANGED <<st, slot>>
                   [] s = "back" -> pc' = "rolled_back" /\ UNCHANGED <<st, slot, done>>
                   [] s = "trash" -> pc' = "committed" /\ done' = DONE_ON_REJECT /\ UNCHANGED <<st, slot>>
            /\ UNCHANGED mayLand
       ELSE /\ IF s = "place" /\ loc["New"] = "other" THEN CannotPlace ELSE Stop
            /\ UNCHANGED <<slot, done>>
  /\ refusals' = 0
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, version, stale, refused, allRefused, clean>>

\* The owner saves another video under the official name.
StrangerTakes ==
  /\ pc \notin Terminal /\ loc["Stranger"] = "elsewhere" /\ ~NameHeld
  /\ loc' = [loc EXCEPT !["Stranger"] = "season"]
  /\ UNCHANGED <<kind, nm, inflight, calling, pc, st, slot, done, version, stale, refused, allRefused, clean,
                 refusals, mayLand>>

\* The owner moves the new video away before it is in the Season folder.
StealNew ==
  /\ pc \notin Terminal /\ loc["New"] \in {"inbox", "shelf", "prepared"}
  /\ inflight["New"] = "none" /\ calling["New"] = "none"
  /\ loc' = [loc EXCEPT !["New"] = "other"]
  /\ UNCHANGED <<kind, nm, inflight, calling, pc, st, slot, done, version, stale, refused, allRefused, clean,
                 refusals, mayLand>>

Crash ==
  /\ \E f \in Files : calling[f] # "none"
  /\ calling' = [f \in Files |-> "none"]
  /\ refusals' = 0
  /\ UNCHANGED <<kind, loc, nm, inflight, pc, st, slot, done, version, stale, refused, allRefused, clean, mayLand>>

Act ==
  \/ Decide \/ Interfere \/ StrangerTakes \/ StealNew \/ Crash \/ OwnerRollback
  \/ \E s \in Steps : Send(s) \/ Read(s) \/ GiveUp(s) \/ Exit(s)
  \/ \E f \in Ours : Call(f) \/ Land(f) \/ Refuse(f)

\* The step an op stopped at, for the owner's answer.
Next == Act /\ stoppedAt' = IF pc' = "needs_owner" /\ pc # "needs_owner" THEN pc ELSE stoppedAt

Spec == Init /\ [][Next]_vars

\* Decision 1 and #9: the old official video is never in the trash.
OldNeverTrashed == loc["Old"] # "trash"
\* The slot plays its file: the new one only once it is verified in place.
SlotPlaysVerified == slot = "New" => loc["New"] = "season" /\ nm["New"] = "ok"
\* An op that ended by itself leaves the slot's video under the official name.
EndsPlaying == pc \in {"committed", "rolled_back"} /\ kind # "reject"
                 => loc[slot] = "season" /\ nm[slot] = "ok"
\* The episode is left without its video only when another file holds the
\* name (the owner's) or the drive refused a move, and then the old one
\* waits in recovery/ for the owner.
NoSilentGap == pc = "needs_owner" /\ ~(\E f \in Ours : loc[f] = "season" /\ nm[f] = "ok")
                 => (StrangerHolds \/ refused # "none") /\ loc["Old"] \in {"recovery", "season"}
\* A step the drive refused never leaves the op running with nothing to send:
\* it rolls back or stops for the owner (/ledger/attention).
NoStrandedRefusal == pc # "stranded"
\* Committed REPLACE or SWITCH: the new video plays, the old one is on the shelf.
CommittedKeepsOld == pc = "committed" /\ kind # "reject" => slot = "New" /\ loc["Old"] = "shelf"
\* Never two videos under the official name.
OneOfficial == Cardinality({f \in Files : loc[f] = "season" /\ nm[f] = "ok"}) <= 1
\* No compensation while the new video's official move may still land: the
\* old video would come back under the name the new one then takes. A move
\* sent again after the new video already landed does nothing (Land: one
\* account's moves land in order), so only one that still finds it in
\* prepared/ counts.
NoRollbackWhileEarlierPlacePending == pc = "back" => ~(inflight["New"] = "place" /\ loc["New"] = Src("place"))
\* stale-view: a decision from a page that showed another version never runs.
NoStaleAct == ~stale
\* #14: a rejected release's torrent is never marked renamed.
RejectNeverDone == kind = "reject" => ~done

NeverCommitted == ~(pc = "committed" /\ kind # "reject")
NeverRejected == ~(pc = "committed" /\ kind = "reject")
NeverRolledBack == pc # "rolled_back"
NeverNeedsOwner == pc # "needs_owner"
NeverConflict == pc # "conflict"
NeverWaitsForLanding == ~(pc = "needs_owner" /\ mayLand)
NeverOwnerRollsBack == ~(pc = "back" /\ stoppedAt = "place")
=============================================================================
