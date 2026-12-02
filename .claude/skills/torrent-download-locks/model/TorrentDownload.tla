---------------------------- MODULE TorrentDownload ----------------------------
(* Torrent rows of two bangumi, the downloader's tasks for them, the scheduled
   refresh that submits them one at a time, and the WebUI requests that race
   it. Bangumi 1 won a merge and bangumi 2 lost it: every row was moved from
   2 to 1, and 2 is deleted=True, active=False until an undo.

   Refresh: scheduler/jobs/rss_refresh.py _trigger_downloads / _submit_one
     RefreshPicks    get_downloadable(), outside any lock      (:140)
     RefreshLocks    async with serialized(session): the one change
                     queue (concurrency/mutation.py); a per-bangumi lock
                     here, which allows more than the queue does
     RefreshReads    downloadable_with_owner(torrent_id), owner checked (:153)
     RefreshAdopts / RefreshClearsFolder  _settle_other_folder: a row whose
                     pikpak_cloud_path names another folder than its bangumi's
                     asks held_hashes; held -> record that folder, no submit;
                     not held -> clear the folder and commit, then submit
     RefreshSubmits  submit(...) -> downloader.add_torrents
     RefreshRecords  mark_downloaded_if_downloadable + commit; the write can
                     fail (database is locked) and is then rolled back
   Disable / delete with files: services/bangumi_rules.py _disable_rule
     (serialized(session); the model keeps no lock for keep-files)
     DwfLocks / DwfReads (owned_hashes: every visible row of the bangumi)
     / DwfDeletes (downloader.torrents_delete) / DwfCommits (deleted=True)
   Disable keeping files: same function, no lock, one commit.
   Enable: services/bangumi_rules.py enable_rule (deleted=False, active=True).
   Undo: services/bangumi_merge.py undo_and_commit, called from
     api/v1/merge.py undo_merge; it holds the queue from its reads
     through its one commit (when the merge moved rows), which moves the rows
     back to bangumi 2, names the winner's folder on each moved row with no
     pikpak_cloud_path and not downloaded, and restores bangumi 2's flags
     from the merge snapshot.

   A task's folder is the save path of the bangumi it was submitted for
   (Folder(b) == b). A submit of a hash the downloader already holds leaves
   that task where it is and reports success. recFolder is
   torrent.pikpak_cloud_path (set with downloaded=True, or by the undo). *)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Rows,
    RefreshHoldsLock,           \* rss_refresh.py:145
    DisableWithFilesTakesLock,  \* bangumi_rules.py:372 (and delete_rule :290)
    UndoTakesLocks,             \* bangumi_merge.py undo_and_commit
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

VARIABLES owner, recorded, recFolder, task, deleted, active, lock,
          ref, refRow, refB, dwf, dwfB, dwfSnap, filesDeleted, undone
vars == <<owner, recorded, recFolder, task, deleted, active, lock,
          ref, refRow, refB, dwf, dwfB, dwfSnap, filesDeleted, undone>>

Downloadable(t) ==
    ~recorded[t] /\ active[owner[t]] /\ ~deleted[owner[t]]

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
    /\ deleted = [b \in Bangumi |-> b = Loser]
    /\ active = [b \in Bangumi |-> b = Winner]
    /\ lock = [b \in Bangumi |-> "free"]
    /\ ref = "idle" /\ refRow = 0 /\ refB = 0
    /\ dwf = "idle" /\ dwfB = 0 /\ dwfSnap = {}
    /\ filesDeleted = [b \in Bangumi |-> FALSE]
    /\ undone = FALSE

RefreshPicks(t) ==
    /\ ref = "idle" /\ Downloadable(t)
    /\ ref' = "picked" /\ refRow' = t /\ refB' = owner[t]
    /\ UNCHANGED <<owner, recorded, recFolder, task, deleted, active, lock,
                   dwf, dwfB, dwfSnap, filesDeleted, undone>>

RefreshLocks ==
    /\ ref = "picked"
    /\ RefreshHoldsLock => lock[refB] = "free"
    /\ lock' = IF RefreshHoldsLock THEN [lock EXCEPT ![refB] = "refresh"] ELSE lock
    /\ ref' = "locked"
    /\ UNCHANGED <<owner, recorded, recFolder, task, deleted, active,
                   refRow, refB, dwf, dwfB, dwfSnap, filesDeleted, undone>>

Release(b) == IF RefreshHoldsLock THEN [lock EXCEPT ![b] = "free"] ELSE lock

RefreshReads ==
    /\ ref = "locked"
    /\ IF Downloadable(refRow) /\ owner[refRow] = refB
       THEN ref' = "ready" /\ UNCHANGED <<lock, refRow, refB>>
       ELSE ref' = "idle" /\ lock' = Release(refB) /\ refRow' = 0 /\ refB' = 0
    /\ UNCHANGED <<owner, recorded, recFolder, task, deleted, active,
                   dwf, dwfB, dwfSnap, filesDeleted, undone>>

\* A row that names another folder than its bangumi's (an undo left the
\* winner's folder on it): the refresh asks held_hashes. A held hash is not
\* submitted again; the refresh records the folder the row names
\* (RefreshAdopts). A hash not held loses the stale folder first, in its own
\* commit before the submit (RefreshClearsFolder); a failed write skips the row.
NamesOtherFolder(t) ==
    /\ RefreshChecksHeld
    /\ recFolder[t] # NoFolder /\ recFolder[t] # Folder(refB)

RefreshClearsFolder ==
    /\ ref = "ready" /\ NamesOtherFolder(refRow) /\ task[refRow] = NoFolder
    /\ \E writeOk \in BOOLEAN :
         IF writeOk
         THEN /\ recFolder' = [recFolder EXCEPT ![refRow] = NoFolder]
              /\ UNCHANGED <<ref, lock, refRow, refB>>
         ELSE /\ ref' = "idle" /\ lock' = Release(refB) /\ refRow' = 0 /\ refB' = 0
              /\ UNCHANGED recFolder
    /\ UNCHANGED <<owner, recorded, task, deleted, active, dwf, dwfB, dwfSnap,
                   filesDeleted, undone>>

RefreshSubmits ==
    /\ ref = "ready" /\ ~NamesOtherFolder(refRow)
    /\ task' = [task EXCEPT ![refRow] = IF @ = NoFolder THEN Folder(refB) ELSE @]
    /\ ref' = "submitted"
    /\ UNCHANGED <<owner, recorded, recFolder, deleted, active, lock,
                   refRow, refB, dwf, dwfB, dwfSnap, filesDeleted, undone>>

RefreshAdopts ==
    /\ ref = "ready" /\ NamesOtherFolder(refRow) /\ task[refRow] # NoFolder
    /\ \E writeOk \in BOOLEAN :
         IF writeOk THEN recorded' = [recorded EXCEPT ![refRow] = TRUE]
         ELSE UNCHANGED recorded
    /\ ref' = "idle" /\ lock' = Release(refB) /\ refRow' = 0 /\ refB' = 0
    /\ UNCHANGED <<owner, recFolder, task, deleted, active, dwf, dwfB, dwfSnap,
                   filesDeleted, undone>>

RefreshRecords ==
    /\ ref = "submitted"
    /\ \E writeOk \in BOOLEAN :
         IF writeOk /\ ~recorded[refRow] /\ owner[refRow] = refB
         THEN /\ recorded' = [recorded EXCEPT ![refRow] = TRUE]
              /\ recFolder' = [recFolder EXCEPT ![refRow] = Folder(refB)]
         ELSE UNCHANGED <<recorded, recFolder>>
    /\ ref' = "idle" /\ lock' = Release(refB) /\ refRow' = 0 /\ refB' = 0
    /\ UNCHANGED <<owner, task, deleted, active, dwf, dwfB, dwfSnap,
                   filesDeleted, undone>>

DwfLocks(b) ==
    /\ dwf = "idle" /\ ~deleted[b]
    /\ DisableWithFilesTakesLock => lock[b] = "free"
    /\ lock' = IF DisableWithFilesTakesLock THEN [lock EXCEPT ![b] = "user"] ELSE lock
    /\ dwf' = "locked" /\ dwfB' = b
    /\ UNCHANGED <<owner, recorded, recFolder, task, deleted, active,
                   ref, refRow, refB, dwfSnap, filesDeleted, undone>>

DwfReads ==
    /\ dwf = "locked"
    /\ dwfSnap' = {t \in Rows : owner[t] = dwfB}
    /\ dwf' = "read"
    /\ UNCHANGED <<owner, recorded, recFolder, task, deleted, active, lock,
                   ref, refRow, refB, dwfB, filesDeleted, undone>>

DwfDeletes ==
    /\ dwf = "read"
    /\ task' = [t \in Rows |-> IF t \in dwfSnap THEN NoFolder ELSE task[t]]
    /\ dwf' = "deleted"
    /\ UNCHANGED <<owner, recorded, recFolder, deleted, active, lock,
                   ref, refRow, refB, dwfB, dwfSnap, filesDeleted, undone>>

DwfCommits ==
    /\ dwf = "deleted"
    /\ deleted' = [deleted EXCEPT ![dwfB] = TRUE]
    /\ filesDeleted' = [filesDeleted EXCEPT ![dwfB] = TRUE]
    /\ lock' = IF DisableWithFilesTakesLock THEN [lock EXCEPT ![dwfB] = "free"] ELSE lock
    /\ dwf' = "idle" /\ dwfB' = 0 /\ dwfSnap' = {}
    /\ UNCHANGED <<owner, recorded, recFolder, task, active, ref, refRow, refB, undone>>

DisableKeepingFiles(b) ==
    /\ ~deleted[b]
    /\ deleted' = [deleted EXCEPT ![b] = TRUE]
    /\ UNCHANGED <<owner, recorded, recFolder, task, active, lock, ref, refRow,
                   refB, dwf, dwfB, dwfSnap, filesDeleted, undone>>

Enable(b) ==
    /\ ~(deleted[b] = FALSE /\ active[b] = TRUE)
    /\ (b = Loser) => undone            \* a merged loser is refused (409)
    /\ deleted' = [deleted EXCEPT ![b] = FALSE]
    /\ active' = [active EXCEPT ![b] = TRUE]
    /\ filesDeleted' = [filesDeleted EXCEPT ![b] = FALSE]
    /\ UNCHANGED <<owner, recorded, recFolder, task, lock, ref, refRow, refB,
                   dwf, dwfB, dwfSnap, undone>>

\* The undo restores the loser's flags from the merge snapshot: it was
\* enabled or disabled before the merge.
Undo ==
    /\ UndoInScope /\ ~undone
    /\ UndoTakesLocks => (lock[Winner] = "free" /\ lock[Loser] = "free")
    /\ owner' = [t \in Rows |-> IF owner[t] = Winner THEN Loser ELSE owner[t]]
    /\ recFolder' = [t \in Rows |->
                       IF UndoRecordsWinnerFolder /\ owner[t] = Winner
                          /\ recFolder[t] = NoFolder
                       THEN Folder(Winner) ELSE recFolder[t]]
    /\ \E wasDisabled \in BOOLEAN : deleted' = [deleted EXCEPT ![Loser] = wasDisabled]
    /\ active' = [active EXCEPT ![Loser] = TRUE]
    /\ undone' = TRUE
    /\ UNCHANGED <<recorded, task, lock, ref, refRow, refB,
                   dwf, dwfB, dwfSnap, filesDeleted>>

Next ==
    \/ \E t \in Rows : RefreshPicks(t)
    \/ RefreshLocks \/ RefreshReads \/ RefreshSubmits \/ RefreshAdopts
    \/ RefreshClearsFolder
    \/ RefreshRecords
    \/ \E b \in Bangumi : DwfLocks(b)
    \/ DwfReads \/ DwfDeletes \/ DwfCommits
    \/ \E b \in Bangumi : DisableKeepingFiles(b)
    \/ \E b \in Bangumi : Enable(b)
    \/ Undo

TypeOK ==
    /\ owner \in [Rows -> Bangumi]
    /\ task \in [Rows -> Bangumi \cup {NoFolder}]
    /\ lock \in [Bangumi -> {"free", "refresh", "user"}]

(* Rules *)

\* After you disable or delete a bangumi and its files, the downloader holds
\* no task of that bangumi, so no file of it is downloaded later.
NoTaskAfterDeleteWithFiles ==
    \A t \in Rows :
        (filesDeleted[owner[t]] /\ deleted[owner[t]]) => task[t] = NoFolder

\* AutoBangumi knows where each task's files are: the folder it recorded, or,
\* for a row not recorded yet, the folder its bangumi submits to. Rename,
\* status and PikPak delete and move look for the files there.
TaskRecordedWhereItIs ==
    \A t \in Rows : (task[t] # NoFolder /\ ~InFlight(t)) => Known(t) = task[t]

=============================================================================
