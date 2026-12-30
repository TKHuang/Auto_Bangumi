---------------------------- MODULE LedgerOrphan ----------------------------
(* One episode slot of the file ledger and what the version center can do
   with a new release of it (Item 27, prod slot 923).

   The slot plays a release: its member is active and bound to the ledger's
   official video, which holds the official name in the Season folder. The
   owner deletes that release's torrent (a card's re-fetch, a rule reset):
   the database deletes the member by ON DELETE CASCADE and the slot's
   active member goes NULL. A new release of the episode then arrives: the
   tidy (TidyService._occupied) leaves it waiting for the owner while the
   episode holds an official video or an active member, else it places it
   with a PLACE that stops name_taken when a file holds the name.

   MEMBER_RELEASE: the ledger_member_release trigger (migration 0023) lets
   go of the deleted member's official video (placement gone, no slot; the
   file stays in the cloud under the name). PLACE_ACTION: the version
   center's place of a release waiting for an episode with no official
   video (LedgerOps.place: back to the tidy). The code before Item 27 had
   neither: the release waited for good, Replace refused (no official
   video), and no other way put it in.

   The owner may also delete the release with its files
   (services/download_removal.py): the same turn that takes the torrent away
   opens a PURGE that holds the video and the episode, so the trigger leaves
   the video to it. The PURGE trashes the file, or skips it because it is no
   longer where or what it was (the owner's then) and lets go of it in the
   ledger (LETS_GO, LedgerExecutor._let_go). It may stop for the owner
   (stopped: PikPak refused the trash, or never showed that it ran), who
   retries it, which PikPak may refuse for ever, or gives it up
   (GIVES_UP, LedgerExecutor.give_up): the file stays under the name and the
   ledger lets go of it. Its trash may still land then, by the file's ID, as
   when the owner clears the name (Clear). Until the PURGE ends the tidy
   leaves a new release for its next pass, and nothing else of the episode
   can be changed. An unfinished PLACE refuses the delete (409
   op_in_flight).

   The owner may also remove the file under the name in PikPak (Clear). *)
EXTENDS Naturals

CONSTANTS MEMBER_RELEASE, PLACE_ACTION, LETS_GO,
          GIVES_UP  \* FALSE (before 2026-12-30): a stopped PURGE can only be retried

VARIABLES member, active, official, named, waiting, arrived, op, purge

vars == <<member, active, official, named, waiting, arrived, op, purge>>

Init ==
  /\ member = TRUE /\ active = TRUE /\ official = TRUE /\ named = TRUE
  /\ waiting = FALSE /\ arrived = FALSE /\ op = "none" /\ purge = "none"

\* The PURGE still holds the video and the episode.
Purging == purge \in {"running", "stopped"}

\* The torrent row goes; its member goes with it, and the slot's active member.
DeleteTorrent ==
  /\ member
  /\ member' = FALSE /\ active' = FALSE
  /\ official' = IF MEMBER_RELEASE THEN FALSE ELSE official
  /\ UNCHANGED <<named, waiting, arrived, op, purge>>

DeleteWithFiles ==
  /\ member /\ ~Purging /\ op # "needs_owner"
  /\ member' = FALSE /\ active' = FALSE /\ purge' = "running"
  /\ UNCHANGED <<official, named, waiting, arrived, op>>

PurgeTrashes ==
  /\ purge = "running"
  /\ purge' = "done" /\ official' = FALSE /\ named' = FALSE
  /\ UNCHANGED <<member, active, waiting, arrived, op>>

PurgeSkips ==
  /\ purge = "running"
  /\ purge' = "done"
  /\ official' = IF LETS_GO THEN FALSE ELSE official
  /\ UNCHANGED <<member, active, named, waiting, arrived, op>>

PurgeStops ==
  /\ purge = "running"
  /\ purge' = "stopped"
  /\ UNCHANGED <<member, active, official, named, waiting, arrived, op>>

PurgeRetry ==
  /\ purge = "stopped"
  /\ purge' = "running"
  /\ UNCHANGED <<member, active, official, named, waiting, arrived, op>>

PurgeGivenUp ==
  /\ GIVES_UP /\ purge = "stopped"
  /\ purge' = "done"
  /\ official' = IF LETS_GO THEN FALSE ELSE official
  /\ UNCHANGED <<member, active, named, waiting, arrived, op>>

\* The tidy's PLACE: the name is free, or it stops name_taken for the owner.
TidyPlace ==
  IF named
    THEN /\ op' = "needs_owner" /\ UNCHANGED <<member, active, official, named>>
    ELSE /\ op' = "committed" /\ member' = TRUE /\ active' = TRUE /\ official' = TRUE /\ named' = TRUE

Arrive ==
  /\ ~arrived /\ op = "none" /\ ~Purging
  /\ arrived' = TRUE
  /\ IF active \/ official
       THEN /\ waiting' = TRUE /\ UNCHANGED <<member, active, official, named, op>>
       ELSE /\ waiting' = FALSE /\ TidyPlace
  /\ UNCHANGED purge

\* LedgerOps.replace: only over an official video the ledger knows.
Replace ==
  /\ waiting /\ active /\ official
  /\ waiting' = FALSE /\ op' = "committed"
  /\ UNCHANGED <<member, active, official, named, arrived, purge>>

\* LedgerOps.place: an episode with no official video at all.
Place ==
  /\ PLACE_ACTION /\ waiting /\ ~active /\ ~official /\ ~Purging
  /\ waiting' = FALSE
  /\ TidyPlace
  /\ UNCHANGED <<arrived, purge>>

Reject ==
  /\ waiting
  /\ waiting' = FALSE /\ op' = "rejected"
  /\ UNCHANGED <<member, active, official, named, arrived, purge>>

\* LedgerOps.discard of the stopped PLACE: the file under the name stays.
Discard ==
  /\ op = "needs_owner"
  /\ op' = "discarded"
  /\ UNCHANGED <<member, active, official, named, waiting, arrived, purge>>

Retry ==
  /\ op = "needs_owner" /\ ~named
  /\ op' = "committed" /\ member' = TRUE /\ active' = TRUE /\ official' = TRUE /\ named' = TRUE
  /\ UNCHANGED <<waiting, arrived, purge>>

\* The owner removes the file under the name in PikPak; never the ledger's own.
Clear ==
  /\ named /\ ~official
  /\ named' = FALSE
  /\ UNCHANGED <<member, active, official, waiting, arrived, op, purge>>

Next == \/ DeleteTorrent \/ DeleteWithFiles \/ PurgeTrashes \/ PurgeSkips \/ PurgeStops \/ PurgeRetry \/ PurgeGivenUp
        \/ Arrive \/ Replace \/ Place \/ Reject \/ Discard \/ Retry \/ Clear

Spec == Init /\ [][Next]_vars

\* No official video stays in a slot with no active member (the orphan),
\* unless a PURGE that is not done yet takes it away.
NoOrphanOfficial == official => active \/ Purging
\* A waiting release can always be made the episode's video, by replace or
\* by place, once a removal of the old one is done, and a removal that
\* stopped can be ended without PikPak doing anything; reject alone is no
\* answer to "use this one".
NoDeadEnd == waiting /\ purge # "running" => ENABLED Replace \/ ENABLED Place \/ ENABLED PurgeGivenUp
\* A PURGE stopped for the owner always has an exit PikPak cannot refuse.
StoppedPurgeHasExit == purge = "stopped" => ENABLED PurgeGivenUp
\* A PLACE stopped for the owner always has an exit.
NeedsOwnerHasExit == op = "needs_owner" => ENABLED Discard \/ ENABLED Retry

\* Witness: a release is deleted with its files.
NeverRemoved == purge = "none"
NeverPlacedAfterGivenUp == ~(purge = "done" /\ named /\ op = "needs_owner")
NeverStoppedOnTheName == op # "needs_owner"
NeverWaitingWithoutOfficial == ~(waiting /\ ~active)
=============================================================================
