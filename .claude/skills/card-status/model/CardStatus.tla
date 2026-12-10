------------------------------ MODULE CardStatus ------------------------------
(* One episode of a homepage card (one hash) and the in-memory PikPak status
   snapshot that overlays the database.

   The database decides done (torrent renamed, or its newest download attempt
   complete; doneSince = renamed_at / finished_at). A published snapshot hides
   a done episode only when it saw the hash broken (error, missing) and its
   scan started after doneSince. CloudStatus runs at most one scan
   (SingleFlight); a failed scan keeps the snapshot (KeepOnFail); a finished
   scan replaces the snapshot. Restart loses the snapshot. *)
EXTENDS Integers

CONSTANTS MaxT, Runners, SingleFlight, KeepOnFail, TimeRule, CloudUpgrades, ReadFailIsMissing

VARIABLES now, dbDone, doneSince, cloud, lastBreak, scan, snap, redownloaded, sawBreak
vars == <<now, dbDone, doneSince, cloud, lastBreak, scan, snap, redownloaded, sawBreak>>

R == 1..Runners
NoSnap == [has |-> FALSE, at |-> 0, seen |-> "none"]

Hidden == snap.has /\ snap.seen = "broken" /\ (TimeRule => snap.at > doneSince)
Upgraded == CloudUpgrades /\ snap.has /\ snap.seen = "done"
Shown == (dbDone /\ ~Hidden) \/ (~dbDone /\ Upgraded)

Init ==
    /\ now = 0
    /\ dbDone \in BOOLEAN
    /\ doneSince = 0
    /\ cloud = IF dbDone THEN "done" ELSE "running"
    /\ lastBreak = -1
    /\ scan = [r \in R |-> [ph |-> "idle", at |-> 0, seen |-> "none"]]
    /\ snap = NoSnap
    /\ redownloaded = FALSE
    /\ sawBreak = FALSE

Tick == now < MaxT /\ now' = now + 1
        /\ UNCHANGED <<dbDone, doneSince, cloud, lastBreak, scan, snap, redownloaded, sawBreak>>

\* bangumi_download.redownload_torrent: downloaded=False (PikPak) or
\* renamed_at=None (qBittorrent). PikPak keeps the old task; a broken old
\* task is outranked by the new one, which runs.
Redownload ==
    /\ dbDone' = FALSE
    /\ cloud' = IF cloud = "broken" THEN "running" ELSE cloud
    /\ redownloaded' = TRUE
    /\ sawBreak' = FALSE
    /\ UNCHANGED <<now, doneSince, lastBreak, scan, snap>>

\* The ledger marks the attempt complete (finished_at) or the renamer
\* renames (renamed_at): only when the file is there.
Complete ==
    /\ ~dbDone /\ cloud /= "broken"
    /\ dbDone' = TRUE /\ doneSince' = now /\ cloud' = "done"
    /\ redownloaded' = FALSE /\ sawBreak' = FALSE
    /\ UNCHANGED <<now, lastBreak, scan, snap>>

\* PikPak: the task errors or its files are deleted.
Break ==
    /\ cloud /= "broken"
    /\ cloud' = "broken" /\ lastBreak' = now
    /\ UNCHANGED <<now, dbDone, doneSince, scan, snap, redownloaded, sawBreak>>

Idle(r) == scan[r].ph = "idle"

ScanStart(r) ==
    /\ Idle(r) /\ (SingleFlight => \A o \in R : Idle(o))
    /\ scan' = [scan EXCEPT ![r] = [ph |-> "started", at |-> now, seen |-> "none"]]
    /\ UNCHANGED <<now, dbDone, doneSince, cloud, lastBreak, snap, redownloaded, sawBreak>>

\* With ReadFailIsMissing, a folder PikPak could not read is taken for
\* missing files (CloudFs's old "except: return []"): the scan reads
\* "broken" whatever the cloud holds. Without it, that read raises (ScanFail).
ScanRead(r) ==
    /\ scan[r].ph = "started"
    /\ \E seen \in IF ReadFailIsMissing THEN {cloud, "broken"} ELSE {cloud} :
        scan' = [scan EXCEPT ![r].ph = "read", ![r].seen = seen]
    /\ UNCHANGED <<now, dbDone, doneSince, cloud, lastBreak, snap, redownloaded, sawBreak>>

ScanPublish(r) ==
    /\ scan[r].ph = "read"
    /\ scan' = [scan EXCEPT ![r].ph = "idle"]
    /\ snap' = [has |-> TRUE, at |-> scan[r].at, seen |-> scan[r].seen]
    /\ sawBreak' = (sawBreak \/ (scan[r].seen = "broken" /\ dbDone /\ scan[r].at > doneSince))
    /\ UNCHANGED <<now, dbDone, doneSince, cloud, lastBreak, redownloaded>>

\* PikPak unreachable, a timeout. Without KeepOnFail the adapter's old
\* "return {} on any error" publishes an empty map.
ScanFail(r) ==
    /\ scan[r].ph \in {"started", "read"}
    /\ scan' = [scan EXCEPT ![r].ph = "idle"]
    /\ snap' = IF KeepOnFail THEN snap ELSE [has |-> TRUE, at |-> scan[r].at, seen |-> "none"]
    /\ UNCHANGED <<now, dbDone, doneSince, cloud, lastBreak, redownloaded, sawBreak>>

Restart ==
    /\ scan' = [r \in R |-> [ph |-> "idle", at |-> 0, seen |-> "none"]]
    /\ snap' = NoSnap /\ sawBreak' = FALSE
    /\ UNCHANGED <<now, dbDone, doneSince, cloud, lastBreak, redownloaded>>

Next == Tick \/ Redownload \/ Complete \/ Break \/ Restart
        \/ \E r \in R : ScanStart(r) \/ ScanRead(r) \/ ScanPublish(r) \/ ScanFail(r)

-----------------------------------------------------------------------------
TypeOK ==
    /\ now \in 0..MaxT /\ dbDone \in BOOLEAN /\ doneSince \in 0..MaxT
    /\ cloud \in {"done", "running", "broken"} /\ lastBreak \in -1..MaxT
    /\ snap.has \in BOOLEAN

\* The owner's re-download shows at once: from the click until the download
\* completes, the card never counts the episode.
RedownloadShowsAtOnce == redownloaded => ~Shown

\* The cloud only takes a done episode away; it never adds one.
NeverUpgrades == ~dbDone => ~Shown

\* A done episode is hidden only by a break that happened after the
\* database learned it was done: no scan older than the DB fact hides it.
NoStaleTakeaway == (dbDone /\ ~Shown) => lastBreak >= doneSince

\* Once a scan saw the episode broken, it stays hidden while the cloud stays
\* broken: a failed or older scan never clears the evidence.
BreakStaysShown == (sawBreak /\ dbDone /\ cloud = "broken") => ~Shown

\* Witness: the snapshot can hide a done episode (PikPak errors reach the card).
NeverHidden == dbDone => Shown
=============================================================================
