----------------------------- MODULE LedgerSwap -----------------------------
(* One owner decision on an episode slot (U5a): REPLACE (a new release from
   the inbox), SWITCH (a version from .versions/) or REJECT (a release to the
   trash), as services/ledger_ops.py opens it and LedgerExecutor runs it; and
   the take-back of the release a REJECT trashed, with the inbox cleanup.

   REPLACE and SWITCH: prepare the new video into ops/<op>/prepared/, set the
   old official video aside into ops/<op>/recovery/ (never the trash), place
   the new one under the official name, then shelve the old one into
   .versions/ (decision 1: kept, never trashed). When the new video cannot
   go in (the name is taken, the drive refused its move, or the owner moved
   it away) and no write of it may land, the op compensates: the new video
   goes back where the op found it (unplace), then the old one from
   recovery/ (back): rolled_back; if that is blocked too, the old video
   stays in recovery/ for the owner (needs_owner). REJECT trashes the
   release; its torrent is never marked renamed (#14).

   TAKE BACK untrashes the rejected release into the inbox folder it left
   (folder). That folder is empty once the release is trashed: the cleanup
   (InboxService.clean_inbox_folders) keeps it while the release can still
   be taken back (LedgerRepository.keeps_a_rejection). A build before that
   kept-folder rule may have trashed it ("cleaned_before"): the page then
   offers no take-back and LedgerOps refuses it (InventoryNote.folder_gone). The
   owner may trash that folder, and restore it, at any time, which the page
   does not know: the executor reads it before the untrash and stops for the
   owner (download_folder_gone). A file untrashed into a trashed folder
   still reads trashed.

   GIVE A REJECT UP: a reject the drive does not carry out holds the release
   and its episode, so the owner may always end it, also while its trash may
   still land (LedgerExecutor.give_up): "kept". Nothing more is sent for the
   file, it is theirs, the version stays rejected, and the answer says when the
   trash may still land. Nothing is taken back then. What the answer names and
   where the file is listed: test_one_ownership.py.

   The page sent the slot version it showed; a slot changed since is a
   conflict and nothing runs (stale-view).

   The cloud (u2-pikpak-contract.md): a write the drive accepts lands later,
   by file ID, wherever the file is then, in any order with any other write:
   nothing here assumes PikPak lands one account's writes in order, merges a
   write sent twice, or drops one whose file left the folder it was sent
   from. A write onto a taken official name gets "(1)". The drive may refuse
   a call outright (HTTP 403): nothing lands. A call goes on the wire once;
   it may never leave (WriteNotSent) or be answered 401 (WriteUnauthorized):
   nothing lands. A crash may cut a call off after the step was marked
   sent: it may never reach the drive. The owner may save another video
   under the official name at any time, may move the new video away while
   no write of it is in flight, and, once the op stopped for them with a
   write of the new video open, may put it where that write goes
   (OwnerMimicsLanding). inflight counts, per file and step, the writes the
   drive accepted that have not landed.

   The executor keeps one write per file open (open: Writes.open), recorded
   before the call and closed only by a refusal, a write that never left,
   or a read that shows it landed while that read is proof (proof: the
   write is not unproven); while it is open nothing of the file is sent,
   judged or compensated. A write that does not land stops the op for the
   owner (Unconfirmed, write_unconfirmed), who may retry (read again) but
   never roll it back, and takes the read's proof away: from then on a read
   where the write goes may be the owner's own move. Not modelled: a read
   that catches the file astray (_strays) and a step from before writes went
   out once take the proof away too; the file gone for good closes any.

   The database may drop the write that records a step (LoseRecord: an
   UPDATE that changes no row and raises nothing): the file is where the
   step puts it and its row still names the place before (recorded). The
   turn is rolled back and the op stops for the owner with the step still
   sent (_write_lost, ledger_write_lost); a retry reads the file and records
   it. Not modelled: a lost write that marks a step sent, failed or open
   again; nothing is sent after one either.

   services/ledger_executor.py: Send is _check_name / _guard_official then
   _send (open set, every_write_refused taken off), Call the drive taking
   it, Refuse and Unsent _send's DriveError and WriteNotSent or
   WriteUnauthorized (_close), Read the stat that opens each pass of _step
   with _open_write (_spent), GiveUp
   _stop after a refusal, Unconfirmed _unlanded after PASSES_FOR_OWNER,
   OwnerRetry LedgerExecutor.retry, OwnerRollback LedgerExecutor.rollback
   (owner_refusals; Writes and writes_may_land are in domain/stop_record.py),
   the place branch verify_step with _bind_member, unplace
   and back _compensate after _roll_back_after (their order:
   KindRules.compensations in domain/op_kinds.py), the tail's Read _commit with
   _project_torrent, LoseRecord verify_step or _bind_member raising
   LedgerWriteLost. TakeBack is LedgerOps.take_back (plan_untrash), Cleanup
   the tick's clean_inbox_folders. *)
EXTENDS Naturals, FiniteSets

CONSTANTS TRASH_OLD,          \* bug: the old official video goes to the trash (before the ledger, #9)
          NO_COMPENSATE,      \* bug: a new video that cannot go in leaves the episode empty
          IGNORE_SHOWN,       \* bug: a decision from a stale page runs anyway
          DONE_ON_REJECT,     \* bug: a rejected release's torrent is marked renamed
          REFUSED_WAITS,      \* bug: a required step the drive refused waits, running, for ever
          RESENDS_WHILE_OPEN, \* bug: a write is sent again while an earlier one may still land
          UNLANDED_WAITS,     \* bug: a write that never lands leaves the op running for ever
          BLIND_ROLLBACK,     \* bug: the owner rolls back while the official move may still land
          PROVES_AFTER_STOP,  \* bug: a read where the write goes closes it after the op stopped for the owner
          TRANSPORT_RESENDS,  \* bug: the transport sends an answered write again, a failed resend closing it
          LOST_RECORD_GOES_ON, \* bug: a record the database did not keep is taken as saved (prod op 116)
          CLEANS_TAKEABLE,    \* bug: the cleanup trashes the folder of a rejection that can be taken back
          OFFERS_GONE_FOLDER, \* bug: a take-back is offered when its folder was already cleaned
          WAITS_ON_GONE_FOLDER, \* bug: a take-back whose folder is trashed waits, running, for ever
          GIVES_UP_BLIND,     \* bug: the owner gives a take-back up while its untrash may still land
          HOLDS_REJECT        \* bug: a stopped reject can only be tried again (1e85c133)

Files == {"Old", "New", "Stranger"}
Ours == {"Old", "New"}
Kinds == {"replace", "switch", "reject"}
Terminal == {"committed", "rolled_back", "taken_back", "given_up", "kept", "needs_owner", "conflict", "stranded"}
Ended == {"committed", "rolled_back", "taken_back", "given_up"}
\* Accepted writes of one file and step at most in flight; only a resend
\* while one is open (RESENDS_WHILE_OPEN) reaches 2.
MaxInFlight == 2

VARIABLES kind, loc, nm, inflight, calling, open, pc, st, slot, done, version, stale, refused, allRefused,
          clean, mayLand, stoppedAt, proof, recorded, folder

vars == <<kind, loc, nm, inflight, calling, open, pc, st, slot, done, version, stale, refused, allRefused,
          clean, mayLand, stoppedAt, proof, recorded, folder>>

NewFrom == IF kind = "switch" THEN "shelf" ELSE "inbox"
OldShelf == IF TRASH_OLD THEN "trash" ELSE "shelf"

Steps == {"prepare", "aside", "place", "tail", "unplace", "back", "trash", "untrash"}
F(s) == IF s \in {"prepare", "place", "unplace", "trash", "untrash"} THEN "New" ELSE "Old"
\* Where the step may find its file (a compensation: wherever the op's
\* steps of it may have left it).
Srcs(s) == CASE s = "prepare" -> {NewFrom}
             [] s = "aside" -> {"season"}
             [] s = "place" -> {"prepared"}
             [] s = "tail" -> {"recovery"}
             [] s = "unplace" -> {"prepared", "season"}
             [] s = "back" -> {"recovery"}
             [] s = "trash" -> {"inbox"}
             [] s = "untrash" -> {"trash"}
Dst(s) == CASE s = "prepare" -> "prepared"
            [] s = "aside" -> "recovery"
            [] s = "place" -> "season"
            [] s = "tail" -> OldShelf
            [] s = "unplace" -> NewFrom
            [] s = "back" -> "season"
            [] s = "trash" -> "trash"
            [] s = "untrash" -> "inbox"

\* Some file holds the official name in the Season folder.
NameHeld == \E f \in Files : loc[f] = "season" /\ nm[f] = "ok"
StrangerHolds == loc["Stranger"] = "season"
InFlight(f) == {s \in Steps : inflight[f][s] > 0}
\* The read proves the file's open write spent (_spent): it is where the
\* write takes it, and that read is proof.
Landed(f) == open[f] # "none" /\ proof[f] /\ loc[f] = Dst(open[f])

Init ==
  /\ kind \in Kinds
  /\ loc = [f \in Files |-> CASE f = "Old" -> "season"
                              [] f = "New" -> IF kind = "switch" THEN "shelf" ELSE "inbox"
                              [] OTHER -> "elsewhere"]
  /\ nm = [f \in Files |-> "ok"]
  /\ inflight = [f \in Files |-> [s \in Steps |-> 0]]
  /\ calling = [f \in Files |-> "none"]
  /\ open = [f \in Files |-> "none"]
  /\ pc = "open"
  /\ st = "todo"
  /\ slot = "Old"
  /\ done = FALSE
  /\ version = 0
  /\ stale = FALSE
  /\ refused = "none"
  /\ allRefused = Steps
  /\ clean = [f \in Files |-> FALSE]
  /\ mayLand = FALSE
  /\ stoppedAt = "none"
  /\ proof = [f \in Files |-> TRUE]
  /\ recorded = loc
  /\ folder = "live"

First == IF kind = "reject" THEN "trash" ELSE "prepare"

\* ledger_ops: the decision names the version its page showed (0).
Decide ==
  /\ pc = "open"
  /\ IF version = 0 \/ IGNORE_SHOWN
       THEN /\ pc' = First /\ st' = "todo" /\ stale' = (version # 0)
       ELSE /\ pc' = "conflict" /\ UNCHANGED <<st, stale>>
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, open, slot, done, version, refused, allRefused, clean,
                 mayLand>>

\* Another change of the slot (a refresh, another tab) before the decision.
Interfere ==
  /\ pc = "open" /\ version = 0
  /\ version' = 1
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, open, pc, st, slot, done, stale, refused, allRefused, clean,
                 mayLand>>

Go(s) == pc' = s /\ st' = "todo"
Stop == pc' = "needs_owner" /\ UNCHANGED <<st, mayLand>>
\* _roll_back_after: the new video cannot go in and no write of it may land
\* (its official move never sent, every write of it refused, or the file
\* lost); the new video goes back first (unplace) unless it is lost.
Compensate == IF loc["New"] \in Srcs("unplace") THEN Go("unplace") ELSE Go("back")
CannotPlace == IF NO_COMPENSATE THEN Stop ELSE Compensate /\ UNCHANGED mayLand

\* _check_name / _guard_official, then the step is marked sent with its
\* write open (committed) and the call made; never while a write of the
\* file is open.
Send(s) ==
  /\ pc = s /\ loc[F(s)] \in Srcs(s) /\ calling[F(s)] = "none"
  /\ open[F(s)] = "none" \/ (RESENDS_WHILE_OPEN /\ inflight[F(s)][s] < MaxInFlight)
  /\ IF \/ s \in {"aside", "place", "back"} /\ StrangerHolds
        \/ s = "untrash" /\ folder # "live"
       THEN /\ IF s = "place" /\ st = "todo" THEN CannotPlace
               ELSE IF s = "untrash" /\ WAITS_ON_GONE_FOLDER THEN pc' = "stranded" /\ UNCHANGED <<st, mayLand>>
               ELSE Stop
            /\ UNCHANGED <<calling, open, allRefused, clean>>
       ELSE /\ st' = "sent"
            /\ calling' = [calling EXCEPT ![F(s)] = s]
            /\ open' = [open EXCEPT ![F(s)] = s]
            /\ allRefused' = allRefused \ {s}
            /\ clean' = [clean EXCEPT ![F(s)] = s \in allRefused]
            /\ UNCHANGED <<pc, mayLand>>
  /\ UNCHANGED <<kind, loc, nm, inflight, slot, done, version, stale, refused>>

\* The drive takes the call (it answers, or the answer is lost): the write
\* is in flight and stays open.
Call(f) ==
  /\ calling[f] # "none"
  /\ inflight' = [inflight EXCEPT ![f][calling[f]] = @ + 1]
  /\ calling' = [calling EXCEPT ![f] = "none"]
  /\ UNCHANGED <<kind, loc, nm, open, pc, st, slot, done, version, stale, refused, allRefused, clean, mayLand>>

\* The drive refuses the call (HTTP 403), or it never left (WriteNotSent):
\* nothing is in flight, nothing lands, the write is closed;
\* every_write_refused goes back on when it was on as the call was sent.
NotDone(f, isRefusal) ==
  /\ calling[f] # "none"
  /\ refused' = IF isRefusal THEN calling[f] ELSE refused
  /\ calling' = [calling EXCEPT ![f] = "none"]
  /\ open' = [open EXCEPT ![f] = "none"]
  /\ allRefused' = IF clean[f] THEN allRefused \cup {calling[f]} ELSE allRefused
  /\ clean' = [clean EXCEPT ![f] = FALSE]
  /\ UNCHANGED <<kind, loc, nm, inflight, pc, st, slot, done, version, stale, mayLand>>
Refuse(f) == NotDone(f, TRUE)
Unsent(f) == NotDone(f, FALSE)

\* _stop after a refusal: the file still reads where the step found it and
\* no write of it is open (none was when it was sent). The official move
\* rolls back when the drive refused every write of it; any other step
\* stops for the owner.
GiveUp(s) ==
  /\ pc = s /\ st = "sent" /\ refused = s
  /\ calling[F(s)] = "none" /\ open[F(s)] = "none" /\ loc[F(s)] \in Srcs(s)
  /\ IF REFUSED_WAITS THEN pc' = "stranded" /\ UNCHANGED <<st, mayLand>>
     ELSE IF s = "place" /\ s \in allRefused THEN CannotPlace ELSE Stop
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, open, slot, done, version, stale, refused, allRefused, clean>>

\* _unlanded after PASSES_FOR_OWNER passes (any bound shows it): the
\* step's open write has not landed; the op stops for the owner with the
\* step still sent (writes_may_land).
Unconfirmed(s) ==
  /\ pc = s /\ calling[F(s)] = "none" /\ open[F(s)] # "none" /\ ~Landed(F(s))
  /\ IF UNLANDED_WAITS THEN pc' = "stranded" /\ UNCHANGED mayLand
     ELSE pc' = "needs_owner" /\ mayLand' = TRUE
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, open, st, slot, done, version, stale, refused, allRefused,
                 clean>>

\* LedgerExecutor.retry: the op goes on from the step it stopped at, which
\* reads its file first.
OwnerRetry ==
  /\ pc = "needs_owner" /\ stoppedAt \in Steps
  /\ \A f \in Files : calling[f] = "none"
  /\ pc' = stoppedAt /\ st' = "sent" /\ mayLand' = FALSE /\ refused' = "none"
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, open, slot, done, version, stale, allRefused, clean>>

\* LedgerExecutor.rollback of an op that stopped at its official move: the
\* new video goes back, then the old one from recovery/; refused while a
\* write may still land (writes_may_land: a step sent).
OwnerRollback ==
  /\ pc = "needs_owner" /\ stoppedAt = "place" /\ kind # "reject"
  /\ slot = "Old" /\ loc["Old"] = "recovery"
  /\ \A f \in Files : calling[f] = "none"
  /\ BLIND_ROLLBACK \/ (~mayLand /\ \A f \in Ours : open[f] = "none")
  /\ Compensate
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, open, slot, done, version, stale, refused, allRefused, clean,
                 mayLand>>

\* PikPak lands one accepted write, by file ID, wherever the file is: any
\* write in flight, in any order. A file already in the folder stays; a
\* taken official name gives "(1)".
Land(f, s) ==
  /\ inflight[f][s] > 0 /\ (loc[f] # "trash" \/ s = "untrash")
  /\ IF loc[f] = Dst(s) \/ (s = "untrash" /\ folder # "live")
       THEN UNCHANGED <<loc, nm>>
       ELSE /\ loc' = [loc EXCEPT ![f] = Dst(s)]
            /\ nm' = [nm EXCEPT ![f] = IF Dst(s) = "season" /\ NameHeld THEN "bad" ELSE "ok"]
  /\ inflight' = [inflight EXCEPT ![f][s] = @ - 1]
  /\ UNCHANGED <<kind, calling, open, pc, st, slot, done, version, stale, refused, allRefused, clean, mayLand>>

Arrived(s) == loc[F(s)] = Dst(s) /\ nm[F(s)] = "ok"
\* The step is done: the op's next step, or its end.
GoOn(s) == CASE s = "prepare" -> Go("aside") /\ UNCHANGED <<slot, done>>
             [] s = "aside" -> Go("place") /\ UNCHANGED <<slot, done>>
             [] s = "place" -> Go("tail") /\ slot' = "New" /\ UNCHANGED done
             [] s = "tail" -> pc' = "committed" /\ done' = TRUE /\ UNCHANGED <<st, slot>>
             [] s = "unplace" -> Go("back") /\ UNCHANGED <<slot, done>>
             [] s = "back" -> pc' = "rolled_back" /\ UNCHANGED <<st, slot, done>>
             [] s = "trash" -> pc' = "committed" /\ done' = DONE_ON_REJECT /\ UNCHANGED <<st, slot>>
             [] s = "untrash" -> pc' = "taken_back" /\ UNCHANGED <<st, slot, done>>

\* stat of the step's own file (_open_write first): an open write that the
\* read shows landed is closed; while one is open and not landed nothing
\* is judged. Verified only at its target, under its name; a file gone
\* elsewhere (the owner moved it) is lost.
Read(s) ==
  /\ pc = s /\ calling[F(s)] = "none" /\ loc[F(s)] \notin Srcs(s)
  /\ open[F(s)] = "none" \/ Landed(F(s))
  /\ st = "sent" \/ loc[F(s)] = "other"
  /\ open' = [open EXCEPT ![F(s)] = "none"]
  /\ recorded' = IF Arrived(s) THEN [recorded EXCEPT ![F(s)] = Dst(s)] ELSE recorded
  /\ IF Arrived(s)
       THEN /\ GoOn(s)
            /\ UNCHANGED mayLand
       ELSE /\ IF s = "place" /\ loc["New"] = "other" THEN CannotPlace ELSE Stop
            /\ UNCHANGED <<slot, done>>
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, version, stale, refused, allRefused, clean>>

\* The read shows the file where the step puts it, but the database did not
\* keep the record of it: nothing of that turn stays and the op stops for
\* the owner, the step still sent (writes_may_land refuses a rollback).
LoseRecord(s) ==
  /\ pc = s /\ st = "sent" /\ calling[F(s)] = "none" /\ Arrived(s)
  /\ open[F(s)] = "none" \/ Landed(F(s))
  /\ open' = [open EXCEPT ![F(s)] = "none"]
  /\ IF LOST_RECORD_GOES_ON
       THEN GoOn(s) /\ UNCHANGED mayLand
       ELSE pc' = "needs_owner" /\ mayLand' = TRUE /\ UNCHANGED <<st, slot, done>>
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, version, stale, refused, allRefused, clean, recorded>>

\* The owner saves another video under the official name.
StrangerTakes ==
  /\ pc \notin Terminal /\ loc["Stranger"] = "elsewhere" /\ ~NameHeld
  /\ loc' = [loc EXCEPT !["Stranger"] = "season"]
  /\ UNCHANGED <<kind, nm, inflight, calling, open, pc, st, slot, done, version, stale, refused, allRefused,
                 clean, mayLand>>

\* The owner moves the new video away before it is in the Season folder,
\* while no write of it is in flight.
StealNew ==
  /\ pc \notin Terminal /\ loc["New"] \in {"inbox", "shelf", "prepared"}
  /\ InFlight("New") = {} /\ calling["New"] = "none"
  /\ loc' = [loc EXCEPT !["New"] = "other"]
  /\ UNCHANGED <<kind, nm, inflight, calling, open, pc, st, slot, done, version, stale, refused, allRefused,
                 clean, mayLand>>

\* The owner puts the new video where its open write goes, by hand, once
\* the op stopped for them with that write open (the fix4 docs told them to).
OwnerMimicsLanding ==
  /\ pc = "needs_owner" /\ open["New"] # "none" /\ calling["New"] = "none"
  /\ loc["New"] \notin {Dst(open["New"]), "trash"}
  /\ loc' = [loc EXCEPT !["New"] = Dst(open["New"])]
  /\ nm' = [nm EXCEPT !["New"] = IF Dst(open["New"]) = "season" /\ NameHeld THEN "bad" ELSE "ok"]
  /\ UNCHANGED <<kind, inflight, calling, open, pc, st, slot, done, version, stale, refused, allRefused, clean,
                 mayLand>>

\* Bug (PikPakDrive._write before round 5): the drive took the call and
\* answered 5xx "unauthenticated"; the transport logged in again, sent it
\* again, and that attempt never connected, so the write was closed as
\* never sent (WriteNotSent) with the first one in flight.
AnsweredThenUnsent(f) ==
  /\ TRANSPORT_RESENDS /\ calling[f] # "none" /\ inflight[f][calling[f]] = 0
  /\ inflight' = [inflight EXCEPT ![f][calling[f]] = @ + 1]
  /\ calling' = [calling EXCEPT ![f] = "none"]
  /\ open' = [open EXCEPT ![f] = "none"]
  /\ allRefused' = IF clean[f] THEN allRefused \cup {calling[f]} ELSE allRefused
  /\ clean' = [clean EXCEPT ![f] = FALSE]
  /\ UNCHANGED <<kind, loc, nm, pc, st, slot, done, version, stale, refused, mayLand>>

\* The process dies with a call under way: it never reaches the drive; the
\* step stays sent with its write open.
Crash ==
  /\ \E f \in Files : calling[f] # "none"
  /\ calling' = [f \in Files |-> "none"]
  /\ UNCHANGED <<kind, loc, nm, inflight, open, pc, st, slot, done, version, stale, refused, allRefused, clean,
                 mayLand>>

\* The release a REJECT trashed, its inbox folder now empty.
Rejected == kind = "reject" /\ pc \in {"committed", "given_up"} /\ loc["New"] = "trash"

\* The owner takes it back: not offered once a cleanup trashed its folder.
TakeBack ==
  /\ Rejected /\ (folder \in {"live", "trashed_by_owner"} \/ OFFERS_GONE_FOLDER)
  /\ pc' = "untrash" /\ st' = "todo"
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, open, slot, done, version, stale, refused, allRefused, clean,
                 mayLand, stoppedAt, proof, recorded, folder>>

\* LedgerOps.discard of a stopped take-back: the op ends and nothing moves;
\* the release is as the REJECT left it, and may be taken back again. Refused
\* while a write may still land (writes_may_land).
OwnerGivesUp ==
  /\ pc = "needs_owner" /\ stoppedAt = "untrash" /\ loc["New"] = "trash"
  /\ calling["New"] = "none"
  /\ GIVES_UP_BLIND \/ (~mayLand /\ open["New"] = "none")
  /\ pc' = "given_up" /\ stoppedAt' = "none" /\ refused' = "none" /\ mayLand' = FALSE
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, open, st, slot, done, version, stale, allRefused, clean,
                 proof, recorded, folder>>

\* LedgerExecutor.give_up of a stopped reject: the op ends, the file is where
\* it is; mayLand stays, it is what the answer says of the trash.
OwnerEndsReject ==
  /\ ~HOLDS_REJECT /\ pc = "needs_owner" /\ stoppedAt = "trash" /\ calling["New"] = "none"
  /\ pc' = "kept"
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, open, st, slot, done, version, stale, refused, allRefused, clean,
                 mayLand, stoppedAt, proof, recorded, folder>>

\* The tick's cleanup of the empty folder, and what a build before the
\* kept-folder rule had already done.
Cleanup ==
  /\ Rejected /\ folder = "live"
  /\ \/ CLEANS_TAKEABLE /\ folder' = "cleaned"
     \/ folder' = "cleaned_before"
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, open, pc, st, slot, done, version, stale, refused, allRefused,
                 clean, mayLand, stoppedAt, proof, recorded>>

\* The owner trashes the release's folder in PikPak, or restores it.
OwnerFolder ==
  /\ Rejected \/ pc = "untrash" \/ stoppedAt = "untrash"
  /\ \/ folder = "live" /\ folder' = "trashed_by_owner"
     \/ folder = "trashed_by_owner" /\ folder' = "live"
  /\ UNCHANGED <<kind, loc, nm, inflight, calling, open, pc, st, slot, done, version, stale, refused, allRefused,
                 clean, mayLand, stoppedAt, proof, recorded>>

Act ==
  \/ Decide \/ Interfere \/ StrangerTakes \/ StealNew \/ OwnerMimicsLanding \/ Crash \/ OwnerRetry
  \/ OwnerRollback
  \/ \E s \in Steps : Send(s) \/ GiveUp(s) \/ Unconfirmed(s)
  \/ \E f \in Ours : Call(f) \/ Refuse(f) \/ Unsent(f) \/ AnsweredThenUnsent(f) \/ \E s \in Steps : Land(f, s)

\* The step an op stopped at, for the owner's answer. A write sent is
\* proven (Writes: open with @, no ?); the op stopping for the owner with
\* a write open takes the proof away for good (_unlanded).
Writes == /\ \/ Act /\ UNCHANGED recorded
             \/ \E s \in Steps : Read(s) \/ LoseRecord(s)
          /\ stoppedAt' = IF pc' = "needs_owner" /\ pc # "needs_owner" THEN pc ELSE stoppedAt
          /\ proof' = [f \in Files |->
                         IF calling'[f] # "none" /\ calling[f] = "none" THEN TRUE
                         ELSE IF pc' = "needs_owner" /\ pc # "needs_owner" /\ open'[f] # "none"
                                 /\ ~PROVES_AFTER_STOP THEN FALSE
                         ELSE proof[f]]
          /\ UNCHANGED folder

Next == Writes \/ TakeBack \/ OwnerGivesUp \/ OwnerEndsReject \/ Cleanup \/ OwnerFolder

Spec == Init /\ [][Next]_vars

\* Decision 1 and #9: the old official video is never in the trash.
OldNeverTrashed == loc["Old"] # "trash"
\* The slot plays its file: the new one only while it is in place, ever after.
SlotPlaysVerified == slot = "New" => loc["New"] = "season" /\ nm["New"] = "ok"
\* An op that ended by itself leaves the slot's video under the official
\* name, and nothing that lands later moves it.
EndsPlaying == pc \in {"committed", "rolled_back"} /\ kind # "reject"
                 => loc[slot] = "season" /\ nm[slot] = "ok"
\* An op that ended by itself has every file recorded where it is; only one
\* the owner moved away may be elsewhere.
EndsRecorded == pc \in Ended
                  => \A f \in Ours : loc[f] = "other" \/ recorded[f] = loc[f]
\* An op that ended by itself leaves one of the two videos in the Season
\* folder, for good: no write of it lands a second one there later.
EndsWithOneVideo == pc \in Ended
                      => Cardinality({f \in Ours : loc[f] = "season"}) = 1
\* No write of an op that ended may still land.
NothingLandsAfterTheEnd == pc \in Ended
                             => \A f \in Ours : InFlight(f) = {} /\ calling[f] = "none"
\* At most one write of a file is in flight or under way.
OneWriteInFlight == \A f \in Ours :
                      /\ \A s \in Steps : inflight[f][s] <= 1
                      /\ Cardinality(InFlight(f)) + (IF calling[f] = "none" THEN 0 ELSE 1) <= 1
\* The episode is left without its video only when another file holds the
\* name, the drive refused a move, a write has not landed or the owner took
\* the new video away while it went back, and then the old one waits in
\* recovery/ for the owner.
NoSilentGap == pc = "needs_owner" /\ ~(\E f \in Ours : loc[f] = "season" /\ nm[f] = "ok")
                 => (StrangerHolds \/ refused # "none" \/ mayLand
                     \/ (loc["New"] = "other" /\ stoppedAt = "unplace"))
                    /\ loc["Old"] \in {"recovery", "season"}
\* The op never stays running with nothing it may do: a refusal or a write
\* that does not land stops it for the owner (/ledger/attention).
NoStrandedRefusal == pc # "stranded"
\* Committed REPLACE or SWITCH: the new video plays, the old one is on the shelf.
CommittedKeepsOld == pc = "committed" /\ kind # "reject" => slot = "New" /\ loc["Old"] = "shelf"
\* Never two videos under the official name.
OneOfficial == Cardinality({f \in Files : loc[f] = "season" /\ nm[f] = "ok"}) <= 1
\* No compensation while a write of the new video's official move may still
\* land, whatever the file reads now.
NoRollbackWhileEarlierPlacePending == pc \in {"unplace", "back"}
                                        => inflight["New"]["place"] = 0 /\ calling["New"] # "place"
\* stale-view: a decision from a page that showed another version never runs.
NoStaleAct == ~stale
\* #14: a rejected release's torrent is never marked renamed.
RejectNeverDone == kind = "reject" => ~done
\* The cleanup never takes away the folder a rejected release returns to.
NeverCleansUnderATakeBack == folder # "cleaned"
\* The owner is never offered a take-back that cannot work.
NeverTakenBackIntoAGoneFolder == (pc = "untrash" \/ stoppedAt = "untrash") => folder \notin {"cleaned", "cleaned_before"}
\* A finished take-back has the release in the inbox and left the shelf alone.
TakenBackIsInTheInbox == pc = "taken_back" => loc["New"] = "inbox"
TakeBackKeepsTheShelf == (pc = "taken_back" \/ stoppedAt = "untrash") => loc["Old"] = "season" /\ slot = "Old"
\* The owner can end a stopped reject at any time: it never holds an episode
\* for good.
RejectCanAlwaysEnd == pc = "needs_owner" /\ stoppedAt = "trash" /\ calling["New"] = "none" => ENABLED OwnerEndsReject
\* Ended so, it leaves what plays alone and sends nothing more, and a trash
\* that lands later was said.
KeptIsLeftAlone == pc = "kept" => /\ loc["Old"] = "season" /\ slot = "Old" /\ calling["New"] = "none"
                                  /\ InFlight("New") # {} => mayLand

NeverCommitted == ~(pc = "committed" /\ kind # "reject")
NeverRejected == ~(pc = "committed" /\ kind = "reject")
NeverRolledBack == pc # "rolled_back"
NeverNeedsOwner == pc # "needs_owner"
NeverConflict == pc # "conflict"
NeverWaitsForLanding == ~(pc = "needs_owner" /\ mayLand)
NeverStopsUnrecorded == ~(pc = "needs_owner" /\ stoppedAt = "place" /\ Arrived("place") /\ recorded["New"] # "season")
NeverOwnerRollsBack == ~(pc \in {"unplace", "back"} /\ stoppedAt = "place")
NeverCommitsAfterAStop == ~(pc = "committed" /\ stoppedAt # "none")
NeverTakenBack == pc # "taken_back"
NeverStopsATakeBack == ~(pc = "needs_owner" /\ stoppedAt = "untrash")
NeverGivesUp == pc # "given_up"
NeverKept == pc # "kept"
NeverTrashedAfterItWasKept == ~(pc = "kept" /\ loc["New"] = "trash" /\ mayLand)
NeverCleanedBefore == folder # "cleaned_before"
NeverStopsOnAGoneFolder == ~(pc = "needs_owner" /\ stoppedAt = "untrash" /\ folder # "live" /\ open["New"] = "none")
=============================================================================
