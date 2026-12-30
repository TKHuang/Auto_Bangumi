---------------------------- MODULE LedgerPack ----------------------------
(* The owner's answers to a collection (pack) (services/pack_actions.py):
   pack_drop with the trash or without it, pack_replace of some episodes and
   pack_redownload, and the trash of what a given-up download left in the
   inbox (services/inbox_leftovers.py), with a crash after any step.

   Each download of the pack is an attempt with its own inbox folder a/<id>;
   root[a] is what it left there that no picked episode uses, ledger[a] what
   the ledger and the attempt's note say of it. The confirmation counts files
   (shown) and the answer sends exactly those. Drop reads each unfinished
   download's folder (services/inbox_survey.py) and then, in one queue turn,
   abandons the unfinished attempts, excludes the torrent and opens the ops
   (one PURGE, a REJECT per waiting release) of the counted files proven the
   download's: owed. Nothing is trashed before that turn. The ops run after it
   and on every tick, whatever stops the request. Replace opens the ops of the
   counted files of the newest download alone. Redownload abandons, lifts the
   exclusion and queues the row in one turn; the dispatch then starts a new
   attempt.

   filled: the tidy put a video of the first download in an episode that had
   none, so that episode plays the pack's own. The same pack downloaded again,
   whole, brings a second copy of that video, which waits beside it (copy).
   Its op is decided like every other and is not followed apart.

   Around them the owner may drop a file into a folder (beside the task's root
   or under it), rename or move a folder, take the download's file out, or put
   a completed download's video into the library; no list and no read may show
   a file for a while, the owner's too; the task list may leave out a task that
   still writes; a file may arrive after the page was read.

   Left out: a trash PikPak refuses, which stops its op for the owner
   (LedgerSwap); what a task writes beside a file an op already took by its ID;
   a card deleted with its files kept, whose files are listed like those of an
   abandoned download (test_pack_decision.py); a listing PikPak calls complete
   that leaves out a file nothing ever saw; what the owner moves away between
   the turn that decides and the end of its op, which the answer names too
   (test_one_ownership.py).

   A download may be given up before its folder was read in full, or write on
   after it: the tick looks at the folder until one look read all of it after
   the task stopped (InboxLeftovers.look_over). LookOver of a moved folder is
   also what the cleanup of finished folders does
   (InboxService.clean_inbox_folders).

   WAITS_FOR_OPS: no answer about the whole pack is offered or taken while an
   op holds some of it (Pack.ops; b28a2147 let an op that takes a file away
   pass). QUEUED_SHOWN: a pack queued again is on the page whatever became of
   its download before (b28a2147 showed it only after an abandoned one).
   LETS_GO: the first look at a folder the owner took lets go of what the
   ledger had there (b28a2147 recorded and listed its files on). PROVES_LATER:
   a root the task named and nothing had read when its download was given up
   still proves the files under it once a look reads it (b28a2147 took them for
   the owner's for good). That a look at a folder the owner took is the last
   one is not here: a look that changes nothing is no step
   (test_pack_and_inbox_answers.py).
   ONE_RULE: only the one file of a manifest entry under the task's root is the
   download's (own_files; 1e85c133 took each file whose name and size fit, a
   second one and one beside the root too). LOOKS: the tick's look (1e85c133
   had none). NAMES_MOVED: the answer names a counted file the owner moved away
   since (1e85c133 said done). OWN_FOLDER: a folder the owner renamed is theirs
   (1e85c133 trashed what the ledger had recorded in it).
   DECIDE_FIRST: the turn that decides comes before any trash (f580ef1b
   trashed file by file, and wrote what it did only at the end: C9). LISTS: the
   page lists what a given-up download left (f580ef1b did not: C13).
   READ_BACK: an op ends only once a read shows the file gone (strawman: a
   trash that was sent is taken for done).
   CONFIRMED_ONLY: only the counted files are trashed (e4e083d1 worked out its
   own set). BY_FILE: replace takes each counted file, whatever its episode
   plays (afbf84d3 passed over an episode that plays the pack's own video).
   REPORTS: the answer names each counted file it does not trash (afbf84d3
   said done). ROOT_CHECKED: only in a folder still the attempt's, with no task
   running, nothing of it in use. TAKES: "files", each file by its own ID;
   "root_if_proven" (e4e083d1), the root when every listed file is proven;
   "root" (327f8def), the root whatever is under it. VERIFY: a counted file the
   ledger did not record and nothing shows stops the drop while it may be there
   (327f8def took it for gone); one it recorded goes by its ID all the same.
   VERIFY_TASK: a task the list leaves out stops the drop too. ONE_TURN:
   redownload abandons and queues in one turn. USE_LIFTS: a video of a dropped
   pack that goes into the library lifts the exclusion (5f8e5abc: a
   legacy-fill did not). *)
EXTENDS Naturals, FiniteSets

CONSTANTS DECIDE_FIRST, LISTS, READ_BACK, CONFIRMED_ONLY, BY_FILE, REPORTS, ROOT_CHECKED, TAKES, VERIFY, VERIFY_TASK,
          ONE_TURN, USE_LIFTS, ONE_RULE, LOOKS, NAMES_MOVED, OWN_FOLDER, WAITS_FOR_OPS, QUEUED_SHOWN, LETS_GO,
          PROVES_LATER

Attempts == {1, 2}

VARIABLES att,        \* att[a]: "none", "inventorying", "complete" or "abandoned"
          root,       \* root[a]: the download's file is "here" in folder a, "trashed" by us, or "no" longer there;
                      \*   "away": the owner moved it out while a confirmation counts it
          ledger,     \* ledger[a]: "none", "unseen" (nothing ever saw it), "late" (it came after the tick's last
                      \*   look), "noted" (seen, not recorded), "inbox", "trash" (by us) or "out" (gone, moved out,
                      \*   the owner's with its folder, or in the library). PROVES_LATER = FALSE: "unproven" (unseen,
                      \*   its root let go of) and "theirs" (listed as the owner's)
          owed,       \* the attempts whose file an op of the ledger takes away
          unlisted,   \* unlisted[a]: no listing and no read shows it now
          stray,      \* stray[a]: a file of the owner's under the task's root: "none", "listed" or "hidden"
          owner,      \* owner[a]: a file of the owner's is in folder a, beside the root
          moved,      \* moved[a]: folder a was renamed or left the inbox
          runs,       \* runs[a]: the task of a still writes
          again,      \* again[a]: it was read as stopped before, and resumed
          hidden,     \* the task list leaves out the newest attempt's running task
          used,       \* used[a]: a video of a is in the library
          kept,       \* kept[a]: the owner set the videos of a aside
          filled,     \* an episode plays the first download's video
          copy,       \* the second download's video of that episode: "none", "waiting" or "kept"
          excluded, downloaded,   \* the torrent row
          asked,      \* the open confirmation: "no", "drop" or "replace"
          shown,      \* the attempts whose file it counted
          shownCopy,  \* it counted the copy
          plan,       \* DECIDE_FIRST = FALSE: the attempts whose file the running answer still trashes
          trashing,   \* DECIDE_FIRST = FALSE: a drop is between its first trash and its one turn
          queueing,   \* ONE_TURN = FALSE: abandoned, not queued yet
          bad,        \* something is trashed that never may be
          beyond,     \* a file is trashed that the confirmation did not count
          falseDone,  \* the drop said done with a download left in its folder
          silent,     \* an answer said done with a counted file not taken
          early       \* an answer about the whole pack was taken while an op held some of it

row == <<excluded, downloaded>>
folders == <<stray, owner, moved>>
tasks == <<runs, again, hidden>>
page == <<asked, shown, shownCopy>>
answer == <<plan, trashing, queueing>>
judged == <<bad, beyond, falseDone, silent>>
seen == <<judged, early>>
vars == <<att, root, ledger, owed, unlisted, folders, tasks, used, kept, filled, copy, row, page, answer, seen>>

Newest == IF att[2] # "none" THEN 2 ELSE 1
Unfinished == {a \in Attempts : att[a] \in {"inventorying", "abandoned"}}
Finished == {a \in Attempts : att[a] = "complete"}
Known(a) == ledger[a] \in {"noted", "inbox"}
Here(a) == root[a] = "here" /\ a \notin owed
Listed(a) == Here(a) /\ ~unlisted[a]
Provable(a) == ~moved[a] /\ ~runs[a] /\ ~used[a]
Counted(a) == a \in shown \/ ~CONFIRMED_ONLY
CopyCounted == shownCopy \/ ~CONFIRMED_ONLY
\* The files the decision takes: a recorded one by its ID, also while nothing shows it.
Takes(a) ==
  IF a \in Finished THEN Here(a) /\ ~used[a] /\ Counted(a)
  ELSE a \in Unfinished
       /\ (Provable(a) \/ (~ROOT_CHECKED /\ (Here(a) \/ stray[a] = "listed" \/ owner[a])))
       /\ \/ Here(a) /\ (Listed(a) \/ ledger[a] = "inbox") /\ Counted(a)
          \/ TAKES = "root" /\ stray[a] = "listed"
          \/ ~ROOT_CHECKED
TakesStray(a) ==
  a \in Unfinished /\ \/ TAKES = "root"
                      \/ TAKES = "root_if_proven" /\ stray[a] = "hidden"
                      \/ ~ONE_RULE /\ stray[a] = "listed"
\* What may be there though nothing shows it, and nothing tells which file it is.
Unsure ==
  \/ VERIFY /\ \E a \in Unfinished :
       Here(a) /\ unlisted[a] /\ (ledger[a] \in {"unseen", "late"} \/ (ledger[a] = "noted" /\ Counted(a)))
  \/ VERIFY_TASK /\ hidden
Stopped == ~excluded /\ att[Newest] = "inventorying" /\ (~runs[Newest] \/ hidden)
Waiting == ~excluded /\ att[Newest] = "complete" /\ ~kept[Newest] /\ ~used[Newest]
InLibrary == filled \/ \E a \in Attempts : used[a]
Unwanted == excluded /\ ~InLibrary
Abandoned == [a \in Attempts |-> IF att[a] = "inventorying" THEN "abandoned" ELSE att[a]]
\* What the reads of the unfinished downloads' folders tell the ledger (take_in).
TakenIn == [a \in Attempts |->
  IF a \notin Unfinished \/ a \in owed THEN ledger[a]
  ELSE IF LETS_GO /\ moved[a] THEN IF ledger[a] \in {"late", "trash"} THEN ledger[a] ELSE "out"
  ELSE IF Listed(a) THEN IF ledger[a] \in {"unproven", "theirs"} THEN "theirs" ELSE "inbox"
  ELSE IF Known(a) /\ (root[a] # "here" \/ (~VERIFY /\ ledger[a] = "noted")) THEN "out"
  ELSE ledger[a]]
\* What the ledger says of a download given up unread.
LetGoOf(l) == IF PROVES_LATER THEN l
              ELSE [a \in Attempts |-> IF att[a] = "inventorying" /\ l[a] = "unseen" THEN "unproven" ELSE l[a]]
Free == owed = {} \/ ~WAITS_FOR_OPS
Decides == Free /\ early' = (early \/ owed # {})
Idle == ~trashing /\ ~queueing
NoPage == asked' = "no" /\ shown' = {} /\ shownCopy' = FALSE

Init ==
  /\ att \in {[a \in Attempts |-> IF a = 1 THEN s ELSE "none"] : s \in {"inventorying", "complete"}}
  /\ root = [a \in Attempts |-> IF a = 1 THEN "here" ELSE "no"]
  /\ ledger \in {[a \in Attempts |-> IF a = 1 THEN l ELSE "none"] : l \in {"noted", "inbox"}}
  /\ att[1] = "complete" => ledger[1] = "inbox"
  /\ owed = {}
  /\ unlisted = [a \in Attempts |-> FALSE] /\ stray = [a \in Attempts |-> "none"]
  /\ owner = [a \in Attempts |-> FALSE] /\ moved = [a \in Attempts |-> FALSE]
  /\ runs = [a \in Attempts |-> FALSE] /\ again = [a \in Attempts |-> FALSE] /\ hidden = FALSE
  /\ used = [a \in Attempts |-> FALSE] /\ kept = [a \in Attempts |-> FALSE]
  /\ filled \in {FALSE, att[1] = "complete"} /\ copy = "none"
  /\ excluded = FALSE /\ downloaded = TRUE
  /\ asked = "no" /\ shown = {} /\ shownCopy = FALSE
  /\ plan = {} /\ trashing = FALSE /\ queueing = FALSE
  /\ bad = FALSE /\ beyond = FALSE /\ falseDone = FALSE /\ silent = FALSE /\ early = FALSE

\* The page counts every video of a finished download and, of an unfinished
\* one, the file if an inventory saw it.
AskDrop ==
  /\ Idle /\ asked = "no" /\ Free /\ (Stopped \/ Waiting)
  /\ asked' = "drop"
  /\ \E s \in SUBSET {a \in Unfinished : Here(a) /\ Known(a)} :
       shown' = s \cup {a \in Finished : Here(a) /\ ~used[a]}
  /\ shownCopy' = (copy # "none")
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, folders, tasks, used, kept, filled, copy, row, answer, seen>>

AskReplace ==
  /\ Idle /\ asked = "no" /\ Waiting
  /\ asked' = "replace" /\ shown' = {a \in {Newest} : Here(a)} /\ shownCopy' = (copy = "waiting")
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, folders, tasks, used, kept, filled, copy, row, answer, seen>>

\* The owner closes it, or a drop answers that something cannot be told yet.
Cancel ==
  /\ Idle /\ asked # "no"
  /\ NoPage
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, folders, tasks, used, kept, filled, copy, row, answer, seen>>

\* What is wrong with taking the files of P, and with what the answer then says.
Judge(P, copyGoes) ==
  /\ bad' = (bad \/ \E a \in P :
       \/ used[a] \/ runs[a] \/ (asked = "replace" /\ kept[a])
       \/ (~ROOT_CHECKED /\ a \in Unfinished /\ (owner[a] \/ moved[a] \/ stray[a] # "none"))
       \/ (~ONE_RULE /\ a \in Unfinished /\ owner[a])
       \/ (stray[a] # "none" /\ TakesStray(a)))
  /\ beyond' = (beyond \/ \E a \in P : root[a] = "here" /\ a \notin shown)
  /\ LET stays == (\E a \in shown \ P : Here(a)) \/ (shownCopy /\ copy # "none" /\ ~copyGoes)
         movedAway == \E a \in shown \ P : root[a] = "away"
         countedStays == stays \/ movedAway
         folderSaid == ROOT_CHECKED /\ \E a \in Unfinished :
           \/ moved[a] /\ (Here(a) \/ owner[a] \/ stray[a] = "listed")
           \/ runs[a] /\ ~hidden
           \/ owner[a] \/ (stray[a] = "listed" /\ TAKES # "root")
           \/ (Listed(a) \/ (VERIFY /\ Here(a) /\ Known(a))) /\ a \notin P
         left == (REPORTS /\ (stays \/ (NAMES_MOVED /\ movedAway))) \/ (asked = "drop" /\ folderSaid)
     IN /\ silent' = (silent \/ (~left /\ countedStays))
        /\ falseDone' = (falseDone \/ (asked = "drop" /\ ~left
                                       /\ \E a \in Unfinished : (Here(a) /\ a \notin P) \/ runs[a]))

\* One turn decides everything; the cloud is untouched.
DropDecides ==
  /\ DECIDE_FIRST /\ Idle /\ asked = "drop" /\ ~Unsure /\ Decides
  /\ LET P == {a \in Attempts : Takes(a)}
         copyGoes == copy # "none" /\ CopyCounted
     IN /\ Judge(P, copyGoes)
        /\ owed' = owed \cup {a \in P : root[a] = "here"}
        /\ copy' = IF copyGoes THEN "none" ELSE copy
  /\ ledger' = TakenIn
  /\ att' = Abandoned /\ excluded' = (excluded \/ ~InLibrary) /\ downloaded' = TRUE
  /\ NoPage
  /\ UNCHANGED <<root, unlisted, folders, tasks, used, kept, filled, answer>>

\* f580ef1b: the files go first, the turn that records it comes last.
DropTrashes ==
  /\ ~DECIDE_FIRST /\ Idle /\ asked = "drop" /\ ~Unsure /\ Decides
  /\ LET P == {a \in Attempts : Takes(a)}
         copyGoes == copy # "none" /\ CopyCounted
     IN /\ Judge(P, copyGoes)
        /\ plan' = {a \in P : root[a] = "here"}
        /\ copy' = IF copyGoes THEN "none" ELSE copy
  /\ trashing' = TRUE
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, folders, tasks, used, kept, filled, row, page, queueing>>

TrashTaken(a) ==
  /\ trashing /\ a \in plan
  /\ root' = [root EXCEPT ![a] = IF root[a] = "here" THEN "trashed" ELSE root[a]]
  /\ plan' = plan \ {a}
  /\ UNCHANGED <<att, ledger, owed, unlisted, folders, tasks, used, kept, filled, copy, row, page, trashing, queueing,
                 seen>>

DropCommits ==
  /\ trashing /\ plan = {}
  /\ ledger' = [a \in Attempts |-> IF root[a] = "trashed" THEN "trash" ELSE TakenIn[a]]
  /\ root' = [a \in Attempts |-> IF root[a] = "trashed" THEN "no" ELSE root[a]]
  /\ att' = Abandoned /\ excluded' = (excluded \/ ~InLibrary) /\ downloaded' = TRUE
  /\ trashing' = FALSE /\ NoPage
  /\ UNCHANGED <<owed, unlisted, folders, tasks, used, kept, filled, copy, plan, queueing, seen>>

\* Without the trash nothing in the cloud is written, and no list or read
\* that fails or leaves something out stops it.
KeepFiles ==
  /\ Idle /\ asked = "drop" /\ Decides
  /\ att' = Abandoned /\ downloaded' = TRUE
  /\ ledger' \in {LetGoOf(ledger), TakenIn}
  /\ kept' = [a \in Attempts |-> kept[a] \/ a \in Finished]
  /\ copy' = IF copy = "waiting" THEN "kept" ELSE copy
  /\ excluded' = (excluded \/ ~InLibrary)
  /\ NoPage
  /\ UNCHANGED <<root, owed, unlisted, folders, tasks, used, filled, answer, judged>>

\* The picked episodes are swapped apart (LedgerSwap); this is the turn that
\* decides about the rest.
ReplaceDecides ==
  /\ Idle /\ asked = "replace"
  /\ LET P == {a \in Finished : Takes(a)}
         copyGoes == BY_FILE /\ copy = "waiting" /\ CopyCounted
     IN /\ Judge(P, copyGoes)
        /\ owed' = owed \cup P
        /\ copy' = IF copyGoes THEN "none" ELSE copy
  /\ used' = [used EXCEPT ![Newest] = TRUE]
  /\ NoPage
  /\ UNCHANGED <<att, root, ledger, unlisted, folders, tasks, kept, filled, row, answer, early>>

\* The tick reads the folder of a download given up; the ledger and the note
\* take in what it shows. It looks no more once one look read all of it after
\* the task stopped, so never at what comes "late"; and what the ledger has in
\* the trash it never takes back into the inbox.
LookOver(a) ==
  /\ LOOKS /\ Idle /\ att[a] = "abandoned" /\ ledger[a] \notin {"late", "trash"} /\ TakenIn[a] # ledger[a]
  /\ ledger' = [ledger EXCEPT ![a] = TakenIn[a]]
  /\ UNCHANGED <<att, root, owed, unlisted, folders, tasks, used, kept, filled, copy, row, page, answer, seen>>

\* The owner trashes what a given-up download left, from the page's list. The
\* folder is read first, and one the ledger did not record is proven.
TrashLeftover(a) ==
  /\ LISTS /\ Idle /\ asked = "no"
  /\ att[a] = "abandoned" /\ a \notin owed /\ Provable(a)
  /\ ledger[a] = "inbox" \/ (ledger[a] = "noted" /\ Listed(a))
  /\ owed' = owed \cup {a} /\ ledger' = [ledger EXCEPT ![a] = "inbox"]
  /\ UNCHANGED <<att, root, unlisted, folders, tasks, used, kept, filled, copy, row, page, answer, seen>>

\* The op trashes the file by its ID once a read shows it in its folder; its
\* answer may be lost, and the next pass reads it again.
OpTrashes(a) ==
  /\ a \in owed /\ root[a] = "here" /\ ~unlisted[a] /\ (~moved[a] \/ ~OWN_FOLDER)
  /\ bad' = (bad \/ moved[a])
  /\ IF READ_BACK
       THEN root' = [root EXCEPT ![a] = "trashed"] /\ UNCHANGED <<owed, ledger>>
       ELSE /\ root' \in {root, [root EXCEPT ![a] = "no"]}
            /\ owed' = owed \ {a} /\ ledger' = [ledger EXCEPT ![a] = "trash"]
  /\ UNCHANGED <<att, unlisted, folders, tasks, used, kept, filled, copy, row, page, answer, beyond, falseDone,
                 silent, early>>

OpReadsItGone(a) ==
  /\ a \in owed /\ root[a] # "here"
  /\ ledger' = [ledger EXCEPT ![a] = IF root[a] = "trashed" THEN "trash" ELSE "out"]
  /\ root' = [root EXCEPT ![a] = "no"] /\ owed' = owed \ {a}
  /\ UNCHANGED <<att, unlisted, folders, tasks, used, kept, filled, copy, row, page, answer, seen>>

\* The owner renamed the folder or took it out of the inbox: the file is theirs.
OpLetsGo(a) ==
  /\ a \in owed /\ root[a] = "here" /\ moved[a]
  /\ ledger' = [ledger EXCEPT ![a] = "out"] /\ owed' = owed \ {a}
  /\ UNCHANGED <<att, root, unlisted, folders, tasks, used, kept, filled, copy, row, page, answer, seen>>

Redownload ==
  /\ Idle /\ asked = "no" /\ (Stopped \/ Unwanted) /\ Decides
  /\ att' = Abandoned
  /\ ledger' \in {LetGoOf(ledger), TakenIn}
  /\ IF ONE_TURN
       THEN /\ excluded' = FALSE /\ downloaded' = FALSE /\ UNCHANGED queueing
       ELSE /\ queueing' = TRUE /\ UNCHANGED row
  /\ UNCHANGED <<root, owed, unlisted, folders, tasks, used, kept, filled, copy, page, plan, trashing, judged>>

\* A pack that arrived whole, downloaded again from the Torrents list.
RedownloadListed ==
  /\ Idle /\ asked = "no" /\ att[1] = "complete" /\ att[2] = "none" /\ downloaded
  /\ excluded' = FALSE /\ downloaded' = FALSE
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, folders, tasks, used, kept, filled, copy, page, answer, seen>>

QueueAfterAbandon ==
  /\ queueing
  /\ excluded' = FALSE /\ downloaded' = FALSE /\ queueing' = FALSE
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, folders, tasks, used, kept, filled, copy, page, plan, trashing,
                 seen>>

\* The process dies: what is not committed is lost. An op is committed.
Crash ==
  /\ trashing \/ queueing
  /\ trashing' = FALSE /\ plan' = {} /\ queueing' = FALSE /\ NoPage
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, folders, tasks, used, kept, filled, copy, row, seen>>

\* A confirmation open since before it answers "changed": it is closed here.
Dispatch ==
  /\ ~downloaded /\ ~excluded /\ Idle
  /\ att[2] = "none" /\ att[1] # "inventorying"
  /\ att' = [att EXCEPT ![2] = "inventorying"]
  /\ runs' = [runs EXCEPT ![2] = TRUE]
  /\ downloaded' = TRUE
  /\ NoPage
  /\ UNCHANGED <<root, ledger, owed, unlisted, folders, again, hidden, used, kept, filled, copy, excluded, answer,
                 seen>>

\* PikPak ends a task: part of the pack, or (inventoried) all of it. The
\* inventory records the file, or cannot (a name the manifest does not have),
\* or its listing leaves it out. What an abandoned download still brings comes
\* before the tick's last look, but for a task that resumed.
TaskEnds(a) ==
  /\ runs[a]
  /\ runs' = [runs EXCEPT ![a] = FALSE] /\ again' = [again EXCEPT ![a] = FALSE]
  /\ hidden' = IF a = Newest THEN FALSE ELSE hidden
  /\ root' = [root EXCEPT ![a] = "here"]
  /\ \/ /\ att[a] = "inventorying" /\ ledger' \in {[ledger EXCEPT ![a] = l] : l \in {"unseen", "noted", "inbox"}}
        /\ UNCHANGED <<att, copy>>
     \/ /\ att[a] = "abandoned"
        /\ ledger' \in {[ledger EXCEPT ![a] = l] : l \in IF root[a] = "here" THEN {ledger[a]}
                                                        ELSE IF again[a] THEN {"unseen", "late"} ELSE {"unseen"}}
        /\ UNCHANGED <<att, copy>>
     \/ /\ att[a] = "inventorying" /\ Idle /\ asked = "no" /\ att' = [att EXCEPT ![a] = "complete"]
        /\ ledger' = [ledger EXCEPT ![a] = "inbox"]
        /\ copy' = IF filled /\ a = 2 THEN "waiting" ELSE copy
  /\ IF att'[a] = "complete"
       THEN stray' = [stray EXCEPT ![a] = "none"] /\ owner' = [owner EXCEPT ![a] = FALSE] /\ UNCHANGED moved
       ELSE UNCHANGED folders
  /\ UNCHANGED <<owed, unlisted, used, kept, filled, row, page, answer, seen>>

\* PikPak lists an abandoned download's task as running again.
TaskResumes(a) ==
  /\ att[a] = "abandoned" /\ ~runs[a] /\ a \notin owed /\ Idle
  /\ runs' = [runs EXCEPT ![a] = TRUE] /\ again' = [again EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, folders, hidden, used, kept, filled, copy, row, page, answer, seen>>

\* The task list leaves out a task that still writes, for less than
\* TASK_GONE_PATIENCE, or shows it again.
TaskHides ==
  /\ att[Newest] = "inventorying" /\ runs[Newest] /\ Idle
  /\ hidden' = ~hidden
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, folders, runs, again, used, kept, filled, copy, row, page, answer,
                 seen>>

\* Only in an unfinished download's folder: of a complete one the answers name
\* the ledger's files alone and never look at what else is there. One file of
\* the owner's per folder: every answer and rule asks only whether one is there.
OwnerDrops(a) ==
  /\ a \in Unfinished /\ ~owner[a] /\ stray[a] = "none"
  /\ owner' = [owner EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, stray, moved, tasks, used, kept, filled, copy, row, page, answer,
                 seen>>

\* A file of the owner's under the root; listings may leave it out too.
OwnerDropsUnderRoot(a) ==
  /\ a \in Unfinished /\ stray[a] = "none" /\ ~owner[a]
  /\ stray' \in {[stray EXCEPT ![a] = s] : s \in {"listed", "hidden"}}
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, owner, moved, tasks, used, kept, filled, copy, row, page, answer,
                 seen>>

\* The owner deletes the download's file or moves it out of its folder: told
\* apart only where an answer has to say so.
OwnerTakes(a) ==
  /\ att[a] # "none" /\ root[a] = "here" /\ ~runs[a]
  /\ root' \in {[root EXCEPT ![a] = r] : r \in IF a \in shown THEN {"no", "away"} ELSE {"no"}}
  /\ unlisted' = [unlisted EXCEPT ![a] = FALSE]
  /\ UNCHANGED <<att, ledger, owed, folders, tasks, used, kept, filled, copy, row, page, answer, seen>>

\* In another tab the owner sets the copy aside.
OwnerKeepsCopy ==
  /\ copy = "waiting" /\ Idle
  /\ copy' = "kept"
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, folders, tasks, used, kept, filled, row, page, answer, seen>>

\* Lists and reads start or stop leaving the download's file out.
Omits(a) ==
  /\ a \in Unfinished /\ root[a] = "here" /\ Idle
  /\ unlisted' = [unlisted EXCEPT ![a] = ~unlisted[a]]
  /\ UNCHANGED <<att, root, ledger, owed, folders, tasks, used, kept, filled, copy, row, page, answer, seen>>

OwnerMoves(a) ==
  /\ att[a] # "none" /\ ~moved[a]
  /\ moved' = [moved EXCEPT ![a] = TRUE]
  /\ UNCHANGED <<att, root, ledger, owed, unlisted, stray, owner, tasks, used, kept, filled, copy, row, page, answer,
                 seen>>

\* The version center puts a video of a complete download into the library:
\* a replace, a switch, a place or a legacy-fill, a dropped pack's too. An op
\* that takes the file away holds it.
OwnerUses(a) ==
  /\ att[a] = "complete" /\ Here(a) /\ ~used[a] /\ Idle
  /\ used' = [used EXCEPT ![a] = TRUE]
  /\ root' = [root EXCEPT ![a] = "no"] /\ ledger' = [ledger EXCEPT ![a] = "out"]
  /\ excluded' = (excluded /\ ~USE_LIFTS)
  /\ UNCHANGED <<att, owed, unlisted, folders, tasks, kept, filled, copy, downloaded, page, answer, seen>>

\* A wrong answer ends the run: what follows it tells nothing more.
Next ==
  /\ ~(bad \/ beyond \/ falseDone \/ silent \/ early)
  /\ \/ AskDrop \/ AskReplace \/ Cancel \/ DropDecides \/ DropTrashes \/ DropCommits \/ KeepFiles \/ ReplaceDecides
     \/ Redownload \/ RedownloadListed \/ QueueAfterAbandon \/ Crash \/ Dispatch \/ TaskHides \/ OwnerKeepsCopy
     \/ \E a \in Attempts :
          \/ TrashTaken(a) \/ LookOver(a) \/ TrashLeftover(a) \/ OpTrashes(a) \/ OpReadsItGone(a) \/ OpLetsGo(a)
          \/ TaskEnds(a) \/ TaskResumes(a)
          \/ OwnerDrops(a) \/ OwnerDropsUnderRoot(a) \/ OwnerTakes(a) \/ Omits(a) \/ OwnerMoves(a) \/ OwnerUses(a)

(* Rules *)
OnlyOwnDownloadTrashed == ~bad
TrashedIsConfirmed == ~beyond
ConfirmedTrashedOrSaid == ~silent
DoneMeansTrashed == ~falseDone
OneLiveAttempt == Cardinality({a \in Attempts : att[a] = "inventorying"}) <= 1
\* What AutoBangumi trashed the ledger knows, or an op of it still finds out:
\* no crash leaves a trashed file "in the inbox" for good (C9).
TrashIsRecorded == Idle => \A a \in Attempts : root[a] = "trashed" /\ a \notin owed => ~Known(a)
\* What a given-up download left is on the page (C13), or the tick finds it
\* once a listing shows it; but for one that came after its last look, and one
\* whose folder the owner took.
LeftIsListed ==
  Idle => \A a \in Attempts : att[a] = "abandoned" /\ Here(a) /\ ~moved[a] /\ ledger[a] # "late" =>
    LISTS /\ (Known(a) \/ unlisted[a] \/ ENABLED LookOver(a))
\* An op is never at an end with its file not decided about.
OwedGoesOn ==
  \A a \in owed : unlisted[a] \/ ENABLED OpTrashes(a) \/ ENABLED OpReadsItGone(a) \/ ENABLED OpLetsGo(a)
\* The pack is never left with nothing queued, nothing running, not dropped and
\* nothing left to answer: it would be gone from the page for good. One with a
\* video in the library is left to the episode views.
NeverStuck == ~(Idle /\ ~excluded /\ downloaded /\ att[Newest] = "abandoned" /\ ~InLibrary)
WaitsForOps == ~early
\* A queued pack waits on the page for its dispatch.
QueuedIsShown ==
  Idle /\ ~excluded /\ ~downloaded => att[Newest] = "abandoned" \/ (QUEUED_SHOWN /\ att[Newest] = "complete")
\* A folder the owner took is off the page, or the tick takes it off.
MovedIsLetGo ==
  Idle => \A a \in Attempts :
    att[a] = "abandoned" /\ moved[a] /\ a \notin owed /\ Known(a) => ENABLED LookOver(a)
\* The download's own file is never told to be the owner's while its folder is
\* the download's.
OwnIsNotTheirs == \A a \in Attempts : ledger[a] = "theirs" => ~Here(a)
\* The homepage counts an episode that plays an excluded torrent's video as
\* never done.
UsedIsWanted == ~(excluded /\ InLibrary)

(* Witnesses *)
NeverDroppedClean == ~(excluded /\ owed = {} /\ \A a \in Attempts : root[a] # "here")
NeverLeftSomething == ~(excluded /\ \E a \in Attempts : att[a] = "abandoned" /\ (owner[a] \/ Here(a)))
NeverRequeued == att[2] # "inventorying"
NeverDroppedAfterRedownload == ~(excluded /\ att[2] = "abandoned")
NeverWaited == ~(Idle /\ asked = "drop" /\ Unsure)
\* A recorded file goes though nothing shows it when the drop is decided.
NeverOwedUnseen == ~(\E a \in owed : unlisted[a])
\* A file nothing saw before its download was given up, and the tick finds.
NeverFoundByALook == ~(\E a \in Attempts : ledger[a] = "unseen" /\ ENABLED LookOver(a))
\* An answer is given about a counted file the owner moved away since.
NeverMovedAway == ~(asked = "drop" /\ \E a \in shown : root[a] = "away")
\* What the first download left goes from the list while the second one runs.
NeverTrashedFromList == ~(att[2] = "inventorying" /\ ledger[1] = "inbox" /\ 1 \in owed /\ ~excluded /\ runs[2])
\* A drop that took the download's file and kept the owner's under the root.
NeverKeptUnderRoot == ~(excluded /\ \E a \in Attempts : stray[a] = "listed" /\ ledger[a] = "trash")
\* A replace that trashed its own unused file and left an earlier download's.
NeverSparedKept == ~(used[2] /\ ledger[2] = "trash" /\ kept[1] /\ Here(1))
\* A replace that trashed the copy of a video the pack already plays.
NeverTrashedCopy == ~(used[2] /\ filled /\ copy = "none")
\* A folder taken with a file of it still on the page.
NeverLetGo == ~(\E a \in Attempts : moved[a] /\ Known(a) /\ ENABLED LookOver(a))
\* A pack dropped, its files gone, and queued after its last download was whole.
NeverQueuedComplete == ~(~excluded /\ ~downloaded /\ att[Newest] = "complete" /\ ledger[Newest] = "trash")
\* A replace that says a counted file stays.
NeverSaidLeft == ~(asked = "replace" /\ shownCopy /\ copy = "kept")
=============================================================================
