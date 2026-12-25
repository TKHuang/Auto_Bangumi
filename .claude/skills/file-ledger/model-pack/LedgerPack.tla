---------------------------- MODULE LedgerPack ----------------------------
(* The owner's answers to a collection (pack) (services/pack_actions.py):
   pack_drop with the trash or without it, pack_replace of some episodes and
   pack_redownload, with a crash after any step.

   Each download of the pack is an attempt with its own inbox folder a/<id>;
   root[a] is what it left there that no picked episode uses. The confirmation
   counts files (shown) and the answer sends exactly those. Drop looks into
   each unfinished download's folder, trashes the counted files proven the
   download's, reads them back, and only then, in one queue turn, abandons the
   unfinished attempts and excludes the torrent. Replace trashes the counted
   files of the newest download alone. Redownload abandons, lifts the
   exclusion and queues the row in one turn; the dispatch then starts a new
   attempt.

   Around them the owner may drop a file into a folder (beside the task's root
   or under it), rename or move a folder, take the download's file out, or put
   a completed download's video into the library; a listing that calls itself
   complete may leave out any file, the owner's too; the task list may leave
   out a task that still writes; a file may arrive after the page was read.

   CONFIRMED_ONLY: only the counted files are trashed (e4e083d1 worked out its
   own set). ROOT_CHECKED: only in a folder still the attempt's, with no task
   running, nothing of it in use. TAKES: "files", each file by its own ID;
   "root_if_proven" (e4e083d1), the root when every listed file is proven;
   "root" (327f8def), the root whatever is under it. VERIFY: which files a
   listing leaves out are read by ID, stopping the drop while they may be
   there: "known" (recorded, seen once, or the task's root), "recorded"
   (e4e083d1) or "none" (327f8def). VERIFY_TASK: a task the list leaves out
   stops the drop too. READ_BACK: a trash that does not read back stops the
   answer with nothing changed. ABANDON_FIRST (strawman): the attempts are
   abandoned before the trash, in a turn of their own. ONE_TURN: redownload
   abandons and queues in one turn. *)
EXTENDS Naturals, FiniteSets

CONSTANTS CONFIRMED_ONLY, ROOT_CHECKED, TAKES, VERIFY, VERIFY_TASK, READ_BACK, ABANDON_FIRST, ONE_TURN

Attempts == {1, 2}

VARIABLES att,        \* att[a]: "none", "inventorying", "complete" or "abandoned"
          root,       \* root[a]: the download's file is in folder a
          recorded,   \* recorded[a]: the ledger recorded that file
          unlisted,   \* unlisted[a]: a listing of a leaves it out
          stray,      \* stray[a]: a file of the owner's under the task's root: "none", "listed" or "hidden"
          owner,      \* owner[a]: a file of the owner's is in folder a, beside the root
          moved,      \* moved[a]: folder a was renamed or left the inbox
          runs,       \* runs[a]: the task of a still writes
          hidden,     \* the task list leaves out the newest attempt's running task
          used,       \* used[a]: a video of a is in the library
          kept,       \* kept[a]: the owner set the videos of a aside
          excluded, downloaded,   \* the torrent row
          asked,      \* the open confirmation: "no", "drop" or "replace"
          shown,      \* the attempts whose file it counted
          drop,       \* "idle" or "trashing"
          plan,       \* the attempts whose file the answer still trashes
          left,       \* the drop found something it may not trash
          queueing,   \* strawman ONE_TURN = FALSE: abandoned, not queued yet
          bad,        \* something was trashed that never may be
          beyond,     \* a file was trashed that the confirmation did not count
          falseDone,  \* the drop said done with a download left in its folder
          waited,     \* a drop stopped over a file the listing left out
          spared      \* a replace left what an earlier download kept

row == <<excluded, downloaded>>
cloud == <<root, recorded, unlisted, stray, owner, moved, runs, hidden>>
page == <<asked, shown>>
answer == <<drop, plan, left, queueing>>
seen == <<bad, beyond, falseDone, waited, spared>>
vars == <<att, cloud, used, kept, row, page, answer, seen>>

Newest == IF att[2] # "none" THEN 2 ELSE 1
Unfinished == {a \in Attempts : att[a] \in {"inventorying", "abandoned"}}
Finished == {a \in Attempts : att[a] = "complete"}
Listed(a) == root[a] /\ ~unlisted[a]
Files(a) == Listed(a) \/ stray[a] = "listed" \/ owner[a]
Provable(a) == ~moved[a] /\ ~runs[a] /\ ~used[a]
Counted(a) == a \in shown \/ ~CONFIRMED_ONLY
Takes(a) ==
  IF a \in Finished THEN root[a] /\ ~used[a] /\ Counted(a)
  ELSE a \in Unfinished /\ Provable(a)
       /\ ((Listed(a) /\ Counted(a)) \/ (TAKES = "root" /\ stray[a] = "listed"))
TakesStray(a) ==
  a \in Unfinished /\ (TAKES = "root" \/ (TAKES = "root_if_proven" /\ stray[a] = "hidden"))
\* What may still be there though a list leaves it out.
Unsure ==
  \/ \E a \in Unfinished : root[a] /\ unlisted[a] /\ (VERIFY = "known" \/ (VERIFY = "recorded" /\ recorded[a]))
  \/ VERIFY_TASK /\ hidden
Stopped == ~excluded /\ att[Newest] = "inventorying" /\ (~runs[Newest] \/ hidden)
Waiting == ~excluded /\ att[Newest] = "complete" /\ ~kept[Newest] /\ ~used[Newest]
Unwanted == excluded /\ \A a \in Attempts : ~used[a]
Abandoned == [a \in Attempts |-> IF att[a] = "inventorying" THEN "abandoned" ELSE att[a]]
\* Whether the ledger recorded a file matters only where it alone is read.
Records == IF VERIFY = "recorded" THEN BOOLEAN ELSE {TRUE}
Idle == drop = "idle" /\ ~queueing

Init ==
  /\ att \in {[a \in Attempts |-> IF a = 1 THEN s ELSE "none"] : s \in {"inventorying", "complete"}}
  /\ root = [a \in Attempts |-> a = 1]
  /\ recorded \in {[a \in Attempts |-> r] : r \in Records}
  /\ unlisted = [a \in Attempts |-> FALSE] /\ stray = [a \in Attempts |-> "none"]
  /\ owner = [a \in Attempts |-> FALSE] /\ moved = [a \in Attempts |-> FALSE]
  /\ runs = [a \in Attempts |-> FALSE] /\ hidden = FALSE
  /\ used = [a \in Attempts |-> FALSE] /\ kept = [a \in Attempts |-> FALSE]
  /\ excluded = FALSE /\ downloaded = TRUE
  /\ asked = "no" /\ shown = {}
  /\ drop = "idle" /\ plan = {} /\ left = FALSE /\ queueing = FALSE
  /\ bad = FALSE /\ beyond = FALSE /\ falseDone = FALSE /\ waited = FALSE /\ spared = FALSE

\* The page counts every video of a finished download and, of an unfinished
\* one, the file if an inventory saw it.
AskDrop ==
  /\ Idle /\ asked = "no" /\ (Stopped \/ Waiting)
  /\ asked' = "drop"
  /\ \E s \in SUBSET {a \in Unfinished : root[a]} :
       shown' = s \cup {a \in Finished : root[a] /\ ~used[a]}
  /\ UNCHANGED <<att, cloud, used, kept, row, answer, seen>>

AskReplace ==
  /\ Idle /\ asked = "no" /\ Waiting
  /\ asked' = "replace" /\ shown' = {a \in {Newest} : root[a]}
  /\ UNCHANGED <<att, cloud, used, kept, row, answer, seen>>

Cancel ==
  /\ Idle /\ asked # "no"
  /\ asked' = "no" /\ shown' = {}
  /\ UNCHANGED <<att, cloud, used, kept, row, answer, seen>>

PressDrop ==
  /\ Idle /\ asked = "drop" /\ ~Unsure
  /\ IF ROOT_CHECKED
       THEN /\ plan' = {a \in Attempts : Takes(a)}
            /\ left' = \E a \in Unfinished :
                 /\ Files(a) \/ moved[a] \/ (runs[a] /\ ~hidden)
                 /\ \/ ~Provable(a) \/ owner[a] \/ (Listed(a) /\ ~Counted(a))
                    \/ (stray[a] = "listed" /\ TAKES # "root")
       ELSE /\ plan' = {a \in Unfinished : Files(a)} \cup {a \in Finished : Takes(a)}
            /\ left' = FALSE
  /\ att' = IF ABANDON_FIRST THEN Abandoned ELSE att
  /\ drop' = "trashing"
  /\ UNCHANGED <<cloud, used, kept, row, page, queueing, seen>>

\* A file or task a list leaves out may still be there: nothing changes.
PressDropWaits ==
  /\ Idle /\ asked = "drop" /\ Unsure
  /\ waited' = TRUE /\ asked' = "no" /\ shown' = {}
  /\ UNCHANGED <<att, cloud, used, kept, row, answer, bad, beyond, falseDone, spared>>

\* Without the trash nothing in the cloud is read or written.
PressKeepFiles ==
  /\ Idle /\ asked = "drop"
  /\ att' = Abandoned /\ downloaded' = TRUE
  /\ kept' = [a \in Attempts |-> kept[a] \/ a \in Finished]
  /\ excluded' = (excluded \/ \A a \in Attempts : ~used[a])
  /\ asked' = "no" /\ shown' = {}
  /\ UNCHANGED <<cloud, used, answer, seen>>

\* The picked episodes are swapped apart (LedgerSwap); this is the rest.
PressReplace ==
  /\ Idle /\ asked = "replace"
  /\ plan' = {a \in Finished : Takes(a)}
  /\ drop' = "trashing"
  /\ UNCHANGED <<att, cloud, used, kept, row, page, left, queueing, seen>>

TrashTaken(a) ==
  /\ drop = "trashing" /\ a \in plan
  /\ root' = [root EXCEPT ![a] = FALSE]
  /\ owner' = IF ROOT_CHECKED \/ a \in Finished THEN owner ELSE [owner EXCEPT ![a] = FALSE]
  /\ stray' = IF TakesStray(a) \/ (~ROOT_CHECKED /\ a \in Unfinished) THEN [stray EXCEPT ![a] = "none"] ELSE stray
  /\ bad' = (bad \/ used[a] \/ runs[a] \/ (asked = "replace" /\ kept[a])
                \/ (~ROOT_CHECKED /\ a \in Unfinished /\ (owner[a] \/ moved[a] \/ stray[a] # "none"))
                \/ (stray[a] # "none" /\ TakesStray(a)))
  /\ beyond' = (beyond \/ (root[a] /\ a \notin shown))
  /\ plan' = plan \ {a}
  /\ UNCHANGED <<att, recorded, unlisted, moved, runs, hidden, used, kept, row, page, drop, left, queueing,
                 falseDone, waited, spared>>

\* PikPak refuses the trash, or takes it and it never reads back.
TrashLost(a) ==
  /\ drop = "trashing" /\ a \in plan
  /\ root' \in {root, [root EXCEPT ![a] = FALSE]}
  /\ IF READ_BACK
       THEN /\ drop' = "idle" /\ plan' = {} /\ left' = FALSE /\ asked' = "no" /\ shown' = {}
       ELSE /\ plan' = plan \ {a} /\ UNCHANGED <<drop, left, page>>
  /\ UNCHANGED <<att, recorded, unlisted, stray, owner, moved, runs, hidden, used, kept, row, queueing, seen>>

CommitDrop ==
  /\ drop = "trashing" /\ asked = "drop" /\ plan = {}
  /\ att' = Abandoned
  /\ excluded' = (excluded \/ \A a \in Attempts : ~used[a])
  /\ downloaded' = TRUE
  /\ drop' = "idle" /\ left' = FALSE /\ asked' = "no" /\ shown' = {}
  /\ falseDone' = (falseDone \/ (~left /\ \E a \in Unfinished : root[a] \/ runs[a]))
  /\ UNCHANGED <<cloud, used, kept, plan, queueing, bad, beyond, waited, spared>>

CommitReplace ==
  /\ drop = "trashing" /\ asked = "replace" /\ plan = {}
  /\ used' = [used EXCEPT ![Newest] = TRUE]
  /\ spared' = (spared \/ \E a \in Finished : kept[a] /\ root[a])
  /\ drop' = "idle" /\ asked' = "no" /\ shown' = {}
  /\ UNCHANGED <<att, cloud, kept, row, plan, left, queueing, bad, beyond, falseDone, waited>>

Redownload ==
  /\ Idle /\ asked = "no" /\ (Stopped \/ Unwanted)
  /\ att' = Abandoned
  /\ IF ONE_TURN
       THEN /\ excluded' = FALSE /\ downloaded' = FALSE /\ UNCHANGED queueing
       ELSE /\ queueing' = TRUE /\ UNCHANGED row
  /\ UNCHANGED <<cloud, used, kept, page, drop, plan, left, seen>>

QueueAfterAbandon ==
  /\ queueing
  /\ excluded' = FALSE /\ downloaded' = FALSE /\ queueing' = FALSE
  /\ UNCHANGED <<att, cloud, used, kept, page, drop, plan, left, seen>>

\* The process dies: the steps not committed are gone.
Crash ==
  /\ drop = "trashing" \/ queueing
  /\ drop' = "idle" /\ plan' = {} /\ left' = FALSE /\ queueing' = FALSE
  /\ asked' = "no" /\ shown' = {}
  /\ UNCHANGED <<att, cloud, used, kept, row, seen>>

Dispatch ==
  /\ ~downloaded /\ ~excluded /\ Idle
  /\ att[2] = "none" /\ att[1] # "inventorying"
  /\ att' = [att EXCEPT ![2] = "inventorying"]
  /\ runs' = [runs EXCEPT ![2] = TRUE]
  /\ downloaded' = TRUE
  /\ UNCHANGED <<root, recorded, unlisted, stray, owner, moved, hidden, used, kept, excluded, page, answer, seen>>

\* PikPak ends a task: part of the pack, or (inventoried) all of it. The
\* inventory records the file, or cannot (a name the manifest does not have).
TaskEnds(a) ==
  /\ runs[a]
  /\ runs' = [runs EXCEPT ![a] = FALSE]
  /\ hidden' = IF a = Newest THEN FALSE ELSE hidden
  /\ root' = [root EXCEPT ![a] = TRUE]
  /\ recorded' \in {[recorded EXCEPT ![a] = r] : r \in Records}
  /\ \/ UNCHANGED att
     \/ att[a] = "inventorying" /\ drop = "idle" /\ asked = "no" /\ att' = [att EXCEPT ![a] = "complete"]
  /\ UNCHANGED <<unlisted, stray, owner, moved, used, kept, row, page, answer, seen>>

\* PikPak lists an abandoned download's task as running again.
TaskResumes(a) ==
  /\ att[a] = "abandoned" /\ ~runs[a] /\ drop = "idle"
  /\ runs' = [runs EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, recorded, unlisted, stray, owner, moved, hidden, used, kept, row, page, answer, seen>>

\* The task list leaves out a task that still writes, for less than
\* TASK_GONE_PATIENCE, or shows it again.
TaskHides ==
  /\ att[Newest] = "inventorying" /\ runs[Newest] /\ drop = "idle"
  /\ hidden' = ~hidden
  /\ UNCHANGED <<att, root, recorded, unlisted, stray, owner, moved, runs, used, kept, row, page, answer, seen>>

OwnerDrops(a) ==
  /\ att[a] # "none" /\ ~owner[a]
  /\ owner' = [owner EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, recorded, unlisted, stray, moved, runs, hidden, used, kept, row, page, answer, seen>>

\* A file of the owner's under the root; listings may leave it out too.
OwnerDropsUnderRoot(a) ==
  /\ att[a] # "none" /\ stray[a] = "none"
  /\ stray' \in {[stray EXCEPT ![a] = s] : s \in {"listed", "hidden"}}
  /\ UNCHANGED <<att, root, recorded, unlisted, owner, moved, runs, hidden, used, kept, row, page, answer, seen>>

\* The owner deletes or moves the download's file out of its folder.
OwnerTakes(a) ==
  /\ att[a] # "none" /\ root[a] /\ ~runs[a]
  /\ root' = [root EXCEPT ![a] = FALSE] /\ unlisted' = [unlisted EXCEPT ![a] = FALSE]
  /\ UNCHANGED <<att, recorded, stray, owner, moved, runs, hidden, used, kept, row, page, answer, seen>>

\* A listing starts or stops leaving the download's file out.
Omits(a) ==
  /\ a \in Unfinished /\ root[a] /\ drop = "idle"
  /\ unlisted' = [unlisted EXCEPT ![a] = ~unlisted[a]]
  /\ UNCHANGED <<att, root, recorded, stray, owner, moved, runs, hidden, used, kept, row, page, answer, seen>>

OwnerMoves(a) ==
  /\ att[a] # "none" /\ ~moved[a]
  /\ moved' = [moved EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, recorded, unlisted, stray, owner, runs, hidden, used, kept, row, page, answer, seen>>

\* The version center puts a video of a complete download into the library.
OwnerUses(a) ==
  /\ att[a] = "complete" /\ root[a] /\ ~used[a] /\ drop = "idle"
  /\ used' = [used EXCEPT ![a] = TRUE]
  /\ root' = [root EXCEPT ![a] = FALSE]
  /\ excluded' = FALSE
  /\ UNCHANGED <<att, recorded, unlisted, stray, owner, moved, runs, hidden, kept, downloaded, page, answer, seen>>

Next ==
  \/ AskDrop \/ AskReplace \/ Cancel \/ PressDrop \/ PressDropWaits \/ PressKeepFiles \/ PressReplace
  \/ CommitDrop \/ CommitReplace \/ Redownload \/ QueueAfterAbandon \/ Crash \/ Dispatch \/ TaskHides
  \/ \E a \in Attempts :
       \/ TrashTaken(a) \/ TrashLost(a) \/ TaskEnds(a) \/ TaskResumes(a)
       \/ OwnerDrops(a) \/ OwnerDropsUnderRoot(a) \/ OwnerTakes(a) \/ Omits(a) \/ OwnerMoves(a) \/ OwnerUses(a)

(* Rules *)
OnlyOwnDownloadTrashed == ~bad
TrashedIsConfirmed == ~beyond
DoneMeansTrashed == ~falseDone
OneLiveAttempt == Cardinality({a \in Attempts : att[a] = "inventorying"}) <= 1
\* The pack is never left with nothing queued, nothing running, not dropped and
\* nothing left to answer: it would be gone from the page for good. One with a
\* video in the library is left to the episode views.
NeverStuck == ~(Idle /\ ~excluded /\ downloaded /\ att[Newest] = "abandoned" /\ \A a \in Attempts : ~used[a])

(* Witnesses *)
NeverDroppedClean == ~(excluded /\ \A a \in Attempts : ~root[a])
NeverLeftSomething == ~(drop = "trashing" /\ left)
NeverRequeued == att[2] # "inventorying"
NeverDroppedAfterRedownload == ~(excluded /\ att[2] = "abandoned")
NeverWaited == ~waited
\* A drop that took the download's file and kept the owner's under the root.
NeverKeptUnderRoot == ~(drop = "trashing" /\ left /\ plan = {} /\ \E a \in shown : stray[a] = "listed" /\ ~root[a])
\* A replace that trashed its own unused file and left an earlier download's.
NeverSparedKept == ~(spared /\ ~root[2])
=============================================================================
