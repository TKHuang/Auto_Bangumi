---------------------------- MODULE TorrentDownload ----------------------------
(* Torrent rows of two bangumi, qBittorrent's tasks for them, the scheduled
   refresh that submits them one at a time, the removal of a card's downloads,
   and the WebUI requests that race both. Bangumi 1 won a merge and bangumi 2
   lost it: every row was moved from 2 to 1, and 2 is deleted=True,
   active=False until an undo.

   lane is the downloader lane (concurrency/mutation.py downloader_lane), held
   by the refresh from its reads through its record, by a removal from its
   read of what is owed to the write that drops it, and by nobody else for
   more than one step here.

   Refresh: scheduler/jobs/rss_refresh.py _trigger_downloads, one
   services/download_submit.py send per row
     RefreshPicks    get_sendable(), outside any lock
     RefreshLocks    send: downloader_lane, held through the record
     RefreshReads    sendable_with_owner(torrent_id), owner checked
     RefreshRemovesFirst  the row's hash is still owed to a removal
                     (finish_downloader_removals, submitting=True): that delete
                     runs first; while it fails nothing is sent
     RefreshChecks   held_hashes: a held torrent is recorded (mark_held: the
                     folder the row names, else its bangumi's) and not sent
     RefreshMarks    mark_sending: the row is on its way (state DOWNLOADING)
                     to its bangumi's folder, committed before the add; the
                     write can fail and nothing is sent
     RefreshSubmits  downloader.add_torrents: taken, refused, or no answer
                     (the request may or may not have arrived). qBittorrent
                     answers before it fetched the URL, so the task may come
                     later (FetchLands) or never (FetchFails)
     RefreshRecords  confirm_sent: a held torrent is downloaded; a refused one
                     waits again
     RefreshStops    a crash, a restart or a failed write at any step: what
                     was committed stays
   Confirm: services/download_submit.py confirm_sent, in every refresh and
     rename tick: a row on its way is downloaded once held; one still not held
     FETCH_GRACE after its send waits again (no fetch brings it any more)
   Disable, delete, bury or re-create with files: services/bangumi_rules.py
   and the others that call services/download_removal.py
     Decide          removing(...): one turn in the lane. It turns the card
                     off, queues the rows whose files go (recorded or on
                     their way) to be downloaded again and writes a downloader_removal row per hash
                     (decide_removal). It reads every visible row of the card,
                     recorded or not
     TickTakes / RemovalDeletes / RemovalDrops  finish_downloader_removals,
                     right after the turn, in every rename tick and before a
                     submit: read what is owed, delete the torrents with their
                     files and read both gone, drop the rows. A hash the
                     downloader did not hold is dropped only once a fetch can
                     no longer bring it (FETCH_GRACE), or when it is sent
                     again right after. A torrent in neither AutoBangumi's
                     category nor a folder the row names (_put_there) is the
                     owner's: it stays and its row is dropped
     LateLands       a delete nobody waited for (a timeout) takes effect.
                     The adapter keeps the lane until its thread ended
                     (downloader/qbittorrent.py _change); ChangeHoldsLane =
                     FALSE is the code before
     RemovalStops    a timeout, a refusal, a failed write or a restart: what
                     is owed stays owed
     OldDeletes / OldCommits / OldStops  the code before (DecidesFirst =
                     FALSE): the files went first, and a later write turned
                     the card off, with its rows still recorded as downloaded
   OwnerAdds: the owner adds one of these torrents themselves, in a folder
     and category of their own (Mine).
   Disable keeping files: one commit, no lane.
   Enable: services/bangumi_rules.py enable_rule (deleted=False, active=True).
   Undo: services/bangumi_merge.py undo_and_commit, called from
     api/v1/merge.py undo_merge; it holds the lane and the queue from its reads
     through its one commit, which moves the rows back to bangumi 2 and
     restores bangumi 2's flags from the merge snapshot.

   A task's folder is the save path of the bangumi it was submitted for
   (Folder(b) == b). A submit of a hash the downloader already holds leaves
   that task where it is and reports success; the model takes it that a fetch
   still under way for the hash is that same task. recorded is
   torrent.downloaded, sent the rows on their way, recFolder
   torrent.pikpak_cloud_path. RecordsOnlyHeld = FALSE is the code before
   (downloaded on the answer "Ok."), NamesFolderFirst = FALSE too (nothing
   written before the add).

   Not here: a hash two cards share, and which releases of an episode a
   disable queues again (backend/src/tests/test_services/
   test_downloader_removal.py); PikPak (model-inbox/, file-ledger). *)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Rows,
    DecidesFirst,               \* the card's change and what is owed for it are
                                \* one turn; FALSE: the files went before it
    SubmitRemovesFirst,         \* a hash still owed is deleted before it is sent
    WaitsOutFetch,              \* a hash not held stays owed while a fetch may
                                \* still bring it (FETCH_GRACE)
    LateFetch,                  \* a sent torrent may show up later
    UndoTakesLane,              \* bangumi_merge.py undo_and_commit
    UndoInScope,                \* FALSE: leave the undo out of this config
    TakesOnlyOurs,              \* a removal leaves the owner's own torrent
    OwnerAddsInScope,           \* FALSE: the owner adds none in this config
    ChangeHoldsLane,            \* the lane is held until a change has ended
    RecordsOnlyHeld,            \* downloaded only once held_hashes shows it
    NamesFolderFirst            \* the row names where it is sent before the add

Winner == 1
Loser == 2
Bangumi == {Winner, Loser}
NoFolder == 0
Folder(b) == b
Mine == 3

VARIABLES owner, recorded, sent, recFolder, task, fetching, deleted, active,
          lane, ref, refRow, refB, owed, fin, finRows, finDone, oldB,
          filesDeleted, undone, asked, wrongDelete, ownersGone, late
refVars == <<ref, refRow, refB>>
finVars == <<fin, finRows, finDone>>
history == <<asked, wrongDelete, ownersGone, late>>
vars == <<owner, recorded, sent, recFolder, task, fetching, deleted, active,
          lane, ref, refRow, refB, owed, fin, finRows, finDone, oldB,
          filesDeleted, undone, asked, wrongDelete, ownersGone, late>>

On(b) == active[b] /\ ~deleted[b]
Waits(t) == ~recorded[t] /\ t \notin sent /\ On(owner[t])
InFlight(t) == ref \in {"submitted", "refused"} /\ refRow = t

\* Where AutoBangumi looks for a row's files: pikpak_cloud_path when it is
\* set (TorrentRepository.tracked), else the folder its bangumi submits to.
Known(t) == IF recFolder[t] # NoFolder THEN recFolder[t] ELSE Folder(owner[t])

Init ==
    /\ owner = [t \in Rows |-> Winner]
    \* A row moved by the merge was either never submitted, or was submitted
    \* and recorded for the loser, in the loser's folder.
    /\ \E done \in SUBSET Rows :
         /\ recorded = [t \in Rows |-> t \in done]
         /\ recFolder = [t \in Rows |-> IF t \in done THEN Folder(Loser) ELSE NoFolder]
         /\ task = [t \in Rows |-> IF t \in done THEN Folder(Loser) ELSE NoFolder]
    /\ sent = {}
    /\ fetching = [t \in Rows |-> NoFolder]
    /\ deleted = [b \in Bangumi |-> b = Loser]
    /\ active = [b \in Bangumi |-> b = Winner]
    /\ lane = "free"
    /\ ref = "idle" /\ refRow = 0 /\ refB = 0
    /\ owed = {}
    /\ fin = "idle" /\ finRows = {} /\ finDone = {}
    /\ oldB = 0
    /\ filesDeleted = [b \in Bangumi |-> FALSE]
    /\ undone = FALSE
    /\ asked = {}              \* rows sent since a removal last took them
    /\ wrongDelete = FALSE     \* a removal deleted a task sent after it
    /\ ownersGone = FALSE      \* a removal deleted the owner's own torrent
    /\ late = {}               \* deletes nobody waits for that may still land

RefreshPicks(t) ==
    /\ ref = "idle" /\ Waits(t)
    /\ ref' = "picked" /\ refRow' = t /\ refB' = owner[t]
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, fetching, deleted, active, lane,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED finVars /\ UNCHANGED history

RefreshLocks ==
    /\ ref = "picked" /\ lane = "free"
    /\ lane' = "refresh"
    /\ ref' = "locked"
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, fetching, deleted, active,
                   refRow, refB, owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED finVars /\ UNCHANGED history

RefreshEnds == ref' = "idle" /\ lane' = "free" /\ refRow' = 0 /\ refB' = 0

RefreshReads ==
    /\ ref = "locked"
    /\ IF Waits(refRow) /\ owner[refRow] = refB
       THEN ref' = "ready" /\ UNCHANGED <<lane, refRow, refB>>
       ELSE RefreshEnds
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, fetching, deleted, active,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED finVars /\ UNCHANGED history

RemovedFirst(t) == SubmitRemovesFirst => t \notin owed

RefreshRemovesFirst ==
    /\ ref = "ready" /\ fin = "idle" /\ ~RemovedFirst(refRow)
    /\ fin' = "taken" /\ finRows' = {refRow}
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, fetching, deleted, active, lane,
                   owed, finDone, oldB, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED history

Step(state) ==
    /\ ref' = state
    /\ UNCHANGED <<lane, refRow, refB>>

Untouched == UNCHANGED <<owner, deleted, active, owed, oldB, filesDeleted, undone>>

RefreshChecks ==
    /\ ref = "ready" /\ RemovedFirst(refRow)
    /\ IF RecordsOnlyHeld /\ task[refRow] # NoFolder
       THEN /\ \E writeOk \in BOOLEAN :
                 IF writeOk
                 THEN /\ recorded' = [recorded EXCEPT ![refRow] = TRUE]
                      /\ recFolder' = [recFolder EXCEPT ![refRow] =
                             IF @ = NoFolder THEN Folder(refB) ELSE @]
                 ELSE UNCHANGED <<recorded, recFolder>>
            /\ RefreshEnds
       ELSE Step("checked") /\ UNCHANGED <<recorded, recFolder>>
    /\ Untouched /\ UNCHANGED <<sent, task, fetching>>
    /\ UNCHANGED finVars /\ UNCHANGED history

RefreshMarks ==
    /\ NamesFolderFirst /\ ref = "checked"
    /\ \E writeOk \in BOOLEAN :
         IF writeOk
         THEN /\ sent' = sent \cup {refRow}
              /\ recFolder' = [recFolder EXCEPT ![refRow] = Folder(refB)]
              /\ Step("marked")
         ELSE RefreshEnds /\ UNCHANGED <<sent, recFolder>>
    /\ Untouched /\ UNCHANGED <<recorded, task, fetching>>
    /\ UNCHANGED finVars /\ UNCHANGED history

RefreshSubmits ==
    /\ ref = (IF NamesFolderFirst THEN "marked" ELSE "checked")
    /\ RemovedFirst(refRow)
    /\ \E answer \in {"taken", "refused", "lost"}, arrived \in BOOLEAN :
         /\ answer = "taken" => arrived
         /\ answer = "refused" => ~arrived
         /\ IF ~arrived \/ task[refRow] # NoFolder \/ fetching[refRow] # NoFolder
            THEN UNCHANGED <<task, fetching>>
            ELSE \/ task' = [task EXCEPT ![refRow] = Folder(refB)] /\ UNCHANGED fetching
                 \/ LateFetch /\ fetching' = [fetching EXCEPT ![refRow] = Folder(refB)]
                    /\ UNCHANGED task
         /\ IF answer = "lost" THEN RefreshEnds
            ELSE Step(IF answer = "taken" THEN "submitted" ELSE "refused")
         /\ asked' = IF arrived THEN asked \cup {refRow} ELSE asked
    /\ Untouched /\ UNCHANGED <<recorded, sent, recFolder, wrongDelete, ownersGone, late>>
    /\ UNCHANGED finVars

RefreshRecords ==
    /\ ref \in {"submitted", "refused"}
    /\ \E writeOk \in BOOLEAN :
         IF ~writeOk \/ recorded[refRow]
         THEN UNCHANGED <<recorded, sent, recFolder>>
         ELSE IF ~RecordsOnlyHeld /\ ref = "submitted" /\ owner[refRow] = refB
         THEN /\ recorded' = [recorded EXCEPT ![refRow] = TRUE]
              /\ recFolder' = [recFolder EXCEPT ![refRow] = Folder(refB)]
              /\ sent' = sent \ {refRow}
         ELSE IF RecordsOnlyHeld /\ task[refRow] # NoFolder
         THEN /\ recorded' = [recorded EXCEPT ![refRow] = TRUE]
              /\ sent' = sent \ {refRow} /\ UNCHANGED recFolder
         ELSE IF ref = "refused" /\ refRow \in sent
         THEN /\ sent' = sent \ {refRow}
              /\ recFolder' = [recFolder EXCEPT ![refRow] = NoFolder]
              /\ UNCHANGED recorded
         ELSE UNCHANGED <<recorded, sent, recFolder>>
    /\ RefreshEnds
    /\ Untouched /\ UNCHANGED <<task, fetching>>
    /\ UNCHANGED finVars /\ UNCHANGED history

RefreshStops ==
    /\ ref # "idle" /\ fin = "idle"
    /\ RefreshEnds
    /\ Untouched /\ UNCHANGED <<recorded, sent, recFolder, task, fetching>>
    /\ UNCHANGED finVars /\ UNCHANGED history

Confirm(t) ==
    /\ lane = "free" /\ t \in sent /\ t \notin owed
    /\ IF task[t] # NoFolder
       THEN /\ recorded' = [recorded EXCEPT ![t] = TRUE]
            /\ UNCHANGED recFolder
       ELSE /\ fetching[t] = NoFolder            \* FETCH_GRACE is over
            /\ recFolder' = [recFolder EXCEPT ![t] = NoFolder]
            /\ UNCHANGED recorded
    /\ sent' = sent \ {t}
    /\ Untouched /\ UNCHANGED <<task, fetching, lane>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

FetchLands(t) ==
    /\ fetching[t] # NoFolder
    /\ task' = [task EXCEPT ![t] = fetching[t]]
    /\ fetching' = [fetching EXCEPT ![t] = NoFolder]
    /\ UNCHANGED <<owner, recorded, sent, recFolder, deleted, active, lane,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

FetchFails(t) ==
    /\ fetching[t] # NoFolder
    /\ fetching' = [fetching EXCEPT ![t] = NoFolder]
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, deleted, active, lane,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

OwnerAdds(t) ==
    /\ OwnerAddsInScope /\ task[t] = NoFolder /\ fetching[t] = NoFolder
    /\ task' = [task EXCEPT ![t] = Mine]
    /\ UNCHANGED <<owner, recorded, sent, recFolder, fetching, deleted, active, lane,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

Of(b) == {t \in Rows : owner[t] = b}

Decide(b) ==
    /\ DecidesFirst /\ ~deleted[b] /\ lane = "free"
    /\ deleted' = [deleted EXCEPT ![b] = TRUE]
    /\ filesDeleted' = [filesDeleted EXCEPT ![b] = TRUE]
    /\ recorded' = [t \in Rows |-> recorded[t] /\ t \notin Of(b)]
    /\ sent' = sent \ Of(b)
    /\ owed' = owed \cup Of(b)
    /\ asked' = asked \ Of(b)
    /\ UNCHANGED <<owner, recFolder, task, fetching, active, lane, oldB, undone, wrongDelete,
                   ownersGone, late>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars

TickTakes ==
    /\ owed # {} /\ lane = "free" /\ fin = "idle"
    /\ lane' = "removal"
    /\ fin' = "taken" /\ finRows' = owed
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, fetching, deleted, active,
                   owed, finDone, oldB, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED history

FinishEnds ==
    /\ fin' = "idle" /\ finRows' = {} /\ finDone' = {}
    /\ IF lane = "refresh" THEN RefreshEnds
       ELSE lane' = "free" /\ UNCHANGED refVars

\* The delete reaches some of the hashes; the downloader's word that all of
\* them are gone, and which it held, may be lost. finDone: those it held, and
\* those too long ago sent for a fetch to bring them now.
RemovalDeletes ==
    /\ fin = "taken"
    /\ LET held == {t \in finRows : task[t] # NoFolder}
           takes == {t \in held : TakesOnlyOurs => task[t] # Mine} IN
       \E went \in SUBSET takes, answered \in BOOLEAN :
         /\ answered => went = takes
         /\ task' = [t \in Rows |-> IF t \in went THEN NoFolder ELSE task[t]]
         /\ wrongDelete' = (wrongDelete \/ went \cap asked # {})
         /\ ownersGone' = (ownersGone \/ \E t \in went : task[t] = Mine)
         /\ late' = IF ChangeHoldsLane THEN late ELSE late \cup (takes \ went)
         /\ IF answered
            THEN /\ fin' = "deleted"
                 /\ finDone' = {t \in finRows : WaitsOutFetch => t \in held \/ fetching[t] = NoFolder}
                 /\ UNCHANGED <<finRows, lane>> /\ UNCHANGED refVars
            ELSE FinishEnds
    /\ UNCHANGED <<owner, recorded, sent, recFolder, fetching, deleted, active,
                   owed, oldB, filesDeleted, undone, asked>>

LateLands(t) ==
    /\ t \in late
    /\ late' = late \ {t}
    /\ task' = [task EXCEPT ![t] = NoFolder]
    /\ wrongDelete' = (wrongDelete \/ (t \in asked /\ task[t] # NoFolder))
    /\ ownersGone' = (ownersGone \/ task[t] = Mine)
    /\ UNCHANGED <<owner, recorded, sent, recFolder, fetching, deleted, active, lane,
                   owed, oldB, filesDeleted, undone, asked>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars

RemovalDrops ==
    /\ fin = "deleted"
    /\ owed' = owed \ (IF lane = "refresh" THEN finRows ELSE finDone)
    /\ fin' = "idle" /\ finRows' = {} /\ finDone' = {}
    /\ lane' = IF lane = "refresh" THEN lane ELSE "free"
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, fetching, deleted, active,
                   oldB, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED history

RemovalStops ==
    /\ fin # "idle"
    /\ FinishEnds
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, fetching, deleted, active,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED history

OldDeletes(b) ==
    /\ ~DecidesFirst /\ ~deleted[b] /\ lane = "free"
    /\ lane' = "user" /\ oldB' = b
    /\ task' = [t \in Rows |-> IF owner[t] = b THEN NoFolder ELSE task[t]]
    /\ UNCHANGED <<owner, recorded, sent, recFolder, fetching, deleted, active,
                   owed, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

OldCommits ==
    /\ lane = "user"
    /\ deleted' = [deleted EXCEPT ![oldB] = TRUE]
    /\ filesDeleted' = [filesDeleted EXCEPT ![oldB] = TRUE]
    /\ lane' = "free" /\ oldB' = 0
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, fetching, active, owed, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

OldStops ==
    /\ lane = "user"
    /\ lane' = "free" /\ oldB' = 0
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, fetching, deleted, active,
                   owed, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

DisableKeepingFiles(b) ==
    /\ ~deleted[b]
    /\ deleted' = [deleted EXCEPT ![b] = TRUE]
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, fetching, active, lane,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

Enable(b) ==
    /\ ~On(b)
    /\ (b = Loser) => undone            \* a merged loser is refused (409)
    /\ deleted' = [deleted EXCEPT ![b] = FALSE]
    /\ active' = [active EXCEPT ![b] = TRUE]
    /\ filesDeleted' = [filesDeleted EXCEPT ![b] = FALSE]
    /\ UNCHANGED <<owner, recorded, sent, recFolder, task, fetching, lane, owed, oldB, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

\* The undo restores the loser's flags from the merge snapshot: it was
\* enabled or disabled before the merge.
Undo ==
    /\ UndoInScope /\ ~undone
    /\ UndoTakesLane => lane = "free"
    /\ owner' = [t \in Rows |-> IF owner[t] = Winner THEN Loser ELSE owner[t]]
    /\ \E wasDisabled \in BOOLEAN : deleted' = [deleted EXCEPT ![Loser] = wasDisabled]
    /\ active' = [active EXCEPT ![Loser] = TRUE]
    /\ undone' = TRUE
    /\ UNCHANGED <<recorded, sent, recFolder, task, fetching, lane, owed, oldB, filesDeleted>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

Next ==
    \/ \E t \in Rows : RefreshPicks(t) \/ FetchLands(t) \/ FetchFails(t) \/ Confirm(t)
                       \/ OwnerAdds(t) \/ LateLands(t)
    \/ RefreshLocks \/ RefreshReads \/ RefreshRemovesFirst \/ RefreshStops
    \/ RefreshChecks \/ RefreshMarks \/ RefreshSubmits \/ RefreshRecords
    \/ TickTakes \/ RemovalDeletes \/ RemovalDrops \/ RemovalStops
    \/ OldCommits \/ OldStops
    \/ \E b \in Bangumi :
         Decide(b) \/ OldDeletes(b) \/ DisableKeepingFiles(b) \/ Enable(b)
    \/ Undo

TypeOK ==
    /\ owner \in [Rows -> Bangumi]
    /\ task \in [Rows -> Bangumi \cup {NoFolder, Mine}]
    /\ fetching \in [Rows -> Bangumi \cup {NoFolder}]
    /\ sent \subseteq Rows /\ late \subseteq Rows
    /\ lane \in {"free", "refresh", "removal", "user"}
    /\ owed \subseteq Rows /\ finRows \subseteq Rows /\ finDone \subseteq finRows
    /\ fin \in {"idle", "taken", "deleted"}

(* Rules *)

\* After you disable or delete a bangumi and its files, each torrent of it is
\* gone from the downloader, or AutoBangumi still knows it has to delete it:
\* one that shows up late is never forgotten. The owner's own torrent of it is
\* no business of AutoBangumi's.
RemovedOrStillOwed ==
    \A t \in Rows :
        (filesDeleted[owner[t]] /\ deleted[owner[t]] /\ t \notin owed)
            => task[t] \in {NoFolder, Mine} /\ fetching[t] = NoFolder

\* A removal never deletes a torrent the owner added for themselves.
OwnersTorrentStays == ~ownersGone

\* A card that is on never counts an episode as downloaded when nothing of it
\* is in the downloader: the episode would never come.
DownloadedMeansInDownloader ==
    \A t \in Rows : (On(owner[t]) /\ recorded[t]) => task[t] # NoFolder \/ fetching[t] # NoFolder

\* A removal never deletes a torrent that was sent after the owner asked for
\* it (the card enabled again meanwhile).
RemovalSparesNewDownload == ~wrongDelete

\* AutoBangumi knows where each task's files are: the folder the row names, or,
\* for a row that names none, the folder its bangumi submits to. Rename and
\* status look for the files there. The settle moves one the owner added
\* there first (not here).
TaskRecordedWhereItIs ==
    \A t \in Rows : (task[t] \notin {NoFolder, Mine} /\ (NamesFolderFirst \/ ~InFlight(t)))
        => Known(t) = task[t]

\* Witness: a card is enabled again while its old torrent is still owed.
NeverEnabledWhileOwed == ~\E t \in owed : On(owner[t])

=============================================================================
