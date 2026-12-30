---------------------------- MODULE LedgerInventory ----------------------------
(* One download attempt from its submit to a complete inventory, with a crash
   after any step, a send whose outcome is unknown (a timeout that may have
   made the task), a drive that lists files in part (or leaves one out and
   still says the listing is complete, #5), a task that shows up in the task
   list late or never in the folder (its root file not there yet), a
   manifest that may never be fetched, recorded files that leave the folder,
   the owner dropping their own files (named like the torrent's) and tasks
   into the attempt's inbox folder, the task's phase (running, complete or
   error) that one read of the task list may not show (unavailable), an
   optional entry (a subtitle) that arrives last, and the root or the
   folder lost once the task is complete.

   Code: backend/src/module/services/inbox.py (InboxService), with its note
   in services/attempt_note.py (InventoryNote.never_sent, proven_own)
     MakeFolder      submit / _make_folder: ensure_folder + create_child_folder,
                     then set_attempt_folder (committed)
     Send            _send: next_check_at and submit=sending committed, then
                     CloudDrive.submit returns the task it made
     SendUncertain   _send: the call raised with the outcome unknown (a
                     DriveError, not SubmitRefused): the task may exist
     SendRefused     _send: SubmitRefused('throttled'): the drive made none
     SendEndsUnsent  _send, the dispatch's or recover_submitting's: the
                     owner turned the torrent off (owner_wants), so the
                     attempt fails withdrawn_before_send with no call; or
                     the drive refused it (rejected, a duplicate with
                     nothing to forget): it fails not_sent. No task either way
     RecordReturned  _record_task with the task the submit returned
     Crash           the process dies: what submit returned is lost
     Recover         recover_submitting: with no send begun or the drive's
                     word that it made none (_recover_unsent) a task in the
                     folder is the owner's; with a send of unknown outcome
                     (_recover_sent) one task is recorded, two or none (after
                     SUBMIT_PATIENCE) fail the attempt; never a second send
     StartInventory  advance / _check_download -> inventorying. The code
                     waits for a live complete root file or a finished task;
                     the model lets it start at any time, a superset.
     Inventory       _inventory + _settle: _task_phase first (the phase, or
                     unavailable when the read fails or leaves it out); an
                     error, or a complete task whose root or folder is lost,
                     fails the attempt; else walk(folder), record_file for
                     each complete file under the task's root that
                     match_manifest names; a recorded file counts only when
                     this walk shows it or a stat by its id finds it under
                     the root; complete only when the walk is exhaustive,
                     every required entry counts and one of them is a video,
                     and, unless the task read complete, every entry counts
                     (the optional ones too)
   Environment: Arrive (a torrent file lands), Leave (a file there is
   deleted, trashed or moved out), Drop (an owner file, outside the task's
   root, named like a required entry), Stranger (an owner task into the
   folder), Visible (the task list catches up), Cooled (the 10 minute
   cooldown passes, with no promise that the task is listed by then), Fetch
   (the .torrent manifest is fetched and its hash checked), TaskComplete
   (once every entry was written), TaskError, LoseRoot (the owner trashes or
   deletes the finished task's root, or its folder).

   OldListing: the renamer before U3: whatever one listing shows is the
   download. OldRecover: a crashed submit is found again by its hash
   (tasks.file_id_for). ResendUncertain: U3 round 1: a send of unknown
   outcome was sent again into the same folder (at once after forgetting an
   old task, or after the cooldown). OldEvidence: U3 round 1: a recorded
   file counted whether or not it was still there. ScopeToRoot FALSE: the
   whole folder is matched against the manifest, not the task's root.
   OldTaskRead: U3 round 2: a read of the task list that failed or left the
   task out let optional entries stay missing, as a complete one does.
   OldInventoryEnds: U3 round 2: once inventorying, a task in error or a
   lost root kept the attempt waiting for good.

   HashNames: PikPak may name the one file of a single-entry torrent by its
   info-hash with no extension (misnamed: only a manifest of exactly one
   file), and that file may not be the entry at all (wrongRoot: a name that
   is not the attempt's info-hash, such as an unrelated .mp4, the .torrent
   itself, another size or a MIME type that is not a video one).
   SoleRootMatch: the inventory pairs the task's root file with the one entry only by its
   hash name, exact size and video MIME type (_sole_root); FALSE:
   41680083, only paths pair. SoleRootChecks FALSE: a strawman that pairs
   the lone root without its name, size and type.
   Stopped (InventoryNote.task_stopped): the one rule for "the task writes
   no more". A read shows it complete or in error; an earlier read did (the
   model lets any read that misses a task that ended count so); or the list
   has left it out TASK_GONE_PATIENCE long. A read that misses it proves
   nothing else.

   Clean (clean_inbox_folders): the folder of a finished attempt is
   trashed once two full listings a day apart found it empty, every ledger
   file left (MoveOut: the tidy placed them) and its task has Stopped, or,
   with no task, its note proves no task can
   exist (Unsent: no send began, or the drive said it made none; an older
   note whose submit a failure blanked proves nothing and is never
   cleaned, which only takes Clean steps away). The two listings stand
   for the folder's real content: the model assumes PikPak never leaves a
   file out of its listings for a whole day (a ledger file it leaves out
   is caught by its own stat), nor one that came between the two out of the
   second (LATE_UNSEEN of LedgerRelocate). The model holds files only, never
   subfolders: empty is no file at any depth of the folder's tree, which
   empty_folder.look reads with an exhaustive walk (the empty folder
   a multi-file torrent leaves once its videos are placed does not keep it;
   a walk that is not exhaustive waits). CleanChecks FALSE: a strawman that
   trashes any finished attempt's folder.

   DeleteTask: the owner removes the attempt's running offline task in
   PikPak while it downloads or inventories (prod attempt 1041,
   2026-12-13): the task list never shows it again and it writes nothing
   more. Patience: TASK_GONE_PATIENCE (30 minutes) passes after the check
   first found the task missing (the model assumes the task list never
   leaves a live task out that long; it lags 1-2 minutes). CheckDownload
   (_check_download -> _task_unseen): a downloading attempt whose task is
   gone that long walks its folder (any part of it, saying full or not,
   #5) and stats its root (live or not visible once an entry arrived, else
   not live; ready for inventory, a complete file or a folder holding
   every required entry, only once every required entry arrived, and a
   read may still find it not ready): a root live and ready stops the
   clock and goes to inventory; a full walk showing no file and a root not
   live fail the attempt task_gone; anything else, a live root not ready
   too (a partial file the removed task never finishes), leaves it
   downloading with the problem task_gone for the owner (Needs you,
   Abandon). With the task gone, StartInventory needs every required
   entry arrived (the code goes to inventory only by a ready root then).
   OldDownloadEnds TRUE: before this fix, a downloading attempt whose task
   left the list waited for good, holding the torrent's one live attempt.
   OldPartialRoot TRUE: R1 of 2026-12-13, a root read live in the folder
   stopped the clock whether ready or not, so a partial root left by a
   removed task kept the attempt downloading with no problem for good. A
   give-up on a walk that hid a file loses nothing: the cleanup trashes the
   folder only once it is really empty.

   Unwant (Unwants TRUE): the owner takes the torrent away with its files
   (services/download_removal.py _decide_ledger). An attempt surely never
   sent is abandoned at once; any other goes on without its torrent
   (unwanted), sends nothing more and is never placed, and the turn that ends
   it, however it ends, opens the PURGE of the files it recorded
   (LedgerRepository.advance_attempt; purged), which PurgeRuns trashes.
   PurgesAtOnce TRUE: a strawman that opens the PURGE when the owner asks
   and nothing at the end. AsksTask FALSE: until 2026-12-30 an unwanted
   download completed, and was purged, as soon as its files covered the
   manifest, its task still running, and the cleanup of a complete one asked
   no task.

   SelfConfirm (advance, proven_offer): an unwanted download whose manifest
   was never fetched confirms its files by itself, but only the one file
   the task names as its root, by ID. A folder proves nothing of the files
   in it, so there the attempt waits for the owner (confirm_files, abandon:
   not modelled). ConfirmsBySize TRUE: until 2026-12-30 any files whose sizes
   added up to the task's were taken, one the owner had swapped in too. *)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Entries,      \* the files the .torrent names
    Required,     \* its video and unknown entries (REQUIRED_KINDS)
    Videos,       \* its video entries
    Foreign,      \* files the owner drops into the attempt's folder
    MaxSends,     \* submits this attempt may make
    OldListing,
    OldRecover,
    ResendUncertain,    \* TRUE: a send of unknown outcome is sent again into its folder
    OldEvidence,        \* TRUE: a recorded file counts though it left
    ScopeToRoot,        \* FALSE: files outside the task's root are matched too
    RecoverChecksTried, \* FALSE: recovery takes a lone task even when it never sent one
    OwnerTasks,         \* TRUE: the owner may add a download into the attempt's folder
    OldTaskRead,        \* TRUE: an unavailable task read lets optional entries be missing
    OldInventoryEnds,   \* TRUE: inventorying never fails on an error or a lost root
    HashNames,          \* TRUE: PikPak may name a single-entry torrent's root by its hash
    SoleRootMatch,      \* TRUE: the task's lone root pairs by hash name, size and video type (_sole_root)
    SoleRootChecks,     \* FALSE: the lone root pairs without its name, size and type
    CleanChecks,        \* FALSE: any finished attempt's folder is trashed
    OldDownloadEnds,    \* TRUE: a downloading attempt whose task is gone waits for good
    OldPartialRoot,     \* TRUE: a live root stops the gone task's clock even when not ready
    Unwants,            \* TRUE: the owner may take the torrent away with its files
    PurgesAtOnce,       \* TRUE: the PURGE takes what was recorded when the owner asked
    AsksTask,           \* FALSE: a removed download ends, and a complete one is cleaned, whatever its task does
    ConfirmsBySize      \* TRUE: a removed download with no manifest takes any files of its size

None == 0
OldTask == 100          \* a finished attempt's task of the same hash
StrangerTask == 101     \* a task the owner put into the folder
Tasks == (1..MaxSends) \cup {OldTask, StrangerTask}
Twin == CHOOSE e \in Required : TRUE   \* the entry an owner file is named like

VARIABLES state, folder, mine, visible, stranger, returned, recorded, cooled,
          problem, arrived, gone, dropped, manifest, ledger, completedOn, recovered,
          tried, notSent, phase, rootLost, lastRead,
          misnamed, wrongRoot, trashed, trashedWith,
          vanished, unseenLong, downloadRead, unwanted, purged
vars == <<state, folder, mine, visible, stranger, returned, recorded, cooled,
          problem, arrived, gone, dropped, manifest, ledger, completedOn, recovered,
          tried, notSent, phase, rootLost, lastRead,
          misnamed, wrongRoot, trashed, trashedWith,
          vanished, unseenLong, downloadRead, unwanted, purged>>
cleanVars == <<misnamed, wrongRoot, trashed, trashedWith>>
goneVars == <<vanished, unseenLong, downloadRead>>

Optional == Entries \ Required
Reads == {"none", "running", "complete", "error", "unavailable", "lost"}

TypeOK ==
    /\ state \in {"submitting", "downloading", "inventorying", "complete", "failed", "abandoned"}
    /\ folder \in BOOLEAN
    /\ mine \subseteq 1..MaxSends
    /\ visible \subseteq Tasks
    /\ stranger \in BOOLEAN
    /\ returned \in (1..MaxSends) \cup {OldTask, None}
    /\ recorded \in Tasks \cup {None}
    /\ cooled \in BOOLEAN
    /\ problem \in BOOLEAN
    /\ arrived \subseteq Entries
    /\ gone \subseteq Entries
    /\ dropped \subseteq Foreign
    /\ manifest \in BOOLEAN
    /\ ledger \subseteq Entries \cup Foreign
    /\ completedOn \subseteq Entries
    /\ recovered \in BOOLEAN
    /\ tried \in BOOLEAN
    /\ notSent \in BOOLEAN
    /\ phase \in {"running", "complete", "error"}
    /\ rootLost \in BOOLEAN
    /\ lastRead \in Reads
    /\ misnamed \in BOOLEAN
    /\ wrongRoot \in BOOLEAN
    /\ trashed \in BOOLEAN
    /\ trashedWith \subseteq Entries \cup Foreign
    /\ vanished \in BOOLEAN
    /\ unseenLong \in BOOLEAN
    /\ downloadRead \in {"none", "gone_empty", "gone_held", "partial_held", "ready", "silent"}
    /\ unwanted \in BOOLEAN
    /\ purged \subseteq Entries \cup Foreign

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
    /\ gone = {}
    /\ dropped = {}
    /\ manifest = FALSE
    /\ ledger = {}
    /\ completedOn = {}
    /\ recovered = FALSE
    /\ tried = FALSE
    /\ notSent = FALSE
    /\ phase = "running"
    /\ rootLost = FALSE
    /\ lastRead = "none"
    /\ misnamed \in IF HashNames /\ Cardinality(Entries) = 1 THEN BOOLEAN ELSE {FALSE}
    /\ wrongRoot \in IF misnamed THEN BOOLEAN ELSE {FALSE}
    /\ trashed = FALSE
    /\ trashedWith = {}
    /\ vanished = FALSE
    /\ unseenLong = FALSE
    /\ downloadRead = "none"
    /\ unwanted = FALSE
    /\ purged = {}

Ended == {"complete", "failed", "abandoned"}

InFolder == mine \cup (IF stranger THEN {StrangerTask} ELSE {})
Listed == InFolder \cap visible
\* What one read of the task list can show of the attempt's task: never
\* complete or error once the owner removed it.
TaskReads == IF vanished THEN {"unavailable"} ELSE {phase, "unavailable"}
\* Whether this read, with those before it, proves the task writes no more.
Stopped(read) ==
    \/ read \in {"complete", "error"}
    \/ read = "unavailable" /\ (phase # "running" \/ unseenLong)

MakeFolder ==
    /\ state = "submitting" /\ ~folder
    /\ folder' = TRUE
    /\ UNCHANGED <<state, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead>>

\* The code sends only into a folder whose listing shows no file and whose
\* task list shows no task, again only after the cooldown, and never again
\* after a send whose outcome is unknown.
CanSend ==
    /\ state = "submitting" /\ folder /\ cooled /\ Listed = {} /\ arrived = {} /\ dropped = {} /\ ~problem
    /\ (ResendUncertain \/ ~tried \/ notSent) /\ ~unwanted

Send ==
    /\ CanSend
    /\ Cardinality(mine) < MaxSends
    /\ LET t == Cardinality(mine) + 1 IN
        /\ mine' = mine \cup {t}
        /\ returned' = t
    /\ cooled' = FALSE
    /\ tried' = TRUE
    /\ notSent' = FALSE
    /\ UNCHANGED <<state, folder, visible, stranger, recorded, problem, arrived, gone, dropped,
                   manifest, ledger, completedOn, recovered, phase, rootLost, lastRead>>

SendUncertain ==
    /\ CanSend
    /\ Cardinality(mine) < MaxSends
    /\ \E made \in BOOLEAN :
        mine' = IF made THEN mine \cup {Cardinality(mine) + 1} ELSE mine
    /\ cooled' = FALSE
    /\ tried' = TRUE
    /\ notSent' = FALSE
    /\ UNCHANGED <<state, folder, visible, stranger, returned, recorded, problem, arrived, gone,
                   dropped, manifest, ledger, completedOn, recovered, phase, rootLost, lastRead>>

SendRefused ==
    /\ CanSend
    /\ cooled' = FALSE
    /\ tried' = TRUE
    /\ notSent' = TRUE
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, problem,
                   arrived, gone, dropped, manifest, ledger, completedOn, recovered, phase, rootLost, lastRead>>

SendEndsUnsent ==
    /\ CanSend
    /\ state' = "failed"
    /\ \E called \in BOOLEAN :
        /\ tried' = (tried \/ called)
        /\ notSent' = (notSent \/ called)
    /\ cooled' = FALSE
    /\ UNCHANGED <<folder, mine, visible, stranger, returned, recorded, problem, arrived, gone, dropped,
                   manifest, ledger, completedOn, recovered, phase, rootLost, lastRead>>

RecordReturned ==
    /\ state = "submitting" /\ returned # None
    /\ recorded' = returned
    /\ state' = "downloading"
    /\ returned' = None
    /\ UNCHANGED <<folder, mine, visible, stranger, cooled, problem, arrived, gone, dropped,
                   manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead>>

Crash ==
    /\ returned # None
    /\ returned' = None
    /\ UNCHANGED <<state, folder, mine, visible, stranger, recorded, cooled, problem,
                   arrived, gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead>>

Unsent == ~tried \/ notSent

Recover ==
    /\ state = "submitting" /\ folder /\ returned = None /\ ~problem
    /\ IF OldRecover /\ OldTask \in visible
       THEN /\ recorded' = OldTask
            /\ state' = "downloading"
            /\ UNCHANGED problem
       ELSE IF RecoverChecksTried /\ Unsent /\ Listed # {}
       THEN /\ problem' = TRUE
            /\ UNCHANGED <<state, recorded>>
       ELSE IF Cardinality(Listed) = 1
       THEN /\ recorded' = CHOOSE t \in Listed : TRUE
            /\ state' = "downloading"
            /\ UNCHANGED problem
       ELSE IF Cardinality(Listed) > 1
       THEN IF Unsent
            THEN /\ problem' = TRUE
                 /\ UNCHANGED <<state, recorded>>
            ELSE /\ state' = "failed"
                 /\ UNCHANGED <<problem, recorded>>
       ELSE IF ~Unsent /\ ~ResendUncertain
       THEN /\ state' = "failed"
            /\ UNCHANGED <<problem, recorded>>
       ELSE FALSE
    /\ recovered' = (state' = "downloading")
    /\ UNCHANGED <<folder, mine, visible, stranger, returned, cooled, arrived, gone, dropped,
                   manifest, ledger, completedOn, tried, notSent, phase, rootLost, lastRead>>

StartInventory ==
    /\ state = "downloading"
    /\ vanished => Required \subseteq arrived
    /\ state' = "inventorying"
    /\ UNCHANGED <<folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead>>

\* One read of the task list, then one walk: any part of what is in the
\* folder, saying exhaustive or not whatever it left out (#5); and a stat by
\* id of recorded files the walk left out, which finds some of those still
\* there.
Inventory ==
    /\ state = "inventorying"
    /\ \E read \in TaskReads, seen \in SUBSET (arrived \cup dropped),
          statSeen \in SUBSET (ledger \cap arrived), exhaustive \in BOOLEAN :
        LET inRoot == seen \cap Entries
            named == IF misnamed THEN {} ELSE inRoot
            sole == IF misnamed /\ SoleRootMatch /\ (~wrongRoot \/ ~SoleRootChecks) THEN inRoot ELSE {}
            paired == named \cup sole
            claimed == IF ScopeToRoot THEN {} ELSE seen \cap dropped
            standIn == IF claimed # {} THEN {Twin} ELSE {}
            new == IF OldListing THEN ledger \cup seen
                   ELSE IF manifest THEN ledger \cup paired \cup claimed
                   ELSE ledger
            counted == IF OldEvidence THEN (new \cap Entries) \cup standIn
                       ELSE paired \cup statSeen \cup standIn
            relaxed == read = "complete" \/ (OldTaskRead /\ read = "unavailable")
            done == IF OldListing THEN exhaustive /\ new \cap Videos # {}
                    ELSE /\ manifest /\ exhaustive /\ Required \subseteq counted /\ counted \cap Videos # {}
                         /\ (relaxed \/ Entries \subseteq counted)
                         /\ (unwanted /\ AsksTask => Stopped(read))
            lost == read = "complete" /\ rootLost
            ends == ~OldInventoryEnds /\ (read = "error" \/ lost)
        IN /\ lastRead' = IF lost THEN "lost" ELSE read
           /\ IF ends
              THEN /\ state' = "failed"
                   /\ UNCHANGED <<ledger, completedOn>>
              ELSE /\ ledger' = new
                   /\ IF done /\ ~(read = "error" \/ lost)
                      THEN state' = "complete" /\ completedOn' = arrived
                      ELSE UNCHANGED <<state, completedOn>>
    /\ UNCHANGED <<folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, gone, dropped, manifest, recovered, tried, notSent, phase, rootLost>>

\* An unwanted download with no manifest: the files listed add up to what the
\* complete task says it brought.
SelfConfirm ==
    /\ state = "inventorying" /\ unwanted /\ ~manifest /\ "complete" \in TaskReads
    /\ \E seen \in SUBSET (arrived \cup dropped) :
        /\ Cardinality(seen) = Cardinality(Entries)
        /\ ConfirmsBySize \/ (Cardinality(Entries) = 1 /\ seen = Entries)
        /\ ledger' = ledger \cup seen
        /\ completedOn' = seen \cap Entries
    /\ manifest' = TRUE
    /\ state' = "complete"
    /\ lastRead' = "complete"
    /\ UNCHANGED <<folder, mine, visible, stranger, returned, recorded, cooled, problem, arrived, gone,
                   dropped, recovered, tried, notSent, phase, rootLost>>

Arrive ==
    /\ InFolder # {} /\ phase = "running" /\ ~vanished
    /\ \E e \in Entries \ (arrived \cup gone) : arrived' = arrived \cup {e}
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead>>

Leave ==
    /\ \E e \in arrived :
        /\ arrived' = arrived \ {e}
        /\ gone' = gone \cup {e}
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead>>

Drop ==
    /\ folder
    /\ \E x \in Foreign \ dropped : dropped' = dropped \cup {x}
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, gone, manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead>>

Stranger ==
    /\ OwnerTasks /\ folder /\ ~stranger
    /\ stranger' = TRUE
    /\ visible' = visible \cup {StrangerTask}
    /\ UNCHANGED <<state, folder, mine, returned, recorded, cooled, problem, arrived, gone, dropped,
                   manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead>>

Visible ==
    /\ \E t \in mine \ visible : visible' = visible \cup {t}
    /\ UNCHANGED <<state, folder, mine, stranger, returned, recorded, cooled, problem, arrived,
                   gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead>>

Cooled ==
    /\ ~cooled
    /\ cooled' = TRUE
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, problem, arrived,
                   gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead>>

Fetch ==
    /\ ~manifest
    /\ manifest' = TRUE
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, gone, dropped, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead>>

TaskComplete ==
    /\ phase = "running" /\ InFolder # {} /\ Entries \subseteq arrived \cup gone /\ ~vanished
    /\ phase' = "complete"
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem, arrived,
                   gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, rootLost, lastRead>>

TaskError ==
    /\ phase = "running" /\ InFolder # {} /\ ~vanished
    /\ phase' = "error"
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem, arrived,
                   gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, rootLost, lastRead>>

LoseRoot ==
    /\ phase = "complete" /\ ~rootLost
    /\ rootLost' = TRUE
    /\ gone' = gone \cup arrived
    /\ arrived' = {}
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase, lastRead>>

\* The tidy (U4) places the attempt's ledger files out of its folder.
MoveOut ==
    /\ state = "complete" /\ ~unwanted /\ ~trashed /\ arrived \cap ledger # {}
    /\ arrived' = arrived \ ledger
    /\ gone' = gone \cup (arrived \cap ledger)
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead,
                   cleanVars>>

\* clean_inbox_folders: check_empty_inbox_folder found it safe, then trash.
\* The task is read once: only a read that proves it Stopped lets the folder go.
Clean ==
    /\ folder /\ ~trashed /\ state \in Ended
    /\ CleanChecks => /\ arrived \cup dropped = {}
                      /\ state # "complete" \/ AsksTask =>
                            IF recorded # None
                            THEN \E read \in TaskReads : Stopped(read)
                            ELSE Unsent
    /\ trashed' = TRUE
    /\ trashedWith' = arrived \cup dropped
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem, arrived,
                   gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost,
                   lastRead, misnamed, wrongRoot>>

\* The owner removes the attempt's running task in PikPak.
DeleteTask ==
    /\ state \in {"downloading", "inventorying"} /\ recorded # None
    /\ phase = "running" /\ ~vanished
    /\ vanished' = TRUE
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase,
                   rootLost, lastRead, cleanVars, unseenLong, downloadRead>>

\* TASK_GONE_PATIENCE passes since the check first found the task missing.
Patience ==
    /\ vanished /\ ~unseenLong
    /\ unseenLong' = TRUE
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase,
                   rootLost, lastRead, cleanVars, vanished, downloadRead>>

\* _check_download -> _task_unseen once the patience ran out: one walk of
\* the folder (any part of it, full or not, #5) and one stat of the root
\* (live or not visible once an entry arrived; never live before), ready
\* for inventory only once every required entry arrived. "silent": the
\* check stopped the clock with nothing done (OldPartialRoot).
CheckDownload ==
    /\ state = "downloading" /\ vanished /\ unseenLong
    /\ \E seen \in SUBSET (arrived \cup dropped), exhaustive \in BOOLEAN,
          rootLive \in IF arrived \cap Entries # {} THEN BOOLEAN ELSE {FALSE},
          rootReady \in IF Required \subseteq arrived THEN BOOLEAN ELSE {FALSE} :
        LET ready == rootLive /\ rootReady
            silent == rootLive /\ ~ready /\ OldPartialRoot
            empty == exhaustive /\ seen = {} /\ ~rootLive
        IN /\ downloadRead' = IF ready THEN "ready"
                              ELSE IF silent THEN "silent"
                              ELSE IF rootLive THEN "partial_held"
                              ELSE IF empty THEN "gone_empty" ELSE "gone_held"
           /\ unseenLong' = ~(ready \/ silent)
           /\ state' = IF ready THEN "inventorying"
                       ELSE IF empty /\ ~OldDownloadEnds THEN "failed" ELSE state
    /\ UNCHANGED <<folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase,
                   rootLost, lastRead, cleanVars, vanished>>

Unwant ==
    /\ Unwants /\ ~unwanted /\ state \notin Ended
    /\ IF state = "submitting" /\ Unsent
       THEN state' = "abandoned" /\ UNCHANGED <<unwanted, purged>>
       ELSE /\ unwanted' = TRUE
            /\ purged' = IF PurgesAtOnce THEN ledger ELSE purged
            /\ UNCHANGED state
    /\ UNCHANGED <<folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   arrived, gone, dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase,
                   rootLost, lastRead, cleanVars, goneVars>>

\* The PURGE's trash of what is still in the folder.
PurgeRuns ==
    /\ state \in Ended /\ ~trashed /\ arrived \cap purged # {}
    /\ arrived' = arrived \ purged
    /\ gone' = gone \cup (arrived \cap purged)
    /\ UNCHANGED <<state, folder, mine, visible, stranger, returned, recorded, cooled, problem,
                   dropped, manifest, ledger, completedOn, recovered, tried, notSent, phase, rootLost, lastRead,
                   cleanVars, goneVars, unwanted, purged>>

\* The turn that ends an unwanted attempt opens the PURGE of what it recorded.
EndingPurges ==
    /\ purged' = IF unwanted /\ ~PurgesAtOnce /\ state' \in Ended /\ state \notin Ended
                 THEN ledger' ELSE purged
    /\ UNCHANGED unwanted

Attempt ==
    \/ /\ \/ MakeFolder \/ Send \/ SendUncertain \/ SendRefused \/ SendEndsUnsent \/ RecordReturned \/ Crash
          \/ Recover
          \/ StartInventory \/ Inventory \/ SelfConfirm
          \/ Arrive \/ Leave \/ (Drop /\ ~trashed) \/ Stranger \/ Visible \/ Cooled \/ Fetch
          \/ TaskComplete \/ TaskError \/ LoseRoot
       /\ UNCHANGED cleanVars
       /\ UNCHANGED goneVars
    \/ (MoveOut \/ Clean) /\ UNCHANGED goneVars
    \/ DeleteTask \/ Patience \/ CheckDownload

Next == (Attempt /\ EndingPurges) \/ Unwant \/ PurgeRuns

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* Rules *)

\* A complete attempt has its hash-checked manifest, and every required
\* entry of it is a ledger file that was really in the folder when it
\* completed.
CompleteImpliesManifest ==
    state = "complete" => manifest /\ Required \subseteq ledger /\ Required \subseteq completedOn

\* A file the owner dropped into the folder outside the task's root is never
\* in the ledger, even when it is named like one the torrent promises.
\* (Drop puts owner files beside the root only: one inside the task's root
\* with the right name and size is taken for the download, out of scope.)
ForeignNeverLedgered == ledger \cap Foreign = {}

\* However the drive leaves files out of a listing, and whatever left the
\* folder since it was recorded, an attempt completes only while every
\* required file is really there and recorded.
PartialListingNeverCompletes ==
    state = "complete" => Required \subseteq completedOn /\ Required \subseteq ledger

\* The task an attempt records is one it sent itself, and neither a crash
\* nor a send of unknown outcome makes it send a second.
OneAttemptOneTask ==
    /\ recorded \in (1..MaxSends) \cup {None}
    /\ Cardinality(mine) <= 1

\* Recovery takes a task only once the attempt tried a send of its own.
RecordsOnlyAfterSend == recorded # None => tried

\* While the task runs, or a read of the task list fails or leaves it out,
\* an attempt completes only with every entry, the optional ones too, in
\* the folder: a late subtitle is never left behind.
OptionalNeverLost ==
    state = "complete" => lastRead = "complete" \/ Entries \subseteq completedOn

\* An inventory that read the task in error, or complete with its root or
\* folder lost, ends the attempt: it never stays inventorying, holding the
\* torrent's one live attempt so the owner cannot retry.
InventoryEnds == ~(state = "inventorying" /\ lastRead \in {"error", "lost"})

\* A downloading attempt whose task the owner removed, gone from the task
\* list TASK_GONE_PATIENCE long, with a full walk of its folder showing no
\* file and its root not live, ends: it never stays downloading, holding
\* the torrent's one live attempt (uq_attempt_live) so the owner can
\* neither download the episode again nor abandon it (prod attempt 1041).
DownloadEnds == ~(state = "downloading" /\ downloadRead = "gone_empty")

\* A downloading attempt whose task the owner removed, checked once
\* TASK_GONE_PATIENCE ran out, never stays downloading with nothing for the
\* owner to press: a live root not ready for inventory (a partial file the
\* removed task never finishes) leaves it under Needs you with task_gone
\* (Abandon), it never stops the clock with nothing done (R1, 2026-12-13).
PartialRootAsks == ~(state = "downloading" /\ downloadRead = "silent")

\* A root file PikPak saved that is not the entry (not named the info-hash,
\* the .torrent itself, another size, a type that is not a video one) is
\* never in the ledger.
WrongRootNeverLedgered == wrongRoot => ledger \cap Entries = {}

\* A folder is trashed only when nothing is in it.
CleanOnlyEmpty == trashed => trashedWith = {}

\* Nothing of the attempt's task lands in a trashed folder.
NothingLandsInTrash == trashed => arrived = {}

\* When a download the owner took away has ended, every file AutoBangumi
\* recorded of it goes, also one that arrived after the owner asked; a
\* complete one leaves no video or other required file behind.
RemovedDownloadLeavesNothing ==
    state \in Ended /\ unwanted =>
        /\ ledger \subseteq purged
        /\ state = "complete" => Required \subseteq purged

\* A file the owner put into the download's folder is never trashed with it.
RemovalSparesOwnersFiles == purged \cap Foreign = {}

\* The files of a download the owner took away, and the folder of any
\* finished one, go only once its task can write nothing more.
TaskOver == recorded = None \/ phase # "running" \/ vanished
RemovalWaitsForTask == unwanted /\ state \in Ended => TaskOver
CleanWaitsForTask == trashed => TaskOver

\* Witnesses: each fails when the normal path is reachable.
NeverRemovedWhileRunning == ~(unwanted /\ state = "complete")
NeverRemovedBeforeSend == state # "abandoned"
NeverPurged == ~(purged # {} /\ purged \subseteq gone)
NeverRemovedUnlisted == ~(unwanted /\ state = "complete" /\ lastRead = "unavailable" /\ vanished)
NeverCleanedUnlisted == ~(trashed /\ vanished)
NeverComplete == state # "complete"
NeverRecovered == ~recovered
NeverOwnerProblem == ~problem
NeverFailed == state # "failed"
NeverCompleteUnread == ~(state = "complete" /\ lastRead = "unavailable")
NeverFailedInInventory == ~(state = "failed" /\ lastRead \in {"error", "lost"})
NeverFailedUnsent == ~(state = "failed" /\ Unsent)
NeverCompleteMisnamed == ~(state = "complete" /\ misnamed)
NeverCleaned == ~trashed
NeverFailedTaskGone == ~(state = "failed" /\ downloadRead = "gone_empty")
NeverAskedTaskGone == ~(state = "downloading" /\ downloadRead = "gone_held")
NeverAskedPartialRoot == ~(state = "downloading" /\ downloadRead = "partial_held")
NeverReadyAfterGone == ~(state = "inventorying" /\ downloadRead = "ready")
=============================================================================
