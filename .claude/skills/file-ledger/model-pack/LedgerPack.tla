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

   filled: the tidy put a video of the first download in an episode that had
   none, so that episode plays the pack's own. The same pack downloaded again,
   whole, brings a second copy of that video, which waits beside it (copy).

   Around them the owner may drop a file into a folder (beside the task's root
   or under it), rename or move a folder, take the download's file out, or put
   a completed download's video into the library; a listing that calls itself
   complete may leave out any file, the owner's too; the task list may leave
   out a task that still writes; a file may arrive after the page was read.

   CONFIRMED_ONLY: only the counted files are trashed (e4e083d1 worked out its
   own set). BY_FILE: replace takes each counted file, whatever its episode
   plays (afbf84d3 passed over an episode that plays the pack's own video).
   REPORTS: the answer names each counted file it does not trash (afbf84d3
   said done). ROOT_CHECKED: only in a folder still the attempt's, with no task
   running, nothing of it in use. TAKES: "files", each file by its own ID;
   "root_if_proven" (e4e083d1), the root when every listed file is proven;
   "root" (327f8def), the root whatever is under it. VERIFY: which files a
   listing leaves out are read by ID, stopping the drop while they may be
   there: "known" (recorded, seen once, or the task's root), "recorded"
   (e4e083d1) or "none" (327f8def). VERIFY_TASK: a task the list leaves out
   stops the drop too. READ_BACK: a trash that does not read back stops the
   answer with nothing changed. ABANDON_FIRST (strawman): the attempts are
   abandoned before the trash, in a turn of their own. ONE_TURN: redownload
   abandons and queues in one turn. USE_LIFTS: a video of a dropped pack that
   goes into the library lifts the exclusion (5f8e5abc: a legacy-fill did
   not). *)
EXTENDS Naturals, FiniteSets

CONSTANTS CONFIRMED_ONLY, BY_FILE, REPORTS, ROOT_CHECKED, TAKES, VERIFY, VERIFY_TASK, READ_BACK, ABANDON_FIRST, ONE_TURN,
          USE_LIFTS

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
          filled,     \* an episode plays the first download's video
          copy,       \* the second download's video of that episode: "none", "waiting" or "kept"
          excluded, downloaded,   \* the torrent row
          asked,      \* the open confirmation: "no", "drop" or "replace"
          shown,      \* the attempts whose file it counted
          shownCopy,  \* it counted the copy
          drop,       \* "idle" or "trashing"
          plan,       \* the attempts whose file the answer still trashes
          planCopy,   \* it still trashes the copy
          left,       \* the answer says that something stays
          queueing,   \* strawman ONE_TURN = FALSE: abandoned, not queued yet
          bad,        \* something was trashed that never may be
          beyond,     \* a file was trashed that the confirmation did not count
          falseDone,  \* the drop said done with a download left in its folder
          silent,     \* an answer said done with a counted file not trashed
          waited,     \* a drop stopped over a file the listing left out
          spared      \* a replace left what an earlier download kept

row == <<excluded, downloaded>>
cloud == <<root, recorded, unlisted, stray, owner, moved, runs, hidden>>
page == <<asked, shown, shownCopy>>
answer == <<drop, plan, planCopy, left, queueing>>
seen == <<bad, beyond, falseDone, silent, waited, spared>>
vars == <<att, cloud, used, kept, filled, copy, row, page, answer, seen>>

Newest == IF att[2] # "none" THEN 2 ELSE 1
Unfinished == {a \in Attempts : att[a] \in {"inventorying", "abandoned"}}
Finished == {a \in Attempts : att[a] = "complete"}
Listed(a) == root[a] /\ ~unlisted[a]
Files(a) == Listed(a) \/ stray[a] = "listed" \/ owner[a]
Provable(a) == ~moved[a] /\ ~runs[a] /\ ~used[a]
Counted(a) == a \in shown \/ ~CONFIRMED_ONLY
CopyCounted == shownCopy \/ ~CONFIRMED_ONLY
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
InLibrary == filled \/ \E a \in Attempts : used[a]
Unwanted == excluded /\ ~InLibrary
\* Counted files still in the inbox; the second: that the answer now planned leaves there.
CountedLeft == (\E a \in shown : root[a]) \/ (shownCopy /\ copy # "none")
CountedKept == (\E a \in shown \ plan' : root[a]) \/ (shownCopy /\ copy # "none" /\ ~planCopy')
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
  /\ filled \in {FALSE, att[1] = "complete"} /\ copy = "none"
  /\ excluded = FALSE /\ downloaded = TRUE
  /\ asked = "no" /\ shown = {} /\ shownCopy = FALSE
  /\ drop = "idle" /\ plan = {} /\ planCopy = FALSE /\ left = FALSE /\ queueing = FALSE
  /\ bad = FALSE /\ beyond = FALSE /\ falseDone = FALSE /\ silent = FALSE /\ waited = FALSE /\ spared = FALSE

\* The page counts every video of a finished download and, of an unfinished
\* one, the file if an inventory saw it.
AskDrop ==
  /\ Idle /\ asked = "no" /\ (Stopped \/ Waiting)
  /\ asked' = "drop"
  /\ \E s \in SUBSET {a \in Unfinished : root[a]} :
       shown' = s \cup {a \in Finished : root[a] /\ ~used[a]}
  /\ shownCopy' = (copy # "none")
  /\ UNCHANGED <<att, cloud, used, kept, filled, copy, row, answer, seen>>

AskReplace ==
  /\ Idle /\ asked = "no" /\ Waiting
  /\ asked' = "replace" /\ shown' = {a \in {Newest} : root[a]} /\ shownCopy' = (copy = "waiting")
  /\ UNCHANGED <<att, cloud, used, kept, filled, copy, row, answer, seen>>

Cancel ==
  /\ Idle /\ asked # "no"
  /\ asked' = "no" /\ shown' = {} /\ shownCopy' = FALSE
  /\ UNCHANGED <<att, cloud, used, kept, filled, copy, row, answer, seen>>

PressDrop ==
  /\ Idle /\ asked = "drop" /\ ~Unsure
  /\ planCopy' = (copy # "none" /\ CopyCounted)
  /\ IF ROOT_CHECKED
       THEN /\ plan' = {a \in Attempts : Takes(a)}
            /\ left' = ((REPORTS /\ CountedKept) \/ \E a \in Unfinished :
                 /\ Files(a) \/ moved[a] \/ (runs[a] /\ ~hidden)
                 /\ \/ ~Provable(a) \/ owner[a] \/ (Listed(a) /\ ~Counted(a))
                    \/ (stray[a] = "listed" /\ TAKES # "root"))
       ELSE /\ plan' = {a \in Unfinished : Files(a)} \cup {a \in Finished : Takes(a)}
            /\ left' = (REPORTS /\ CountedKept)
  /\ att' = IF ABANDON_FIRST THEN Abandoned ELSE att
  /\ drop' = "trashing"
  /\ UNCHANGED <<cloud, used, kept, filled, copy, row, page, queueing, seen>>

\* A file or task a list leaves out may still be there: nothing changes.
PressDropWaits ==
  /\ Idle /\ asked = "drop" /\ Unsure
  /\ waited' = TRUE /\ asked' = "no" /\ shown' = {} /\ shownCopy' = FALSE
  /\ UNCHANGED <<att, cloud, used, kept, filled, copy, row, answer, bad, beyond, falseDone, silent, spared>>

\* Without the trash nothing in the cloud is written, and no list or read
\* that fails or leaves something out stops it.
PressKeepFiles ==
  /\ Idle /\ asked = "drop"
  /\ att' = Abandoned /\ downloaded' = TRUE
  /\ kept' = [a \in Attempts |-> kept[a] \/ a \in Finished]
  /\ copy' = IF copy = "waiting" THEN "kept" ELSE copy
  /\ excluded' = (excluded \/ ~InLibrary)
  /\ asked' = "no" /\ shown' = {} /\ shownCopy' = FALSE
  /\ UNCHANGED <<cloud, used, filled, answer, seen>>

\* The picked episodes are swapped apart (LedgerSwap); this is the rest.
PressReplace ==
  /\ Idle /\ asked = "replace"
  /\ plan' = {a \in Finished : Takes(a)}
  /\ planCopy' = (BY_FILE /\ copy = "waiting" /\ CopyCounted)
  /\ left' = (REPORTS /\ CountedKept)
  /\ drop' = "trashing"
  /\ UNCHANGED <<att, cloud, used, kept, filled, copy, row, page, queueing, seen>>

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
  /\ UNCHANGED <<att, recorded, unlisted, moved, runs, hidden, used, kept, filled, copy, row, page, drop, planCopy,
                 left, queueing, falseDone, silent, waited, spared>>

TrashCopyTaken ==
  /\ drop = "trashing" /\ planCopy
  /\ copy' = "none" /\ planCopy' = FALSE
  /\ bad' = (bad \/ (asked = "replace" /\ copy = "kept"))
  /\ beyond' = (beyond \/ ~shownCopy)
  /\ UNCHANGED <<att, cloud, used, kept, filled, row, page, drop, plan, left, queueing, falseDone, silent, waited,
                 spared>>

\* The answer ends and says that the trash did not go through.
Stops ==
  /\ drop' = "idle" /\ plan' = {} /\ planCopy' = FALSE /\ left' = FALSE
  /\ asked' = "no" /\ shown' = {} /\ shownCopy' = FALSE

\* PikPak refuses the trash, or takes it and it never reads back.
TrashLost(a) ==
  /\ drop = "trashing" /\ a \in plan
  /\ root' \in {root, [root EXCEPT ![a] = FALSE]}
  /\ IF READ_BACK
       THEN Stops
       ELSE /\ plan' = plan \ {a} /\ UNCHANGED <<drop, planCopy, left, page>>
  /\ UNCHANGED <<att, recorded, unlisted, stray, owner, moved, runs, hidden, used, kept, filled, copy, row, queueing,
                 seen>>

TrashCopyLost ==
  /\ drop = "trashing" /\ planCopy
  /\ copy' \in {copy, "none"}
  /\ IF READ_BACK
       THEN Stops
       ELSE /\ planCopy' = FALSE /\ UNCHANGED <<drop, plan, left, page>>
  /\ UNCHANGED <<att, cloud, used, kept, filled, row, queueing, seen>>

CommitDrop ==
  /\ drop = "trashing" /\ asked = "drop" /\ plan = {} /\ ~planCopy
  /\ att' = Abandoned
  /\ excluded' = (excluded \/ ~InLibrary)
  /\ downloaded' = TRUE
  /\ Stops
  /\ falseDone' = (falseDone \/ (~left /\ \E a \in Unfinished : root[a] \/ runs[a]))
  /\ silent' = (silent \/ (~left /\ CountedLeft))
  /\ UNCHANGED <<cloud, used, kept, filled, copy, queueing, bad, beyond, waited, spared>>

CommitReplace ==
  /\ drop = "trashing" /\ asked = "replace" /\ plan = {} /\ ~planCopy
  /\ used' = [used EXCEPT ![Newest] = TRUE]
  /\ spared' = (spared \/ \E a \in Finished : kept[a] /\ root[a])
  /\ silent' = (silent \/ (~left /\ CountedLeft))
  /\ Stops
  /\ UNCHANGED <<att, cloud, kept, filled, copy, row, queueing, bad, beyond, falseDone, waited>>

Redownload ==
  /\ Idle /\ asked = "no" /\ (Stopped \/ Unwanted)
  /\ att' = Abandoned
  /\ IF ONE_TURN
       THEN /\ excluded' = FALSE /\ downloaded' = FALSE /\ UNCHANGED queueing
       ELSE /\ queueing' = TRUE /\ UNCHANGED row
  /\ UNCHANGED <<cloud, used, kept, filled, copy, page, drop, plan, planCopy, left, seen>>

\* A pack that arrived whole, downloaded again from the Torrents list.
RedownloadListed ==
  /\ Idle /\ asked = "no" /\ att[1] = "complete" /\ att[2] = "none" /\ downloaded
  /\ excluded' = FALSE /\ downloaded' = FALSE
  /\ UNCHANGED <<att, cloud, used, kept, filled, copy, page, answer, seen>>

QueueAfterAbandon ==
  /\ queueing
  /\ excluded' = FALSE /\ downloaded' = FALSE /\ queueing' = FALSE
  /\ UNCHANGED <<att, cloud, used, kept, filled, copy, page, drop, plan, planCopy, left, seen>>

\* The process dies: the steps not committed are gone.
Crash ==
  /\ drop = "trashing" \/ queueing
  /\ Stops /\ queueing' = FALSE
  /\ UNCHANGED <<att, cloud, used, kept, filled, copy, row, seen>>

\* A confirmation open since before it answers "changed": it is closed here.
Dispatch ==
  /\ ~downloaded /\ ~excluded /\ Idle
  /\ att[2] = "none" /\ att[1] # "inventorying"
  /\ att' = [att EXCEPT ![2] = "inventorying"]
  /\ runs' = [runs EXCEPT ![2] = TRUE]
  /\ downloaded' = TRUE
  /\ asked' = "no" /\ shown' = {} /\ shownCopy' = FALSE
  /\ UNCHANGED <<root, recorded, unlisted, stray, owner, moved, hidden, used, kept, filled, copy, excluded, answer,
                 seen>>

\* PikPak ends a task: part of the pack, or (inventoried) all of it. The
\* inventory records the file, or cannot (a name the manifest does not have).
TaskEnds(a) ==
  /\ runs[a]
  /\ runs' = [runs EXCEPT ![a] = FALSE]
  /\ hidden' = IF a = Newest THEN FALSE ELSE hidden
  /\ root' = [root EXCEPT ![a] = TRUE]
  /\ recorded' \in {[recorded EXCEPT ![a] = r] : r \in Records}
  /\ \/ UNCHANGED <<att, copy>>
     \/ /\ att[a] = "inventorying" /\ drop = "idle" /\ asked = "no" /\ att' = [att EXCEPT ![a] = "complete"]
        /\ copy' = IF filled /\ a = 2 THEN "waiting" ELSE copy
  /\ UNCHANGED <<unlisted, stray, owner, moved, used, kept, filled, row, page, answer, seen>>

\* PikPak lists an abandoned download's task as running again.
TaskResumes(a) ==
  /\ att[a] = "abandoned" /\ ~runs[a] /\ drop = "idle"
  /\ runs' = [runs EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, recorded, unlisted, stray, owner, moved, hidden, used, kept, filled, copy, row, page,
                 answer, seen>>

\* The task list leaves out a task that still writes, for less than
\* TASK_GONE_PATIENCE, or shows it again.
TaskHides ==
  /\ att[Newest] = "inventorying" /\ runs[Newest] /\ drop = "idle"
  /\ hidden' = ~hidden
  /\ UNCHANGED <<att, root, recorded, unlisted, stray, owner, moved, runs, used, kept, filled, copy, row, page,
                 answer, seen>>

OwnerDrops(a) ==
  /\ att[a] # "none" /\ ~owner[a]
  /\ owner' = [owner EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, recorded, unlisted, stray, moved, runs, hidden, used, kept, filled, copy, row, page,
                 answer, seen>>

\* A file of the owner's under the root; listings may leave it out too.
OwnerDropsUnderRoot(a) ==
  /\ att[a] # "none" /\ stray[a] = "none"
  /\ stray' \in {[stray EXCEPT ![a] = s] : s \in {"listed", "hidden"}}
  /\ UNCHANGED <<att, root, recorded, unlisted, owner, moved, runs, hidden, used, kept, filled, copy, row, page,
                 answer, seen>>

\* The owner deletes or moves the download's file out of its folder.
OwnerTakes(a) ==
  /\ att[a] # "none" /\ root[a] /\ ~runs[a]
  /\ root' = [root EXCEPT ![a] = FALSE] /\ unlisted' = [unlisted EXCEPT ![a] = FALSE]
  /\ UNCHANGED <<att, recorded, stray, owner, moved, runs, hidden, used, kept, filled, copy, row, page, answer, seen>>

\* In another tab the owner sets the copy aside.
OwnerKeepsCopy ==
  /\ copy = "waiting" /\ drop = "idle"
  /\ copy' = "kept"
  /\ UNCHANGED <<att, cloud, used, kept, filled, row, page, answer, seen>>

\* A listing starts or stops leaving the download's file out.
Omits(a) ==
  /\ a \in Unfinished /\ root[a] /\ drop = "idle"
  /\ unlisted' = [unlisted EXCEPT ![a] = ~unlisted[a]]
  /\ UNCHANGED <<att, root, recorded, stray, owner, moved, runs, hidden, used, kept, filled, copy, row, page, answer,
                 seen>>

OwnerMoves(a) ==
  /\ att[a] # "none" /\ ~moved[a]
  /\ moved' = [moved EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, recorded, unlisted, stray, owner, runs, hidden, used, kept, filled, copy, row, page,
                 answer, seen>>

\* The version center puts a video of a complete download into the library:
\* a replace, a switch, a place or a legacy-fill, a dropped pack's too.
OwnerUses(a) ==
  /\ att[a] = "complete" /\ root[a] /\ ~used[a] /\ drop = "idle"
  /\ used' = [used EXCEPT ![a] = TRUE]
  /\ root' = [root EXCEPT ![a] = FALSE]
  /\ excluded' = (excluded /\ ~USE_LIFTS)
  /\ UNCHANGED <<att, recorded, unlisted, stray, owner, moved, runs, hidden, kept, filled, copy, downloaded, page,
                 answer, seen>>

Next ==
  \/ AskDrop \/ AskReplace \/ Cancel \/ PressDrop \/ PressDropWaits \/ PressKeepFiles \/ PressReplace
  \/ TrashCopyTaken \/ TrashCopyLost \/ CommitDrop \/ CommitReplace \/ Redownload \/ RedownloadListed
  \/ QueueAfterAbandon \/ Crash \/ Dispatch \/ TaskHides \/ OwnerKeepsCopy
  \/ \E a \in Attempts :
       \/ TrashTaken(a) \/ TrashLost(a) \/ TaskEnds(a) \/ TaskResumes(a)
       \/ OwnerDrops(a) \/ OwnerDropsUnderRoot(a) \/ OwnerTakes(a) \/ Omits(a) \/ OwnerMoves(a) \/ OwnerUses(a)

(* Rules *)
OnlyOwnDownloadTrashed == ~bad
TrashedIsConfirmed == ~beyond
ConfirmedTrashedOrSaid == ~silent
DoneMeansTrashed == ~falseDone
OneLiveAttempt == Cardinality({a \in Attempts : att[a] = "inventorying"}) <= 1
\* The pack is never left with nothing queued, nothing running, not dropped and
\* nothing left to answer: it would be gone from the page for good. One with a
\* video in the library is left to the episode views.
NeverStuck == ~(Idle /\ ~excluded /\ downloaded /\ att[Newest] = "abandoned" /\ ~InLibrary)
\* The homepage counts an episode that plays an excluded torrent's video as
\* never done.
UsedIsWanted == ~(excluded /\ InLibrary)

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
\* A replace that trashed the copy of a video the pack already plays.
NeverTrashedCopy == ~(drop = "trashing" /\ asked = "replace" /\ shownCopy /\ copy = "none")
\* A replace that says a counted file stays.
NeverSaidLeft == ~(drop = "trashing" /\ asked = "replace" /\ left)
=============================================================================
