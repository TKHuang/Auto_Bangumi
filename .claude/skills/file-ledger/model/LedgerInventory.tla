---------------------------- MODULE LedgerInventory ----------------------------
(* One download attempt from its submit to a complete inventory, with a crash
   after any step, a drive that lists files in part (or leaves one out and
   still says the listing is complete, #5), a task that shows up in the task
   list late, a manifest that may never be fetched, and the owner dropping
   their own files and tasks into the attempt's inbox folder.

   Code: backend/src/module/services/inbox.py (InboxService)
     MakeFolder      submit / _make_folder: ensure_folder + create_child_folder,
                     then set_attempt_folder (committed)
     Send            _send: next_check_at set (cooldown) and committed, then
                     CloudDrive.submit; the task may be made even when the
                     call raises (a phantom write)
     SendRefused     _send: the drive refused and made nothing
     RecordReturned  _record_task with the task the submit returned
     Crash           the process dies: what submit returned is lost
     Recover         recover_submitting / _recover_in_folder: tasks_in(folder)
                     -> a task when no send was ever tried (next_check_at
                     NULL: tried) or two or more leave the owner a problem;
                     exactly one is recorded; none -> resend only into an
                     empty folder listed in full after the cooldown
     StartInventory  advance / _check_download -> inventorying. The code
                     waits for a live complete root file or a finished task;
                     the model lets it start at any time, a superset.
     Inventory       _inventory + _settle: walk(folder), record_file for each
                     complete file match_manifest names, complete only when
                     the walk is exhaustive, every required entry is
                     recorded and one of them is a video
   Environment: Arrive (a torrent file lands), Drop (an owner file), Stranger
   (an owner task into the folder), Visible (the task list catches up),
   Cooled (the 10 minute cooldown: it passes only once every task this
   attempt made is listed, PikPak's lag being 1-2 minutes), Fetch (the
   .torrent manifest is fetched and its hash checked).

   OldListing: the renamer before U3: whatever one listing shows is the
   download, recorded and complete. OldRecover: a crashed submit is found
   again by its hash (tasks.file_id_for), which also finds an old attempt's
   task. *)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Entries,      \* the files the .torrent names
    Required,     \* its video and unknown entries (REQUIRED_KINDS)
    Videos,       \* its video entries
    Foreign,      \* files the owner drops into the attempt's folder
    MaxSends,     \* submits this attempt may make
    OldListing,
    OldRecover,
    CooldownCoversLag, \* FALSE: the cooldown may pass before a sent task is listed
    RecoverChecksTried, \* FALSE: recovery takes a lone task even when it never sent one
    OwnerTasks          \* TRUE: the owner may add a download into the attempt's folder

None == 0
OldTask == 100          \* a finished attempt's task of the same hash
StrangerTask == 101     \* a task the owner put into the folder
Tasks == (1..MaxSends) \cup {OldTask, StrangerTask}

VARIABLES state, folder, mine, visible, stranger, returned, recorded, cooled,
          problem, arrived, dropped, manifest, ledger, completedOn, recovered, tried
vars == <<state, folder, mine, visible, stranger, returned, recorded, cooled,
          problem, arrived, dropped, manifest, ledger, completedOn, recovered, tried>>

TypeOK ==
    /\ state \in {"submitting", "downloading", "inventorying", "complete"}
    /\ folder \in BOOLEAN
    /\ mine \subseteq 1..MaxSends
    /\ visible \subseteq Tasks
    /\ stranger \in BOOLEAN
    /\ returned \in (1..MaxSends) \cup {OldTask, None}
    /\ recorded \in Tasks \cup {None}
    /\ cooled \in BOOLEAN
    /\ problem \in BOOLEAN
    /\ arrived \subseteq Entries
    /\ dropped \subseteq Foreign
    /\ manifest \in BOOLEAN
    /\ ledger \subseteq Entries \cup Foreign
    /\ completedOn \subseteq Entries \cup Foreign
    /\ recovered \in BOOLEAN
    /\ tried \in BOOLEAN

Init ==
    /\ state = "submitting"
    /\ folder = FALSE
    /\ mine = {}
    /\ visible = {OldTask}
    /\ stranger = FALSE
    /\ returned = None
    /\ recorded = None
    /\ cooled = TRUE
    /\ problem = FALSE
    /\ arrived = {}
    /\ dropped = {}
    /\ manifest = FALSE
    /\ ledger = {}
    /\ completedOn = {}
    /\ recovered = FALSE
    /\ tried = FALSE

InFolder == mine \cup (IF stranger THEN {StrangerTask} ELSE {})
Listed == InFolder \cap visible

MakeFolder ==
    /\ state = "submitting" /\ ~folder
    /\ folder' = TRUE
    /\ UNCHANGED <<state, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, dropped, manifest, ledger, completedOn, recovered, tried>>

\* The code sends only into a folder whose listing shows no file and whose
\* task list shows no task, and again only after the cooldown.
CanSend == state = "submitting" /\ folder /\ cooled /\ Listed = {} /\ arrived = {} /\ dropped = {} /\ ~problem

Send ==
    /\ CanSend
    /\ Cardinality(mine) < MaxSends
    /\ LET t == Cardinality(mine) + 1 IN
        /\ mine' = mine \cup {t}
        /\ returned' = t
    /\ cooled' = FALSE
    /\ tried' = TRUE
    /\ UNCHANGED <<state, folder, visible, stranger, recorded, problem, arrived, dropped,
                   manifest, ledger, completedOn, recovered>>

SendRefused ==
    /\ CanSend
    /\ cooled' = FALSE
    /\ tried' = TRUE
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, problem,
                   arrived, dropped, manifest, ledger, completedOn, recovered>>

RecordReturned ==
    /\ state = "submitting" /\ returned # None
    /\ recorded' = returned
    /\ state' = "downloading"
    /\ returned' = None
    /\ UNCHANGED <<folder, mine, visible, stranger, cooled, problem, arrived, dropped,
                   manifest, ledger, completedOn, recovered, tried>>

Crash ==
    /\ returned # None
    /\ returned' = None
    /\ UNCHANGED <<state, folder, mine, visible, stranger, recorded, cooled, problem,
                   arrived, dropped, manifest, ledger, completedOn, recovered, tried>>

Recover ==
    /\ state = "submitting" /\ folder /\ returned = None /\ ~problem
    /\ IF OldRecover /\ OldTask \in visible
       THEN /\ recorded' = OldTask
            /\ state' = "downloading"
            /\ UNCHANGED problem
       ELSE IF RecoverChecksTried /\ ~tried /\ Listed # {}
       THEN /\ problem' = TRUE
            /\ UNCHANGED <<state, recorded>>
       ELSE IF Cardinality(Listed) = 1
       THEN /\ recorded' = CHOOSE t \in Listed : TRUE
            /\ state' = "downloading"
            /\ UNCHANGED problem
       ELSE IF Cardinality(Listed) > 1
       THEN /\ problem' = TRUE
            /\ UNCHANGED <<state, recorded>>
       ELSE FALSE
    /\ recovered' = (state' = "downloading")
    /\ UNCHANGED <<folder, mine, visible, stranger, returned, cooled, arrived, dropped,
                   manifest, ledger, completedOn, tried>>

StartInventory ==
    /\ state = "downloading"
    /\ state' = "inventorying"
    /\ UNCHANGED <<folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, dropped, manifest, ledger, completedOn, recovered, tried>>

\* One walk: any part of what is in the folder, saying exhaustive or not
\* whatever it left out (#5).
Inventory ==
    /\ state = "inventorying"
    /\ \E seen \in SUBSET (arrived \cup dropped), exhaustive \in BOOLEAN :
        LET new == IF OldListing THEN ledger \cup seen
                   ELSE IF manifest THEN ledger \cup (seen \cap Entries)
                   ELSE ledger
            done == IF OldListing THEN exhaustive /\ new \cap Videos # {}
                    ELSE manifest /\ exhaustive /\ Required \subseteq new /\ new \cap Videos # {}
        IN /\ ledger' = new
           /\ IF done THEN state' = "complete" /\ completedOn' = seen
              ELSE UNCHANGED <<state, completedOn>>
    /\ UNCHANGED <<folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, dropped, manifest, recovered, tried>>

Arrive ==
    /\ InFolder # {}
    /\ \E e \in Entries \ arrived : arrived' = arrived \cup {e}
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   dropped, manifest, ledger, completedOn, recovered, tried>>

Drop ==
    /\ folder
    /\ \E x \in Foreign \ dropped : dropped' = dropped \cup {x}
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, manifest, ledger, completedOn, recovered, tried>>

Stranger ==
    /\ OwnerTasks /\ folder /\ ~stranger
    /\ stranger' = TRUE
    /\ visible' = visible \cup {StrangerTask}
    /\ UNCHANGED <<state, folder, mine, returned, recorded, cooled, problem, arrived, dropped,
                   manifest, ledger, completedOn, recovered, tried>>

Visible ==
    /\ \E t \in mine \ visible : visible' = visible \cup {t}
    /\ UNCHANGED <<state, folder, mine, stranger, returned, recorded, cooled, problem, arrived,
                   dropped, manifest, ledger, completedOn, recovered, tried>>

Cooled ==
    /\ ~cooled /\ (CooldownCoversLag => mine \subseteq visible)
    /\ cooled' = TRUE
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, problem, arrived,
                   dropped, manifest, ledger, completedOn, recovered, tried>>

Fetch ==
    /\ ~manifest
    /\ manifest' = TRUE
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, dropped, ledger, completedOn, recovered, tried>>

Next ==
    \/ MakeFolder \/ Send \/ SendRefused \/ RecordReturned \/ Crash \/ Recover
    \/ StartInventory \/ Inventory
    \/ Arrive \/ Drop \/ Stranger \/ Visible \/ Cooled \/ Fetch

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* Rules *)

\* A complete attempt has its hash-checked manifest, and every required
\* entry of it is a ledger file that is really in the folder.
CompleteImpliesManifest ==
    state = "complete" => manifest /\ Required \subseteq ledger /\ Required \subseteq arrived

\* A file the owner dropped into the folder is never in the ledger.
ForeignNeverLedgered == ledger \cap Foreign = {}

\* However the drive leaves files out of a listing, an attempt completes only
\* once every required file is really there and recorded.
PartialListingNeverCompletes ==
    state = "complete" => Required \subseteq arrived /\ Required \subseteq ledger

\* The task an attempt records is one it sent itself, and a crash never makes
\* it send a second while the first may still exist.
OneAttemptOneTask ==
    /\ recorded \in (1..MaxSends) \cup {None}
    /\ Cardinality(mine) <= 1

\* Recovery takes a task only once the attempt tried a send of its own.
RecordsOnlyAfterSend == recorded # None => tried

\* Witnesses: each fails when the normal path is reachable.
NeverComplete == state # "complete"
NeverRecovered == ~recovered
NeverOwnerProblem == ~problem
=============================================================================
