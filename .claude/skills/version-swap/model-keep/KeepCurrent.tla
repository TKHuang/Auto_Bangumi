------------------------------ MODULE KeepCurrent ------------------------------
(* "Keep the current one" in the version center, with qBittorrent: release A
   is the episode in use, B is held for the owner, who puts B away.

   Code: services/version_center.py (_keep_current, _put_away) and
   services/download_removal.py (remove_put_away, finish_downloader_removals).
   The downloader lane is held from Look to Decide and while fin = "sent".

     Look         ask qBittorrent what files A's and B's torrents have, and
                  whether A's is on the disk, whole. Its torrent alone says so
                  too of a file somebody deleted there ("told"), and that is
                  all a qBittorrent before 5.0 (~sees) can say
     LookFails    no answer -> 502 "nothing was changed"
     Decide       one turn on the rows as they are now: refused when B is no
                  longer held, its torrent has the very file A uses, or the
                  look did not see A whole (its card was disabled with its
                  files, it was removed in qBittorrent or on the disk, it
                  downloads again): B may be the only file of the episode; B's
                  hold goes; unless another card has the torrent too, B is
                  put away and its delete is owed
     Again        pressed once more after that: only runs what is owed
     Send         finish_downloader_removals, by the request or by a tick:
                  the delete takes effect. The adapter (torrents_delete)
                  leaves a file another torrent has, and its torrent goes
                  without its files
     Record       it is read back: nothing is owed any more once torrent and
                  file are gone; a file still there is listed for the owner
                  (left: left_files); a torrent that may still come stays
                  owed (may_arrive_until)
     Lost         no answer: it stays owed
     Answer       what the owner reads: done, still on its way out, or that
                  a file of it stays
     Settle       services/renamer.py takes up a torrent with nothing against
                  it, which makes B a version to switch to again
   Environment: A goes from the disk alone, or from qBittorrent too, at any
   moment (LosesA), a crash
   anywhere, "keep both" from another tab (KeepBoth, a
   database-only change, so it can land between Look and Decide), B's torrent
   not there yet and coming late or never (Arrives, NeverComes), a file no
   delete takes (stuck: open on Windows, or a read-only disk) until the owner
   deletes it (OwnerDeletes), the disk of the library that is away for a while
   (DiskGoes, DiskComes; a qBittorrent before 5.0 cannot tell, so there it
   stays), and Calm: qBittorrent answers and sees the disk from then on, and
   Tick counts the rename ticks. While the disk is away every look raises
   (LibraryAway): the press answers "nothing was changed" (LookAway), nothing
   is sent, and what was sent stays owed (RecordAway).

   With DecidesFirst = FALSE the code before: OldDelete sent the delete from
   the request, and OldRecord wrote the rows once it was answered.

   Not here: B's torrent sent again while its delete is owed
   (torrent-download-locks); several releases held for one episode (each has a
   request of its own); a version swap (it starts only to a release that is
   "ready", and keep_current is refused while one runs); whose torrent B is
   (torrent-download-locks); the owner taking left files off the list. *)
EXTENDS Naturals

CONSTANTS
    DecidesFirst,     \* the rows and what is owed are written before the delete
    LooksFirst,       \* B is refused when its torrent has the file A uses
    NeedsTheOneInUse, \* B is refused unless the look saw A whole
    ChecksSharers,    \* a torrent another card has too is not deleted
    SettleSkipsOwed,  \* the settle leaves a torrent alone that is to be deleted
    SparesSharedFile, \* the adapter never deletes a file another torrent has
    KeepsFilesInMind, \* what is owed ends only once the file is gone too, or
                      \* is listed; FALSE: once the torrent was gone
    TellsWhatIsOwed,  \* the answer goes by what is still owed; FALSE: a
                      \* torrent not seen at the look was told as "no file
                      \* was deleted", though it could still come
    ReadsDisk,        \* the look sees A only on the disk; FALSE: the code
                      \* before, which took its torrent's word
    WaitsForDisk      \* a disk that is away says nothing; FALSE: the code
                      \* before, which read what is on it as gone

VARIABLES pc, fin, hold, member, owed, torrentB, fileA, sameFile, shared,
          answer, calm, ticks, fileB, coming, stuck, left, seen, taken,
          placeA,  \* A's file: "there" on the disk, "told" by its torrent
                   \* alone, or "away"
          sees,    \* qBittorrent can list what is on the disk
          sawA,    \* the last look saw A whole
          wasA,    \* it was there then
          away     \* the disk of the library is
new == <<fileB, coming, stuck, left, seen, taken>>
rest == <<pc, fin, hold, member, owed, torrentB, fileA, sameFile, shared,
          answer, calm, ticks, new>>
inUse == <<placeA, sees, sawA, wasA>>
vars == <<rest, inUse, away>>

Init ==
    /\ pc = "idle" /\ fin = "idle"
    /\ hold = TRUE /\ member = "ready" /\ owed = FALSE
    /\ torrentB \in BOOLEAN /\ fileA = TRUE
    /\ sameFile \in BOOLEAN /\ shared \in BOOLEAN
    /\ answer = "none" /\ calm = FALSE /\ ticks = 0
    /\ placeA \in {"there", "told", "away"} /\ sees \in BOOLEAN
    /\ sawA = FALSE /\ wasA = FALSE
    /\ coming = ~torrentB
    /\ fileB = (torrentB /\ ~sameFile)     \* a file only B has
    /\ stuck \in BOOLEAN
    /\ left = FALSE                        \* listed for the owner
    /\ seen = TRUE                         \* B was there at the last look
    /\ taken = FALSE                       \* a delete took B's torrent
    /\ away = FALSE

Answers == ~(away /\ WaitsForDisk)

(* ---- the request ---- *)

Look ==
    /\ DecidesFirst /\ pc = "idle" /\ fin = "idle" /\ hold /\ Answers
    /\ pc' = "looked" /\ answer' = "none" /\ seen' = torrentB
    /\ sawA' = IF ReadsDisk THEN sees /\ placeA = "there" /\ ~away ELSE placeA # "away"
    /\ wasA' = (placeA = "there")
    /\ UNCHANGED <<fin, hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks,
                   fileB, coming, stuck, left, taken, placeA, sees>>

LookAway ==
    /\ DecidesFirst /\ pc = "idle" /\ fin = "idle" /\ hold /\ ~Answers
    /\ answer' = "unchanged"
    /\ UNCHANGED <<pc, fin, hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks>>
    /\ UNCHANGED new

LookFails ==
    /\ pc = "looked" /\ ~calm
    /\ pc' = "idle" /\ answer' = "unchanged"
    /\ UNCHANGED <<fin, hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks>>
    /\ UNCHANGED new

Refused == ~hold \/ (LooksFirst /\ seen /\ sameFile) \/ (NeedsTheOneInUse /\ ~sawA)

Decide ==
    /\ pc = "looked"
    /\ IF Refused
       THEN pc' = "idle" /\ answer' = "refused" /\ UNCHANGED <<hold, member, owed>>
       ELSE /\ hold' = FALSE
            /\ IF ChecksSharers /\ shared
               THEN pc' = "idle" /\ answer' = "shared" /\ UNCHANGED <<member, owed>>
               ELSE pc' = "decided" /\ member' = "trashed" /\ owed' = TRUE /\ UNCHANGED answer
    /\ UNCHANGED <<fin, torrentB, fileA, sameFile, shared, calm, ticks>> /\ UNCHANGED new

Again ==
    /\ DecidesFirst /\ pc = "idle" /\ ~hold /\ member = "trashed"
    /\ pc' = "decided" /\ answer' = "none"
    /\ UNCHANGED <<fin, hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks>>
    /\ UNCHANGED new

Answer ==
    /\ pc = "decided" /\ fin = "idle" /\ (calm => ~owed)
    /\ pc' = "idle"
    /\ answer' = IF ~TellsWhatIsOwed /\ ~seen THEN "absent"
                 ELSE IF owed THEN "pending"
                 ELSE IF left \/ (sameFile /\ taken) THEN "stays"
                 ELSE IF ~seen /\ ~taken THEN "absent"
                 ELSE "done"
    /\ UNCHANGED <<fin, hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks>>
    /\ UNCHANGED new

(* ---- the finisher, run by the request or by a tick ---- *)

Deleted ==
    /\ torrentB' = FALSE
    /\ fileA' = (fileA /\ ~(torrentB /\ sameFile /\ ~SparesSharedFile))
    /\ fileB' = (fileB /\ (stuck \/ away \/ ~torrentB))
    /\ taken' = (taken \/ torrentB)
    /\ UNCHANGED <<coming, stuck, seen>>

Send ==
    /\ owed /\ fin = "idle" /\ pc = "decided" /\ Answers
    /\ fin' = "sent" /\ Deleted
    /\ UNCHANGED <<pc, hold, member, owed, sameFile, shared, answer, calm, ticks, left>>

Tick ==
    /\ fin = "idle" /\ pc # "looked" /\ pc # "deleting"
    /\ calm => ticks < 2
    /\ ticks' = IF calm THEN ticks + 1 ELSE ticks
    /\ IF owed /\ Answers THEN fin' = "sent" /\ Deleted
       ELSE UNCHANGED <<fin, torrentB, fileA, fileB, coming, stuck, seen, taken>>
    \* a file that is gone by now
    /\ left' = IF Answers THEN left /\ fileB /\ ~away ELSE left
    /\ UNCHANGED <<pc, hold, member, owed, sameFile, shared, answer, calm>>

\* A torrent that came after the delete was sent is seen by the next run.
Record ==
    /\ fin = "sent" /\ Answers /\ fin' = "idle"
    /\ owed' = (coming \/ torrentB)
    /\ left' = (KeepsFilesInMind /\ ~coming /\ ~torrentB /\ fileB /\ ~away)
    /\ UNCHANGED <<pc, hold, member, torrentB, fileA, sameFile, shared, answer, calm, ticks,
                   fileB, coming, stuck, seen, taken>>

RecordAway ==
    /\ fin = "sent" /\ ~Answers /\ fin' = "idle"
    /\ UNCHANGED <<pc, hold, member, owed, torrentB, fileA, sameFile, shared, answer, calm, ticks>>
    /\ UNCHANGED new

Lost ==
    /\ fin = "sent" /\ ~calm /\ fin' = "idle"
    /\ UNCHANGED <<pc, hold, member, owed, torrentB, fileA, sameFile, shared, answer, calm, ticks>>
    /\ UNCHANGED new

(* ---- the code before ---- *)

OldDelete ==
    /\ ~DecidesFirst /\ pc = "idle" /\ hold
    /\ IF ~torrentB \/ sameFile \/ shared
       THEN answer' = "refused" /\ UNCHANGED <<pc, torrentB, fileA>>
       ELSE pc' = "deleting" /\ answer' = "none" /\ Deleted
    /\ IF ~torrentB \/ sameFile \/ shared THEN UNCHANGED new ELSE UNCHANGED left
    /\ UNCHANGED <<fin, hold, member, owed, sameFile, shared, calm, ticks>>

OldRecord ==
    /\ pc = "deleting"
    /\ pc' = "idle" /\ hold' = FALSE /\ member' = "trashed" /\ answer' = "done"
    /\ UNCHANGED <<fin, owed, torrentB, fileA, sameFile, shared, calm, ticks>> /\ UNCHANGED new

OldLost ==
    /\ pc = "deleting" /\ ~calm
    /\ pc' = "idle" /\ answer' = "unchanged"
    /\ UNCHANGED <<fin, hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks>>
    /\ UNCHANGED new

(* ---- everything else ---- *)

Settle ==
    /\ fin = "idle" /\ pc \notin {"looked", "deleting"}
    /\ torrentB /\ ~hold /\ member = "trashed"
    /\ SettleSkipsOwed => ~owed
    /\ member' = "ready"
    /\ UNCHANGED <<pc, fin, hold, owed, torrentB, fileA, sameFile, shared, answer, calm, ticks>>
    /\ UNCHANGED new

Arrives ==
    /\ coming /\ coming' = FALSE
    /\ torrentB' = TRUE /\ fileB' = ~sameFile
    /\ UNCHANGED <<pc, fin, hold, member, owed, fileA, sameFile, shared, answer, calm, ticks,
                   stuck, left, seen, taken>>

NeverComes ==
    /\ coming /\ coming' = FALSE
    /\ UNCHANGED <<pc, fin, hold, member, owed, torrentB, fileA, sameFile, shared, answer, calm, ticks,
                   fileB, stuck, left, seen, taken>>

OwnerDeletes ==
    /\ left /\ fileB /\ fileB' = FALSE
    /\ UNCHANGED <<pc, fin, hold, member, owed, torrentB, fileA, sameFile, shared, answer, calm, ticks,
                   coming, stuck, left, seen, taken>>

KeepBoth ==
    /\ hold /\ pc # "deleting"
    /\ hold' = FALSE
    /\ UNCHANGED <<pc, fin, member, owed, torrentB, fileA, sameFile, shared, answer, calm, ticks>>
    /\ UNCHANGED new

Crash ==
    /\ ~calm /\ (pc # "idle" \/ fin # "idle")
    /\ pc' = "idle" /\ fin' = "idle" /\ answer' = "none"
    /\ UNCHANGED <<hold, member, owed, torrentB, fileA, sameFile, shared, calm, ticks>>
    /\ UNCHANGED new

Calm ==
    /\ ~calm /\ ~coming /\ ~away /\ calm' = TRUE
    /\ UNCHANGED <<pc, fin, hold, member, owed, torrentB, fileA, sameFile, shared, answer, ticks>>
    /\ UNCHANGED new

LosesA ==
    /\ \/ placeA = "there" /\ placeA' \in {"told", "away"}
       \/ placeA = "told" /\ placeA' = "away"
    /\ UNCHANGED <<rest, sees, sawA, wasA>>

DiskGoes == sees /\ ~calm /\ ~away /\ away' = TRUE
DiskComes == away /\ away' = FALSE

Others ==
    \/ LookAway \/ RecordAway \/ LookFails \/ Decide \/ Again \/ Answer
    \/ Send \/ Tick \/ Record \/ Lost
    \/ OldDelete \/ OldRecord \/ OldLost
    \/ Settle \/ KeepBoth \/ Crash \/ Calm
    \/ Arrives \/ NeverComes \/ OwnerDeletes

Next ==
    \/ UNCHANGED away /\ (Look \/ LosesA \/ (Others /\ UNCHANGED inUse))
    \/ (DiskGoes \/ DiskComes) /\ UNCHANGED <<rest, inUse>>

(* ---- rules ---- *)

TypeOK ==
    /\ pc \in {"idle", "looked", "decided", "deleting"} /\ fin \in {"idle", "sent"}
    /\ member \in {"ready", "trashed"}
    /\ {hold, owed, torrentB, fileA, sameFile, shared, calm, sees, sawA, wasA, away} \subseteq BOOLEAN
    /\ placeA \in {"there", "told", "away"}
    /\ {fileB, coming, stuck, left, seen, taken} \subseteq BOOLEAN
    /\ answer \in {"none", "unchanged", "refused", "shared", "pending", "absent", "stays", "done"}
    /\ ticks \in 0..2

\* Nothing of B goes before the rows say it is put away.
DecidedBeforeGone == taken => ~hold /\ member = "trashed"

\* Two ticks after qBittorrent answers again nothing is owed, and no hold is
\* left on a release whose file is gone.
TwoTicksFinish ==
    (ticks = 2 /\ pc = "idle" /\ fin = "idle") => ~owed /\ (hold => ~taken)

\* No answer says more, or less, than what happened.
TrueAnswer ==
    /\ answer \in {"unchanged", "refused", "shared", "absent"} => ~taken /\ ~owed
    /\ answer = "done" => ~torrentB /\ ~owed /\ ~fileB

\* A file of a release that was put away is gone, or AutoBangumi still has to
\* delete it, or it is listed for the owner.
NoFileForgotten ==
    (fin = "idle" /\ taken /\ fileB) => owed \/ left

\* The episode in use stays.
KeepsTheOneInUse == fileA

\* B goes only when the owner had the one it was put away for.
NeverTheOnlyFile == taken => wasA

\* A torrent another card has too stays.
KeepsSharedTorrent == shared => ~taken

\* Neither the settle nor a swap takes up what is on its way out.
NotPickedUp == owed => member = "trashed"

\* Witnesses, expected to fail: each of these states is reachable.
NeverDone == answer # "done"
NeverPending == answer # "pending"
NeverFinishedByATick == ~(taken /\ ~owed /\ answer = "pending")
NeverStays == answer # "stays"
=============================================================================
