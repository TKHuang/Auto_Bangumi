------------------------------ MODULE KeepCurrent ------------------------------
(* "Keep the current one" in the version center, with qBittorrent: release A
   is the episode in use, B is held for the owner, who puts B away.

   Code: services/version_center.py (_keep_current, _put_away) and
   services/download_removal.py (remove_put_away, finish_downloader_removals).
   The downloader lane is held from Look to Decide and while fin = "sent".

     Look         ask qBittorrent what files A's and B's torrents have, and
                  whether A's is there whole
     LookFails    no answer -> 502 "nothing was changed"
     Decide       one turn on the rows as they are now: refused when B is no
                  longer held, its torrent has the very file A uses, or the
                  look did not see A whole (its card was disabled with its
                  files, it was removed in qBittorrent, it downloads again):
                  B may be the only file of the episode; B's
                  hold goes; unless another card has the torrent too, B is
                  put away and its delete is owed
     Again        pressed once more after that: only runs what is owed
     Send         finish_downloader_removals, by the request or by a tick:
                  the delete takes effect
     Record       it is read back as gone: nothing is owed any more
     Lost         no answer: it stays owed
     Answer       what the owner reads: done, or still on its way out
     Settle       services/renamer.py takes up a torrent with nothing against
                  it, which makes B a version to switch to again
   Environment: A goes from qBittorrent at any moment (LosesA), a crash
   anywhere, "keep both" from another tab (KeepBoth, a
   database-only change, so it can land between Look and Decide), and Calm:
   qBittorrent answers from then on, and Tick counts the rename ticks.

   With DecidesFirst = FALSE the code before: OldDelete sent the delete from
   the request, and OldRecord wrote the rows once it was answered.

   Not here: B's torrent sent again while its delete is owed
   (torrent-download-locks); several releases held for one episode (each has a
   request of its own); a version swap (it starts only to a release that is
   "ready", and keep_current is refused while one runs). *)
EXTENDS Naturals

CONSTANTS
    DecidesFirst,     \* the rows and what is owed are written before the delete
    LooksFirst,       \* B is refused when its torrent has the file A uses
    NeedsTheOneInUse, \* B is refused unless the look saw A whole
    ChecksSharers,    \* a torrent another card has too is not deleted
    SettleSkipsOwed   \* the settle leaves a torrent alone that is to be deleted

VARIABLES pc, fin, hold, member, owed, torrentB, fileA, sameFile, shared,
          answer, calm, ticks,
          whole,   \* qBittorrent has A, complete
          sawA     \* the last look saw it so
rest == <<pc, fin, hold, member, owed, torrentB, fileA, sameFile, shared,
          answer, calm, ticks>>
inUse == <<whole, sawA>>
vars == <<rest, inUse>>

Init ==
    /\ pc = "idle" /\ fin = "idle"
    /\ hold = TRUE /\ member = "ready" /\ owed = FALSE
    /\ torrentB = TRUE /\ fileA = TRUE
    /\ sameFile \in BOOLEAN /\ shared \in BOOLEAN
    /\ answer = "none" /\ calm = FALSE /\ ticks = 0
    /\ whole \in BOOLEAN /\ sawA = FALSE

(* ---- the request ---- *)

Look ==
    /\ DecidesFirst /\ pc = "idle" /\ fin = "idle" /\ hold
    /\ pc' = "looked" /\ answer' = "none" /\ sawA' = whole
    /\ UNCHANGED <<fin, hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks, whole>>

LookFails ==
    /\ pc = "looked" /\ ~calm
    /\ pc' = "idle" /\ answer' = "unchanged"
    /\ UNCHANGED <<fin, hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks>>

Refused == ~hold \/ (LooksFirst /\ torrentB /\ sameFile) \/ (NeedsTheOneInUse /\ ~sawA)

Decide ==
    /\ pc = "looked"
    /\ IF Refused
       THEN pc' = "idle" /\ answer' = "refused" /\ UNCHANGED <<hold, member, owed>>
       ELSE /\ hold' = FALSE
            /\ IF ChecksSharers /\ shared
               THEN pc' = "idle" /\ answer' = "shared" /\ UNCHANGED <<member, owed>>
               ELSE pc' = "decided" /\ member' = "trashed" /\ owed' = TRUE /\ UNCHANGED answer
    /\ UNCHANGED <<fin, torrentB, fileA, sameFile, shared, calm, ticks>>

Again ==
    /\ DecidesFirst /\ pc = "idle" /\ ~hold /\ member = "trashed"
    /\ pc' = "decided" /\ answer' = "none"
    /\ UNCHANGED <<fin, hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks>>

Answer ==
    /\ pc = "decided" /\ fin = "idle" /\ (calm => ~owed)
    /\ pc' = "idle" /\ answer' = IF owed THEN "pending" ELSE "done"
    /\ UNCHANGED <<fin, hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks>>

(* ---- the finisher, run by the request or by a tick ---- *)

Deleted ==
    /\ torrentB' = FALSE
    /\ fileA' = (fileA /\ ~(torrentB /\ sameFile))

Send ==
    /\ owed /\ fin = "idle" /\ pc = "decided"
    /\ fin' = "sent" /\ Deleted
    /\ UNCHANGED <<pc, hold, member, owed, sameFile, shared, answer, calm, ticks>>

Tick ==
    /\ fin = "idle" /\ pc # "looked" /\ pc # "deleting"
    /\ calm => ticks < 2
    /\ ticks' = IF calm THEN ticks + 1 ELSE ticks
    /\ IF owed THEN fin' = "sent" /\ Deleted ELSE UNCHANGED <<fin, torrentB, fileA>>
    /\ UNCHANGED <<pc, hold, member, owed, sameFile, shared, answer, calm>>

Record ==
    /\ fin = "sent" /\ fin' = "idle" /\ owed' = FALSE
    /\ UNCHANGED <<pc, hold, member, torrentB, fileA, sameFile, shared, answer, calm, ticks>>

Lost ==
    /\ fin = "sent" /\ ~calm /\ fin' = "idle"
    /\ UNCHANGED <<pc, hold, member, owed, torrentB, fileA, sameFile, shared, answer, calm, ticks>>

(* ---- the code before ---- *)

OldDelete ==
    /\ ~DecidesFirst /\ pc = "idle" /\ hold
    /\ IF ~torrentB \/ sameFile \/ shared
       THEN answer' = "refused" /\ UNCHANGED <<pc, torrentB, fileA>>
       ELSE pc' = "deleting" /\ answer' = "none" /\ Deleted
    /\ UNCHANGED <<fin, hold, member, owed, sameFile, shared, calm, ticks>>

OldRecord ==
    /\ pc = "deleting"
    /\ pc' = "idle" /\ hold' = FALSE /\ member' = "trashed" /\ answer' = "done"
    /\ UNCHANGED <<fin, owed, torrentB, fileA, sameFile, shared, calm, ticks>>

OldLost ==
    /\ pc = "deleting" /\ ~calm
    /\ pc' = "idle" /\ answer' = "unchanged"
    /\ UNCHANGED <<fin, hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks>>

(* ---- everything else ---- *)

Settle ==
    /\ fin = "idle" /\ pc \notin {"looked", "deleting"}
    /\ torrentB /\ ~hold /\ member = "trashed"
    /\ SettleSkipsOwed => ~owed
    /\ member' = "ready"
    /\ UNCHANGED <<pc, fin, hold, owed, torrentB, fileA, sameFile, shared, answer, calm, ticks>>

KeepBoth ==
    /\ hold /\ pc # "deleting"
    /\ hold' = FALSE
    /\ UNCHANGED <<pc, fin, member, owed, torrentB, fileA, sameFile, shared, answer, calm, ticks>>

Crash ==
    /\ ~calm /\ (pc # "idle" \/ fin # "idle")
    /\ pc' = "idle" /\ fin' = "idle" /\ answer' = "none"
    /\ UNCHANGED <<hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks>>

Calm ==
    /\ ~calm /\ calm' = TRUE
    /\ UNCHANGED <<pc, fin, hold, member, owed, torrentB, fileA, sameFile, shared, answer, ticks>>

LosesA ==
    /\ whole /\ whole' = FALSE
    /\ UNCHANGED <<rest, sawA>>

Others ==
    \/ LookFails \/ Decide \/ Again \/ Answer
    \/ Send \/ Tick \/ Record \/ Lost
    \/ OldDelete \/ OldRecord \/ OldLost
    \/ Settle \/ KeepBoth \/ Crash \/ Calm

Next == Look \/ LosesA \/ (Others /\ UNCHANGED inUse)

(* ---- rules ---- *)

TypeOK ==
    /\ pc \in {"idle", "looked", "decided", "deleting"} /\ fin \in {"idle", "sent"}
    /\ member \in {"ready", "trashed"}
    /\ {hold, owed, torrentB, fileA, sameFile, shared, calm, whole, sawA} \subseteq BOOLEAN
    /\ answer \in {"none", "unchanged", "refused", "shared", "pending", "done"}
    /\ ticks \in 0..2

\* Nothing of B goes before the rows say it is put away.
DecidedBeforeGone == ~torrentB => ~hold /\ member = "trashed"

\* Two ticks after qBittorrent answers again nothing is owed, and no hold is
\* left on a release whose file is gone.
TwoTicksFinish ==
    (ticks = 2 /\ pc = "idle" /\ fin = "idle") => ~owed /\ (hold => torrentB)

\* No answer says more, or less, than what happened.
TrueAnswer ==
    /\ answer \in {"unchanged", "refused", "shared"} => torrentB
    /\ answer = "done" => ~torrentB /\ ~owed

\* The episode in use stays.
KeepsTheOneInUse == fileA

\* B goes only while the owner has the one it was put away for.
NeverTheOnlyFile == ~torrentB => sawA

\* A torrent another card has too stays.
KeepsSharedTorrent == shared => torrentB

\* Neither the settle nor a swap takes up what is on its way out.
NotPickedUp == owed => member = "trashed"

\* Witnesses, expected to fail: each of these states is reachable.
NeverDone == answer # "done"
NeverPending == answer # "pending"
NeverFinishedByATick == ~(~torrentB /\ ~owed /\ answer = "pending")
=============================================================================
