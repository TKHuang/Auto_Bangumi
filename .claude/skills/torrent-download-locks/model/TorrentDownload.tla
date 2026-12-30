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

   Refresh: scheduler/jobs/rss_refresh.py _trigger_downloads / _submit_one
     RefreshPicks    get_downloadable(), outside any lock
     RefreshLocks    changing(downloader=True): the lane
     RefreshReads    downloadable_with_owner(torrent_id), owner checked
     RefreshRemovesFirst  the row's hash is still owed to a removal
                     (finish_downloader_removals, submitting=True, in submit
                     and in _settle_other_folder): that delete runs first;
                     while it fails nothing is sent
     RefreshAdopts / RefreshClearsFolder  _settle_other_folder: a row whose
                     pikpak_cloud_path names another folder than its bangumi's
                     asks held_hashes; held -> record that folder, no submit;
                     not held -> clear the folder and commit, then submit
     RefreshSubmits  submit(...) -> downloader.add_torrents. qBittorrent up to
                     5.1 answers before it fetched the URL, so the task may
                     come later (FetchLands)
     RefreshRecords  mark_downloaded_if_downloadable + commit; the write can
                     fail (database is locked) and is then rolled back
   Disable, delete, bury or re-create with files: services/bangumi_rules.py
   and the others that call services/download_removal.py
     Decide          removing(...): one turn in the lane. It turns the card
                     off, queues the rows whose files go to be downloaded
                     again and writes a downloader_removal row per hash
                     (decide_removal). It reads every visible row of the card,
                     recorded or not
     TickTakes / RemovalDeletes / RemovalDrops  finish_downloader_removals,
                     right after the turn, in every rename tick and before a
                     submit: read what is owed, delete the torrents with their
                     files and read both gone, drop the rows. A hash the
                     downloader did not hold is dropped only once a fetch can
                     no longer bring it (FETCH_GRACE), or when it is sent
                     again right after
     RemovalStops    a timeout, a refusal, a failed write or a restart: what
                     is owed stays owed
     OldDeletes / OldCommits / OldStops  the code before (DecidesFirst =
                     FALSE): the files went first, and a later write turned
                     the card off, with its rows still recorded as downloaded
   Disable keeping files: one commit, no lane.
   Enable: services/bangumi_rules.py enable_rule (deleted=False, active=True).
   Undo: services/bangumi_merge.py undo_and_commit, called from
     api/v1/merge.py undo_merge; it holds the lane and the queue from its reads
     through its one commit, which moves the rows back to bangumi 2, names the
     winner's folder on each moved row with no pikpak_cloud_path and not
     downloaded, and restores bangumi 2's flags from the merge snapshot.

   A task's folder is the save path of the bangumi it was submitted for
   (Folder(b) == b). A submit of a hash the downloader already holds leaves
   that task where it is and reports success; the model takes it that a fetch
   still under way for the hash is that same task. recFolder is
   torrent.pikpak_cloud_path (set with downloaded=True, or by the undo).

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
    UndoRecordsWinnerFolder,    \* undo writes the winner's save path into a
                                \* moved-back row with no pikpak_cloud_path
    RefreshChecksHeld           \* rss_refresh.py: a row whose recorded folder
                                \* is not its bangumi's asks held_hashes first

Winner == 1
Loser == 2
Bangumi == {Winner, Loser}
NoFolder == 0
Folder(b) == b

VARIABLES owner, recorded, recFolder, task, fetching, deleted, active, lane,
          ref, refRow, refB, owed, fin, finRows, finDone, oldB,
          filesDeleted, undone, asked, wrongDelete
refVars == <<ref, refRow, refB>>
finVars == <<fin, finRows, finDone>>
history == <<asked, wrongDelete>>
vars == <<owner, recorded, recFolder, task, fetching, deleted, active, lane,
          ref, refRow, refB, owed, fin, finRows, finDone, oldB,
          filesDeleted, undone, asked, wrongDelete>>

On(b) == active[b] /\ ~deleted[b]
Downloadable(t) == ~recorded[t] /\ On(owner[t])
InFlight(t) == ref = "submitted" /\ refRow = t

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

RefreshPicks(t) ==
    /\ ref = "idle" /\ Downloadable(t)
    /\ ref' = "picked" /\ refRow' = t /\ refB' = owner[t]
    /\ UNCHANGED <<owner, recorded, recFolder, task, fetching, deleted, active, lane,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED finVars /\ UNCHANGED history

RefreshLocks ==
    /\ ref = "picked" /\ lane = "free"
    /\ lane' = "refresh"
    /\ ref' = "locked"
    /\ UNCHANGED <<owner, recorded, recFolder, task, fetching, deleted, active,
                   refRow, refB, owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED finVars /\ UNCHANGED history

RefreshEnds == ref' = "idle" /\ lane' = "free" /\ refRow' = 0 /\ refB' = 0

RefreshReads ==
    /\ ref = "locked"
    /\ IF Downloadable(refRow) /\ owner[refRow] = refB
       THEN ref' = "ready" /\ UNCHANGED <<lane, refRow, refB>>
       ELSE RefreshEnds
    /\ UNCHANGED <<owner, recorded, recFolder, task, fetching, deleted, active,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED finVars /\ UNCHANGED history

RemovedFirst(t) == SubmitRemovesFirst => t \notin owed

RefreshRemovesFirst ==
    /\ ref = "ready" /\ fin = "idle" /\ ~RemovedFirst(refRow)
    /\ fin' = "taken" /\ finRows' = {refRow}
    /\ UNCHANGED <<owner, recorded, recFolder, task, fetching, deleted, active, lane,
                   owed, finDone, oldB, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED history

\* A row that names another folder than its bangumi's (an undo left the
\* winner's folder on it): the refresh asks held_hashes. A held hash is not
\* submitted again; the refresh records the folder the row names
\* (RefreshAdopts). A hash not held loses the stale folder first, in its own
\* commit before the submit (RefreshClearsFolder); a failed write skips the row.
NamesOtherFolder(t) ==
    /\ RefreshChecksHeld
    /\ recFolder[t] # NoFolder /\ recFolder[t] # Folder(refB)

RefreshClearsFolder ==
    /\ ref = "ready" /\ RemovedFirst(refRow)
    /\ NamesOtherFolder(refRow) /\ task[refRow] = NoFolder
    /\ \E writeOk \in BOOLEAN :
         IF writeOk
         THEN /\ recFolder' = [recFolder EXCEPT ![refRow] = NoFolder]
              /\ UNCHANGED lane /\ UNCHANGED refVars
         ELSE RefreshEnds /\ UNCHANGED recFolder
    /\ UNCHANGED <<owner, recorded, task, fetching, deleted, active,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED finVars /\ UNCHANGED history

RefreshSubmits ==
    /\ ref = "ready" /\ RemovedFirst(refRow) /\ ~NamesOtherFolder(refRow)
    /\ IF task[refRow] # NoFolder \/ fetching[refRow] # NoFolder
       THEN UNCHANGED <<task, fetching>>
       ELSE \/ task' = [task EXCEPT ![refRow] = Folder(refB)] /\ UNCHANGED fetching
            \/ LateFetch /\ fetching' = [fetching EXCEPT ![refRow] = Folder(refB)] /\ UNCHANGED task
    /\ ref' = "submitted"
    /\ asked' = asked \cup {refRow}
    /\ UNCHANGED <<owner, recorded, recFolder, deleted, active, lane,
                   refRow, refB, owed, oldB, filesDeleted, undone, wrongDelete>>
    /\ UNCHANGED finVars

FetchLands(t) ==
    /\ fetching[t] # NoFolder
    /\ task' = [task EXCEPT ![t] = fetching[t]]
    /\ fetching' = [fetching EXCEPT ![t] = NoFolder]
    /\ UNCHANGED <<owner, recorded, recFolder, deleted, active, lane,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

RefreshAdopts ==
    /\ ref = "ready" /\ RemovedFirst(refRow)
    /\ NamesOtherFolder(refRow) /\ task[refRow] # NoFolder
    /\ \E writeOk \in BOOLEAN :
         IF writeOk THEN recorded' = [recorded EXCEPT ![refRow] = TRUE]
         ELSE UNCHANGED recorded
    /\ RefreshEnds
    /\ UNCHANGED <<owner, recFolder, task, fetching, deleted, active,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED finVars /\ UNCHANGED history

RefreshRecords ==
    /\ ref = "submitted"
    /\ \E writeOk \in BOOLEAN :
         IF writeOk /\ ~recorded[refRow] /\ owner[refRow] = refB
         THEN /\ recorded' = [recorded EXCEPT ![refRow] = TRUE]
              /\ recFolder' = [recFolder EXCEPT ![refRow] = Folder(refB)]
         ELSE UNCHANGED <<recorded, recFolder>>
    /\ RefreshEnds
    /\ UNCHANGED <<owner, task, fetching, deleted, active,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED finVars /\ UNCHANGED history

Of(b) == {t \in Rows : owner[t] = b}

Decide(b) ==
    /\ DecidesFirst /\ ~deleted[b] /\ lane = "free"
    /\ deleted' = [deleted EXCEPT ![b] = TRUE]
    /\ filesDeleted' = [filesDeleted EXCEPT ![b] = TRUE]
    /\ recorded' = [t \in Rows |-> recorded[t] /\ t \notin Of(b)]
    /\ owed' = owed \cup Of(b)
    /\ asked' = asked \ Of(b)
    /\ UNCHANGED <<owner, recFolder, task, fetching, active, lane, oldB, undone, wrongDelete>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars

TickTakes ==
    /\ owed # {} /\ lane = "free" /\ fin = "idle"
    /\ lane' = "removal"
    /\ fin' = "taken" /\ finRows' = owed
    /\ UNCHANGED <<owner, recorded, recFolder, task, fetching, deleted, active,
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
    /\ LET held == {t \in finRows : task[t] # NoFolder} IN
       \E went \in SUBSET held, answered \in BOOLEAN :
         /\ answered => went = held
         /\ task' = [t \in Rows |-> IF t \in went THEN NoFolder ELSE task[t]]
         /\ wrongDelete' = (wrongDelete \/ went \cap asked # {})
         /\ IF answered
            THEN /\ fin' = "deleted"
                 /\ finDone' = {t \in finRows : WaitsOutFetch => t \in held \/ fetching[t] = NoFolder}
                 /\ UNCHANGED <<finRows, lane>> /\ UNCHANGED refVars
            ELSE FinishEnds
    /\ UNCHANGED <<owner, recorded, recFolder, fetching, deleted, active,
                   owed, oldB, filesDeleted, undone, asked>>

RemovalDrops ==
    /\ fin = "deleted"
    /\ owed' = owed \ (IF lane = "refresh" THEN finRows ELSE finDone)
    /\ fin' = "idle" /\ finRows' = {} /\ finDone' = {}
    /\ lane' = IF lane = "refresh" THEN lane ELSE "free"
    /\ UNCHANGED <<owner, recorded, recFolder, task, fetching, deleted, active,
                   oldB, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED history

RemovalStops ==
    /\ fin # "idle"
    /\ FinishEnds
    /\ UNCHANGED <<owner, recorded, recFolder, task, fetching, deleted, active,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED history

OldDeletes(b) ==
    /\ ~DecidesFirst /\ ~deleted[b] /\ lane = "free"
    /\ lane' = "user" /\ oldB' = b
    /\ task' = [t \in Rows |-> IF owner[t] = b THEN NoFolder ELSE task[t]]
    /\ UNCHANGED <<owner, recorded, recFolder, fetching, deleted, active,
                   owed, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

OldCommits ==
    /\ lane = "user"
    /\ deleted' = [deleted EXCEPT ![oldB] = TRUE]
    /\ filesDeleted' = [filesDeleted EXCEPT ![oldB] = TRUE]
    /\ lane' = "free" /\ oldB' = 0
    /\ UNCHANGED <<owner, recorded, recFolder, task, fetching, active, owed, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

OldStops ==
    /\ lane = "user"
    /\ lane' = "free" /\ oldB' = 0
    /\ UNCHANGED <<owner, recorded, recFolder, task, fetching, deleted, active,
                   owed, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

DisableKeepingFiles(b) ==
    /\ ~deleted[b]
    /\ deleted' = [deleted EXCEPT ![b] = TRUE]
    /\ UNCHANGED <<owner, recorded, recFolder, task, fetching, active, lane,
                   owed, oldB, filesDeleted, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

Enable(b) ==
    /\ ~On(b)
    /\ (b = Loser) => undone            \* a merged loser is refused (409)
    /\ deleted' = [deleted EXCEPT ![b] = FALSE]
    /\ active' = [active EXCEPT ![b] = TRUE]
    /\ filesDeleted' = [filesDeleted EXCEPT ![b] = FALSE]
    /\ UNCHANGED <<owner, recorded, recFolder, task, fetching, lane, owed, oldB, undone>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

\* The undo restores the loser's flags from the merge snapshot: it was
\* enabled or disabled before the merge.
Undo ==
    /\ UndoInScope /\ ~undone
    /\ UndoTakesLane => lane = "free"
    /\ owner' = [t \in Rows |-> IF owner[t] = Winner THEN Loser ELSE owner[t]]
    /\ recFolder' = [t \in Rows |->
                       IF UndoRecordsWinnerFolder /\ owner[t] = Winner
                          /\ recFolder[t] = NoFolder
                       THEN Folder(Winner) ELSE recFolder[t]]
    /\ \E wasDisabled \in BOOLEAN : deleted' = [deleted EXCEPT ![Loser] = wasDisabled]
    /\ active' = [active EXCEPT ![Loser] = TRUE]
    /\ undone' = TRUE
    /\ UNCHANGED <<recorded, task, fetching, lane, owed, oldB, filesDeleted>>
    /\ UNCHANGED refVars /\ UNCHANGED finVars /\ UNCHANGED history

Next ==
    \/ \E t \in Rows : RefreshPicks(t) \/ FetchLands(t)
    \/ RefreshLocks \/ RefreshReads \/ RefreshRemovesFirst
    \/ RefreshSubmits \/ RefreshAdopts \/ RefreshClearsFolder \/ RefreshRecords
    \/ TickTakes \/ RemovalDeletes \/ RemovalDrops \/ RemovalStops
    \/ OldCommits \/ OldStops
    \/ \E b \in Bangumi :
         Decide(b) \/ OldDeletes(b) \/ DisableKeepingFiles(b) \/ Enable(b)
    \/ Undo

TypeOK ==
    /\ owner \in [Rows -> Bangumi]
    /\ task \in [Rows -> Bangumi \cup {NoFolder}]
    /\ fetching \in [Rows -> Bangumi \cup {NoFolder}]
    /\ lane \in {"free", "refresh", "removal", "user"}
    /\ owed \subseteq Rows /\ finRows \subseteq Rows /\ finDone \subseteq finRows
    /\ fin \in {"idle", "taken", "deleted"}

(* Rules *)

\* After you disable or delete a bangumi and its files, each torrent of it is
\* gone from the downloader, or AutoBangumi still knows it has to delete it:
\* one that shows up late is never forgotten.
RemovedOrStillOwed ==
    \A t \in Rows :
        (filesDeleted[owner[t]] /\ deleted[owner[t]] /\ t \notin owed)
            => task[t] = NoFolder /\ fetching[t] = NoFolder

\* A card that is on never counts an episode as downloaded when nothing of it
\* is in the downloader: the episode would never come.
DownloadedMeansInDownloader ==
    \A t \in Rows : (On(owner[t]) /\ recorded[t]) => task[t] # NoFolder \/ fetching[t] # NoFolder

\* A removal never deletes a torrent that was sent after the owner asked for
\* it (the card enabled again meanwhile).
RemovalSparesNewDownload == ~wrongDelete

\* AutoBangumi knows where each task's files are: the folder it recorded, or,
\* for a row not recorded yet, the folder its bangumi submits to. Rename,
\* status and PikPak delete and move look for the files there.
TaskRecordedWhereItIs ==
    \A t \in Rows : (task[t] # NoFolder /\ ~InFlight(t)) => Known(t) = task[t]

\* Witness: a card is enabled again while its old torrent is still owed.
NeverEnabledWhileOwed == ~\E t \in owed : On(owner[t])

=============================================================================
