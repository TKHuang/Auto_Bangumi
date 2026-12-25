---------------------------- MODULE LedgerPack ----------------------------
(* The owner's answers to a collection (pack) that stopped short
   (services/pack_actions.py): pack_drop and pack_redownload, with a crash
   after any step.

   Each download of the pack is an attempt with its own inbox folder a/<id>.
   Drop proves the download's root in that folder, trashes it, reads it back,
   and only then, in one queue turn, abandons the unfinished attempts and
   excludes the torrent. Redownload abandons them, lifts the exclusion and
   queues the row in one turn; the dispatch then starts a new attempt.

   Around them the owner may drop a file into a folder, rename or move a
   folder, or put a completed download's video into the library; PikPak's
   task of a download may still be writing into its folder.

   ROOT_CHECKED: only a proven root is trashed (the folder still in the inbox under
   the attempt's name, its root read there, no task running, nothing of it in
   use), never the whole folder. READ_BACK: a trash that does not read back
   stops the answer with nothing changed. ABANDON_FIRST (strawman): the
   attempts are abandoned before the trash, in a turn of their own.
   ONE_TURN: redownload abandons and queues in one turn. *)
EXTENDS Naturals, FiniteSets

CONSTANTS ROOT_CHECKED, READ_BACK, ABANDON_FIRST, ONE_TURN

Attempts == {1, 2}

VARIABLES att,        \* att[a]: "none", "inventorying", "complete" or "abandoned"
          root,       \* root[a]: the download is in folder a
          owner,      \* owner[a]: a file of the owner's is in folder a
          moved,      \* moved[a]: folder a was renamed or left the inbox
          runs,       \* runs[a]: the task of a still writes
          used,       \* used[a]: a video of a is in the library
          excluded, downloaded,   \* the torrent row
          drop,       \* "idle" or "trashing"
          plan,       \* the attempts whose folder the drop still trashes
          left,       \* the drop found something it may not trash
          queueing,   \* strawman ONE_TURN = FALSE: abandoned, not queued yet
          bad,        \* something was trashed that never may be
          falseDone   \* the drop said done with a download left in its folder

vars == <<att, root, owner, moved, runs, used, excluded, downloaded, drop, plan, left, queueing, bad,
          falseDone>>

Newest == IF att[2] # "none" THEN 2 ELSE 1
Unfinished == {a \in Attempts : att[a] \in {"inventorying", "abandoned"}}
Files(a) == root[a] \/ owner[a]
Provable(a) == root[a] /\ ~moved[a] /\ ~runs[a] /\ ~used[a]
Stopped == ~excluded /\ att[Newest] = "inventorying" /\ ~runs[Newest]
Unwanted == excluded /\ \A a \in Attempts : ~used[a]
Abandoned == [a \in Attempts |-> IF att[a] = "inventorying" THEN "abandoned" ELSE att[a]]

Init ==
  /\ att = [a \in Attempts |-> IF a = 1 THEN "inventorying" ELSE "none"]
  /\ root = [a \in Attempts |-> a = 1]
  /\ owner = [a \in Attempts |-> FALSE] /\ moved = [a \in Attempts |-> FALSE]
  /\ runs = [a \in Attempts |-> FALSE] /\ used = [a \in Attempts |-> FALSE]
  /\ excluded = FALSE /\ downloaded = TRUE
  /\ drop = "idle" /\ plan = {} /\ left = FALSE /\ queueing = FALSE
  /\ bad = FALSE /\ falseDone = FALSE

PressDrop ==
  /\ drop = "idle" /\ ~queueing /\ Stopped
  /\ IF ROOT_CHECKED
       THEN /\ plan' = {a \in Unfinished : Provable(a)}
            /\ left' = \E a \in Unfinished : (Files(a) \/ moved[a] \/ runs[a]) /\ (~Provable(a) \/ owner[a])
       ELSE /\ plan' = {a \in Unfinished : Files(a)}
            /\ left' = FALSE
  /\ att' = IF ABANDON_FIRST THEN Abandoned ELSE att
  /\ drop' = "trashing"
  /\ UNCHANGED <<root, owner, moved, runs, used, excluded, downloaded, queueing, bad, falseDone>>

TrashTaken(a) ==
  /\ drop = "trashing" /\ a \in plan
  /\ root' = [root EXCEPT ![a] = FALSE]
  /\ owner' = IF ROOT_CHECKED THEN owner ELSE [owner EXCEPT ![a] = FALSE]
  /\ bad' = (bad \/ used[a] \/ runs[a] \/ (~ROOT_CHECKED /\ (owner[a] \/ moved[a])))
  /\ plan' = plan \ {a}
  /\ UNCHANGED <<att, moved, runs, used, excluded, downloaded, drop, left, queueing, falseDone>>

\* PikPak refuses the trash, or it never reads back.
TrashLost(a) ==
  /\ drop = "trashing" /\ a \in plan
  /\ IF READ_BACK
       THEN /\ drop' = "idle" /\ plan' = {} /\ left' = FALSE
       ELSE /\ plan' = plan \ {a} /\ UNCHANGED <<drop, left>>
  /\ UNCHANGED <<att, root, owner, moved, runs, used, excluded, downloaded, queueing, bad, falseDone>>

CommitDrop ==
  /\ drop = "trashing" /\ plan = {}
  /\ att' = Abandoned
  /\ excluded' = IF \E a \in Attempts : used[a] THEN excluded ELSE TRUE
  /\ downloaded' = TRUE
  /\ drop' = "idle"
  /\ falseDone' = (falseDone \/ (~left /\ \E a \in Unfinished : root[a]))
  /\ UNCHANGED <<root, owner, moved, runs, used, plan, left, queueing, bad>>

Redownload ==
  /\ drop = "idle" /\ ~queueing /\ (Stopped \/ Unwanted)
  /\ att' = Abandoned
  /\ IF ONE_TURN
       THEN /\ excluded' = FALSE /\ downloaded' = FALSE /\ UNCHANGED queueing
       ELSE /\ queueing' = TRUE /\ UNCHANGED <<excluded, downloaded>>
  /\ UNCHANGED <<root, owner, moved, runs, used, drop, plan, left, bad, falseDone>>

QueueAfterAbandon ==
  /\ queueing
  /\ excluded' = FALSE /\ downloaded' = FALSE /\ queueing' = FALSE
  /\ UNCHANGED <<att, root, owner, moved, runs, used, drop, plan, left, bad, falseDone>>

\* The process dies: the steps not committed are gone.
Crash ==
  /\ drop = "trashing" \/ queueing
  /\ drop' = "idle" /\ plan' = {} /\ left' = FALSE /\ queueing' = FALSE
  /\ UNCHANGED <<att, root, owner, moved, runs, used, excluded, downloaded, bad, falseDone>>

Dispatch ==
  /\ ~downloaded /\ ~excluded /\ drop = "idle" /\ ~queueing
  /\ att[2] = "none" /\ att[1] # "inventorying"
  /\ att' = [att EXCEPT ![2] = "inventorying"]
  /\ runs' = [runs EXCEPT ![2] = TRUE]
  /\ downloaded' = TRUE
  /\ UNCHANGED <<root, owner, moved, used, excluded, drop, plan, left, queueing, bad, falseDone>>

\* PikPak ends a task: part of the pack, or (inventoried) all of it.
TaskEnds(a) ==
  /\ runs[a]
  /\ runs' = [runs EXCEPT ![a] = FALSE]
  /\ root' = [root EXCEPT ![a] = TRUE]
  /\ \/ UNCHANGED att
     \/ att[a] = "inventorying" /\ att' = [att EXCEPT ![a] = "complete"]
  /\ UNCHANGED <<owner, moved, used, excluded, downloaded, drop, plan, left, queueing, bad, falseDone>>

\* PikPak lists an abandoned download's task as running again.
TaskResumes(a) ==
  /\ att[a] = "abandoned" /\ ~runs[a] /\ drop = "idle"
  /\ runs' = [runs EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, owner, moved, used, excluded, downloaded, drop, plan, left, queueing, bad,
                 falseDone>>

OwnerDrops(a) ==
  /\ att[a] # "none" /\ ~owner[a]
  /\ owner' = [owner EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, moved, runs, used, excluded, downloaded, drop, plan, left, queueing, bad,
                 falseDone>>

OwnerMoves(a) ==
  /\ att[a] # "none" /\ ~moved[a]
  /\ moved' = [moved EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, owner, runs, used, excluded, downloaded, drop, plan, left, queueing, bad,
                 falseDone>>

\* The version center puts a video of a complete download into the library.
OwnerUses(a) ==
  /\ att[a] = "complete" /\ root[a] /\ ~used[a]
  /\ used' = [used EXCEPT ![a] = TRUE]
  /\ root' = [root EXCEPT ![a] = FALSE]
  /\ excluded' = FALSE
  /\ UNCHANGED <<att, owner, moved, runs, downloaded, drop, plan, left, queueing, bad, falseDone>>

Next ==
  \/ PressDrop \/ CommitDrop \/ Redownload \/ QueueAfterAbandon \/ Crash \/ Dispatch
  \/ \E a \in Attempts :
       \/ TrashTaken(a) \/ TrashLost(a) \/ TaskEnds(a) \/ TaskResumes(a)
       \/ OwnerDrops(a) \/ OwnerMoves(a) \/ OwnerUses(a)

(* Rules *)
OnlyOwnDownloadTrashed == ~bad
DoneMeansTrashed == ~falseDone
OneLiveAttempt == Cardinality({a \in Attempts : att[a] = "inventorying"}) <= 1
\* The pack is never left with nothing queued, nothing running, not dropped and
\* nothing left to answer: it would be gone from the page for good.
NeverStuck == ~(drop = "idle" /\ ~queueing /\ ~excluded /\ downloaded /\ att[Newest] = "abandoned")

(* Witnesses *)
NeverDroppedClean == ~(excluded /\ ~left /\ \A a \in Attempts : ~root[a])
NeverLeftSomething == ~(excluded /\ left)
NeverRequeued == att[2] # "inventorying"
NeverDroppedAfterRedownload == ~(excluded /\ att[2] = "abandoned")
=============================================================================
