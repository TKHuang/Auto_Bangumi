------------------------------ MODULE CardStatus ------------------------------
(* One episode of a homepage card, the downloads of its torrent and the
   in-memory downloader snapshot that overlays the database.

   PikPak keeps every download's task, all under one hash. A download k is
   asked for by its own key (its task, or its video's file ID). The database
   decides done (Done): k's video is the episode's official one in the
   library, or k is the torrent's newest download, complete, and the torrent
   was not queued again (queued) since. The episode is there while either is.
   since[k] is when the database last learned it (finished_at, seen_at).
   A published snapshot hides k only when it saw k broken (error, missing)
   and its scan started after since[k]. CloudStatus runs at most one scan
   (SingleFlight); a failed scan keeps the snapshot (KeepOnFail). A scan
   reads only the keys that are done on an enabled card (done_downloads,
   read before the scan starts); a finished scan replaces what the snapshot
   holds of the keys it read and keeps the others with their old time
   (KeepUnscanned). Restart loses the snapshot.

   Qbit: qBittorrent has one task per hash and no ledger. A download again
   uses the same key, and nothing is official. When the files are deleted on
   the disk it goes on saying that they are there (silent), so no scan sees
   it: only the settle does, once something asks it to look (SettleLooks,
   services/renamer.py). It writes that nothing is there to watch (WritesLoss:
   renamed_at is cleared), and that it is again when the owner put it back.

   ByHash and OfficialFirst are the design before "a download speaks only for
   itself": a key was the hash, answered by the best task of it; and only the
   torrent's newest download counted, so a download again hid the video. *)
EXTENDS Integers

CONSTANTS MaxT, Downloads, Runners, Qbit, SingleFlight, KeepOnFail, TimeRule, CloudUpgrades,
          ReadFailIsMissing, KeepUnscanned, ByHash, OfficialFirst, WritesLoss

VARIABLES now, state, cloud, since, lastBreak, newest, queued, official, scan, snap, sawBreak, enabled,
          silent,  \* the downloader says that broken files are there
          lost     \* the last look of the settle found none of the files
db == <<state, since, newest, queued, official, lost>>
vars == <<now, db, cloud, silent, lastBreak, scan, snap, sawBreak, enabled>>

R == 1..Runners
K == 1..Downloads
NoSnap == [has |-> FALSE, at |-> 0, seen |-> "none"]
NoScan == [ph |-> "idle", at |-> 0, asked |-> {}, seen |-> [k \in K |-> "none"]]

Done(k) == \/ OfficialFirst /\ k = official
           \/ k = newest /\ ~queued /\ state[k] = "complete"
Hidden(k) == snap[k].has /\ snap[k].seen = "broken" /\ (TimeRule => snap[k].at > since[k])
Counted(k) == Done(k) /\ ~Hidden(k)
Upgraded == CloudUpgrades /\ \E k \in K : snap[k].has /\ snap[k].seen = "done"
Shown == (\E k \in K : Counted(k)) \/ Upgraded

Init ==
    /\ now = 0
    /\ state = [k \in K |-> IF k = 1 THEN "live" ELSE "none"]
    /\ cloud = [k \in K |-> IF k = 1 THEN "running" ELSE "none"]
    /\ since = [k \in K |-> 0] /\ lastBreak = [k \in K |-> -1]
    /\ newest = 1 /\ queued = FALSE
    /\ official = 0
    /\ scan = [r \in R |-> NoScan]
    /\ snap = [k \in K |-> NoSnap]
    /\ sawBreak = [k \in K |-> FALSE]
    /\ enabled = TRUE
    /\ silent = FALSE /\ lost = FALSE

Tick == now < MaxT /\ now' = now + 1
        /\ UNCHANGED <<db, cloud, silent, lastBreak, scan, snap, sawBreak, enabled>>

\* The owner's Download (bangumi_download.queue_for_owner): the torrent waits
\* to be sent. The old task and the official video stay as they are.
\* qBittorrent: renamed_at cleared; its one task loads broken files again.
Redownload ==
    /\ state[newest] # "live" /\ ~queued
    /\ IF Qbit
       THEN /\ state' = [state EXCEPT ![1] = "live"]
            /\ cloud' = [cloud EXCEPT ![1] = IF @ = "broken" THEN "running" ELSE @]
            /\ sawBreak' = [sawBreak EXCEPT ![1] = FALSE]
            /\ silent' = FALSE /\ lost' = FALSE
            /\ UNCHANGED queued
       ELSE queued' = TRUE /\ UNCHANGED <<state, cloud, silent, lost, sawBreak>>
    /\ UNCHANGED <<now, since, newest, official, lastBreak, scan, snap, enabled>>

\* The dispatch starts the new attempt.
Send ==
    /\ queued /\ newest < Downloads
    /\ newest' = newest + 1 /\ queued' = FALSE
    /\ state' = [state EXCEPT ![newest + 1] = "live"]
    /\ cloud' = [cloud EXCEPT ![newest + 1] = "running"]
    /\ UNCHANGED <<now, since, official, lost, silent, lastBreak, scan, snap, sawBreak, enabled>>

\* The attempt ends complete (qBittorrent: the renamer renames), only when
\* its files are there; or it fails, refused or by its task.
Complete ==
    /\ state[newest] = "live" /\ cloud[newest] # "broken"
    /\ state' = [state EXCEPT ![newest] = "complete"]
    /\ since' = [since EXCEPT ![newest] = now]
    /\ cloud' = [cloud EXCEPT ![newest] = "done"]
    /\ sawBreak' = [sawBreak EXCEPT ![newest] = FALSE]
    /\ UNCHANGED <<now, newest, queued, official, lost, silent, lastBreak, scan, snap, enabled>>

\* A look of the settle at a download it named: something asked for it (an
\* edit, "rename again", a retry).
SettleLooks ==
    /\ Qbit /\ state[1] \in {"complete", "gone"} /\ cloud[1] \in {"done", "broken"}
    /\ lost' = (cloud[1] = "broken")
    /\ state' = [state EXCEPT ![1] = IF cloud[1] = "done" THEN "complete" ELSE IF WritesLoss THEN "gone" ELSE @]
    /\ since' = [since EXCEPT ![1] = IF state[1] = "gone" /\ cloud[1] = "done" THEN now ELSE @]
    /\ UNCHANGED <<now, newest, queued, official, cloud, silent, lastBreak, scan, snap, sawBreak, enabled>>

Fail ==
    /\ ~Qbit /\ state[newest] = "live"
    /\ state' = [state EXCEPT ![newest] = "failed"]
    /\ cloud' = [cloud EXCEPT ![newest] = "broken"]
    /\ lastBreak' = [lastBreak EXCEPT ![newest] = now]
    /\ UNCHANGED <<now, since, newest, queued, official, lost, silent, scan, snap, sawBreak, enabled>>

\* A PLACE or REPLACE commits, also one of an older download, after a live
\* read of the video.
Place(k) ==
    /\ ~Qbit /\ state[k] = "complete" /\ cloud[k] = "done" /\ official # k
    /\ official' = k
    /\ since' = [since EXCEPT ![k] = now]
    /\ UNCHANGED <<now, state, cloud, newest, queued, lost, silent, lastBreak, scan, snap, sawBreak, enabled>>

\* The ledger reads the official video by its ID: there, or gone.
LedgerReads ==
    /\ official # 0
    /\ \/ /\ cloud[official] = "done"
          /\ since' = [since EXCEPT ![official] = now]
          /\ UNCHANGED <<state, official>>
       \/ /\ cloud[official] = "broken"
          /\ official' = 0 /\ state' = [state EXCEPT ![official] = "gone"]
          /\ UNCHANGED since
    /\ UNCHANGED <<now, cloud, newest, queued, lost, silent, lastBreak, scan, snap, sawBreak, enabled>>

\* The task errors or its files are deleted; the owner puts them back.
Break(k) ==
    /\ cloud[k] \in {"running", "done"}
    /\ cloud' = [cloud EXCEPT ![k] = "broken"]
    /\ silent' \in IF Qbit /\ cloud[k] = "done" THEN BOOLEAN ELSE {FALSE}
    /\ lastBreak' = [lastBreak EXCEPT ![k] = now]
    /\ UNCHANGED <<now, db, scan, snap, sawBreak, enabled>>

Mend(k) ==
    /\ state[k] = "complete" \/ (Qbit /\ state[k] = "gone")
    /\ cloud[k] = "broken"
    /\ cloud' = [cloud EXCEPT ![k] = "done"]
    /\ sawBreak' = [sawBreak EXCEPT ![k] = FALSE]
    /\ silent' = FALSE
    /\ UNCHANGED <<now, db, lastBreak, scan, snap, enabled>>

\* The owner disables the card keeping its files, or enables it again:
\* neither touches the cloud or the database's done.
Toggle == enabled' = ~enabled
          /\ UNCHANGED <<now, db, cloud, silent, lastBreak, scan, snap, sawBreak>>

Idle(r) == scan[r].ph = "idle"

ScanStart(r) ==
    /\ Idle(r) /\ (SingleFlight => \A o \in R : Idle(o))
    /\ scan' = [scan EXCEPT ![r] = [NoScan EXCEPT !.ph = "started", !.at = now,
                                    !.asked = {k \in K : enabled /\ Done(k)}]]
    /\ UNCHANGED <<now, db, cloud, silent, lastBreak, snap, sawBreak, enabled>>

\* With ByHash the best task of the hash answers for every download of it.
Best == IF \E k \in K : cloud[k] = "done" THEN "done"
        ELSE IF \E k \in K : cloud[k] = "running" THEN "running" ELSE "broken"

\* With ReadFailIsMissing, a folder PikPak could not read is taken for
\* missing files: the scan reads "broken" whatever the cloud holds. Without
\* it, that read raises (ScanFail).
Answers(k) == (IF ByHash THEN {Best} ELSE IF silent THEN {"done"} ELSE {cloud[k]})
              \cup (IF ReadFailIsMissing THEN {"broken"} ELSE {})

ScanRead(r) ==
    /\ scan[r].ph = "started"
    /\ \E seen \in [K -> {"none", "running", "done", "broken"}] :
        /\ \A k \in K : IF k \in scan[r].asked THEN seen[k] \in Answers(k) ELSE seen[k] = "none"
        /\ scan' = [scan EXCEPT ![r].ph = "read", ![r].seen = seen]
    /\ UNCHANGED <<now, db, cloud, silent, lastBreak, snap, sawBreak, enabled>>

ScanPublish(r) ==
    /\ scan[r].ph = "read"
    /\ scan' = [scan EXCEPT ![r] = NoScan]
    /\ snap' = [k \in K |-> IF k \in scan[r].asked
                            THEN [has |-> TRUE, at |-> scan[r].at, seen |-> scan[r].seen[k]]
                            ELSE IF KeepUnscanned THEN snap[k] ELSE NoSnap]
    /\ sawBreak' = [k \in K |-> sawBreak[k] \/ (/\ scan[r].seen[k] = "broken" /\ cloud[k] = "broken"
                                                /\ scan[r].at > since[k])]
    /\ UNCHANGED <<now, db, cloud, silent, lastBreak, enabled>>

\* PikPak unreachable, a timeout. Without KeepOnFail an error answers {}.
ScanFail(r) ==
    /\ scan[r].ph \in {"started", "read"}
    /\ scan' = [scan EXCEPT ![r] = NoScan]
    /\ snap' = [k \in K |-> IF KeepOnFail \/ k \notin scan[r].asked THEN snap[k] ELSE NoSnap]
    /\ UNCHANGED <<now, db, cloud, silent, lastBreak, sawBreak, enabled>>

Restart ==
    /\ scan' = [r \in R |-> NoScan]
    /\ snap' = [k \in K |-> NoSnap] /\ sawBreak' = [k \in K |-> FALSE]
    /\ UNCHANGED <<now, db, cloud, silent, lastBreak, enabled>>

Next == Tick \/ Redownload \/ Send \/ Complete \/ SettleLooks \/ Fail \/ LedgerReads \/ Restart \/ Toggle
        \/ (\E k \in K : Place(k) \/ Break(k) \/ Mend(k))
        \/ (\E r \in R : ScanStart(r) \/ ScanRead(r) \/ ScanPublish(r) \/ ScanFail(r))

-----------------------------------------------------------------------------
TypeOK ==
    /\ now \in 0..MaxT /\ since \in [K -> 0..MaxT] /\ lastBreak \in [K -> -1..MaxT]
    /\ state \in [K -> {"none", "live", "complete", "failed", "gone"}]
    /\ cloud \in [K -> {"none", "running", "done", "broken"}]
    /\ newest \in K /\ official \in 0..Downloads /\ queued \in BOOLEAN /\ enabled \in BOOLEAN
    /\ silent \in BOOLEAN /\ lost \in BOOLEAN

\* An episode whose official video is in the library is counted, whatever a
\* download of it does: it waits, runs, was refused or failed.
PlayableNeverHidden == (official # 0 /\ lastBreak[official] < since[official]) => Shown

\* With no official video, the owner's Download shows at once: the card never
\* counts the episode from the click until the new download is complete.
RedownloadShowsAtOnce == (official = 0 /\ (queued \/ state[newest] # "complete")) => ~Shown

\* The cloud only takes a done episode away; it never adds one.
NeverUpgrades == (\A k \in K : ~Done(k)) => ~Shown

\* A done download is hidden only by a break of its own that happened after
\* the database learned it was done.
NoStaleTakeaway == \A k \in K : (Done(k) /\ ~Counted(k)) => lastBreak[k] >= since[k]

\* A download the settle found no file of is not counted, until it finds it
\* there again.
LostIsNotCounted == lost => ~Shown

\* A scan that started after the video broke takes it away: the finished task
\* of another download never hides the error. Not one the downloader itself
\* does not know of.
BreakReachesTheCard ==
    \A k \in K : (/\ snap[k].has /\ cloud[k] = "broken" /\ ~silent
                  /\ snap[k].at > lastBreak[k] /\ snap[k].at > since[k]) => ~Counted(k)

\* Once a scan saw it broken, it stays hidden while the cloud stays broken: a
\* failed or older scan never clears the evidence.
BreakStaysShown == \A k \in K : (sawBreak[k] /\ Done(k) /\ cloud[k] = "broken" /\ ~silent) => ~Counted(k)

\* Witnesses: the snapshot can hide a done episode, and an episode can be
\* counted while the download of it again runs or has failed.
NeverHidden == (\E k \in K : Done(k)) => Shown
NeverCountedOverARedownload == ~(Shown /\ newest = 2 /\ state[2] \in {"live", "failed"})
=============================================================================
