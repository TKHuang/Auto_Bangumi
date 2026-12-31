------------------------------ MODULE VersionSwap ------------------------------
(* One version swap of one episode slot: the old release A holds the official
   name, the swap puts release B, whose file is in the Season folder, there.
   Download-Before-Delete, with a crash possible between any cloud change and
   the database write that records it.

   Executor: services/version_swap.py VersionSwapService.advance_swap_step.
   Each step reads the stored step and the cloud, calls the downloader, then
   writes with advance_swap (a CAS from the step it read). A crash after a
   cloud change and before its write is the next action not happening; the
   rerun is the same step action enabled again from the state left behind.

     none        AutoStart    the planner asks for the switch, unless the owner
                              has a question to answer (asked)
     requested   Withdraw     nobody asked for it but the planner, which would
                              not any more -> taken back; the planner may ask
                              again (here: none). Also in staged, before the id
                              of the old file is written
                 (waits)      the settle has not named A for the show as it
                              is now, or still moves B (services/renamer.py)
                 ReqUnsettled the settle gave up on A (qBittorrent does not
                              have it, or its name is taken) -> failed
                              in_use_not_held / in_use_not_in_place
                 ReqLost      B is gone -> failed source_dead
                 ReqInSeason  B, in the Season folder, is verified -> staged,
                              in the turn that finds the show as it was
                              checked: an edit meanwhile waits again
     staged      (waits)      B is downloading again (a qBittorrent recheck)
                 StTimeout    ... past the time limit -> failed timeout
                 StRival      another torrent may have written B's file too:
                              nobody can tell whose it is -> failed
                              same_file. So in requested; placing it is
                              refused past the time limit (OrGivesUp)
                 StLost       B is gone after it was verified -> failed:
                              source_dead while A is listed, else
                              source_lost; a recorded id stays recorded (the
                              listing cannot tell A still there from A
                              retired and still listed)
                 StNotOwner   the file holding the name is not A's download
                              -> failed retire_refused, nothing retired
                 StShared     another card has A's torrent too -> the same
                 StBlind      the downloader cannot show whether B is on the
                              disk -> failed cannot_see_disk, nothing retired
                 StRecord     write the id of the file holding the name
                 StRetire     retire_file on that id (cloud only), which
                              looks at B right before the delete
                 StRefused    retire_file answers REFUSED -> failed
                 StGivesUp    qBittorrent accepted the delete and still has
                              A past the time limit -> failed
                 StCannot     the downloader cannot retire at all -> failed
                              unsupported, the id stays recorded
                 StDone       the recorded file no longer holds the name ->
                              old_retired
     old_retired OrPlace      place_file B onto the free name (cloud only);
                              while the retired file is still listed
                              (ghost) it waits, and place_file answers
                              CONFLICT
                 OrRecord     a look after that shows B there under the name
                              -> placed, active := B
                 OrTaken      another file holds the name, or the retired
                              file is still listed past the settle time ->
                              failed name_taken
                 OrLost       B is gone -> failed source_lost
                 NewTimeout   B is downloading again past the time limit, here
                              or in placed -> failed timeout
                 OrGivesUp    qBittorrent refused the rename past the time
                              limit -> failed downloader_error
                 OrCannot     the downloader cannot rename at all -> failed
                              unsupported
     placed      Finish       a look shows B still there -> done, and B's torrent
                              is the settle's again (rest)
                 PlLost       B is gone -> failed source_lost
     done        SettleNames  the settle names B's own subtitles, or says on the
                              page which one it could not (services/renamer.py)
     failed      SettlePlaces the episode has no file in use and B is there:
                              the settle puts it in place
   A delete may reach the disk after its answer, or after a call that timed
   out, when A is no longer seen (late). It takes whatever has the name by
   then (LateLands), so the adapter gives the name to no file before such a
   delete has landed (WaitsOutDelete: qbittorrent.py _deletes_landed).
   A failure that finds A gone says so in its own write (_end): active none.
   One that finds B gone leaves no pin on it.
   Whether B is there is what the disk shows. When its file is deleted there
   its torrent goes on saying that it is whole (told); a downloader that
   cannot list a folder (~sees, qBittorrent before 5.0) knows only that word.
   Every step first looks at the folder. While the disk of the library is away
   that look has no answer (DiskGoes, DiskComes): the step raises, writes
   nothing and is tried again, past its time limit too. A qBittorrent before
   5.0 cannot tell (~sees); there the disk stays in this model.
   Environment: B is rechecked and downloads again (Recheck), that download
   finishes or dies, the time limit passes, the user cancels (requested), the
   user pins the slot (API: only with no swap in flight, else 409) or switches
   to B, which pins B (ManualStart), another file takes a free name (Intrude),
   B vanishes at any moment until the swap ends, from qBittorrent or from the
   disk alone (Vanish), the owner moves A aside and puts a file of
   their own, Y, under the name (Usurp), the listing stops showing the file
   the retire moved to the recycle bin (GhostFades: PikPak keeps listing it
   for a moment), the time limit from the record, and again from the retire,
   passes (SettlePasses). ``stubborn``: qBittorrent answers but never does the
   delete, or the rename; or the downloader cannot do the retire, the placing
   or the naming of subtitles at all (cannot_...). ``subs``: A's torrent has
   subtitles of its own beside the video, or the owner put one beside B under
   the official name plus a language.
   The owner edits title, season, year or offset (Edit), so another name is
   the official one and A has the old one until the show's settle names it
   (Settles) or gives up on it (SettleGivesUp); past requested the edit is
   refused (show_edit.py, 409 swap_in_flight), and so are a merge and an undo:
   every swap must end (AlwaysEnds). An edit after the swap ended is not of
   this model, nor is a qBittorrent that does not answer: it ends nothing.
   A question to the owner opens (QuestionOpens: a hold written by the settle,
   or by an edit that finds two episodes to be one) and is answered. The turn
   that writes it ends an automatic switch that is only requested
   (repositories/episode_version.py hold_members, reseat). One opened after the
   old file's id was written is not of this model: an edit is refused then, and
   the settle's own questions are of the numbers of other episodes.
   The owner takes a card away (CardGoes): with its files the releases it
   brought go, A, B or both; without, only the card, its episodes and their
   swaps. The turn ends a requested swap and leaves no release that went in
   use (repositories/episode_version.py end_requested_swaps, files_go); past
   requested it is refused (services/download_removal.py held_answer, 409
   swap_in_flight). What the episode uses afterwards is not of this model. *)
EXTENDS Naturals

CONSTANTS
    AllowIntruder, \* another program may take the official name while free
    RerunRefusesNewHolder, \* the code before the fix: a rerun of staged that
                           \* found another file under the name failed as
                           \* retire_refused, though A was already retired
    ChecksBeforeRetire,    \* staged checks B is still there and the file
                           \* under the name is A's download before it
                           \* records and retires it (FALSE: the code before)
    ChecksComplete,        \* requested and staged wait while B downloads
                           \* again (FALSE: the code before, which took a
                           \* rechecked file's announced size as on disk)
    WaitsOutGhost,         \* old_retired waits while only the retired
                           \* file's id still lists under the name (FALSE:
                           \* the code before, which failed name_taken)
    LostKeepsRecordedId,   \* staged keeps the recorded id on source_dead
                           \* (FALSE: the code before, which kept it only
                           \* when the listing no longer showed that file)
    WaitsForSettle,        \* requested waits until the show is settled
                           \* (FALSE: the code before)
    EditWaitsForSwap,      \* an edit past requested is refused
    RemovalWaitsForSwap,   \* so is taking the card away, files kept or not
                           \* (FALSE: the code before)
    RemovalClearsInUse,    \* the turn leaves no release that went in use
                           \* (FALSE: the code before)
    ChecksSharers,         \* staged refuses to retire a file whose torrent
                           \* another card has too (FALSE: the code before)
    SeesItsSource,         \* old_retired reads whether B is still there
                           \* (FALSE: the code before, which tried the rename
                           \* for ever)
    EndsUnsettled,         \* requested ends once the settle gave up on A
                           \* (FALSE: the code before, which waited for ever)
    LimitsRefusals,        \* what qBittorrent refuses past the time limit
                           \* ends the swap (FALSE: the code before)
    SaysNothingInUse,      \* a failure that finds A gone clears the active
                           \* member (FALSE: the code before, which left A)
    RetiresSidecars,       \* one video and its own subtitles are one release
                           \* (FALSE: the code before, which refused to
                           \* retire a torrent of more than one file)
    OnlyItsSubtitles,      \* placed names the subtitles of B's torrent alone
                           \* (FALSE: the code before, any with a fitting name)
    EndsUnsupported,       \* what the downloader cannot do ends the swap
                           \* (FALSE: the code before, which tried for ever)
    ReadsDisk,             \* the disk says whether B is there (FALSE: the
                           \* code before, which took its torrent's word)
    RefusesUnseen,         \* nothing is retired for a B that cannot be looked
                           \* for (FALSE: the torrent's word is enough there)
    LooksAfterChange,      \* in use and done are written from a look after the
                           \* last change (FALSE: the code before, which wrote
                           \* them once place_file had answered OK)
    AsksThePlanner,        \* a switch nobody asked for begins and removes only
                           \* while the planner would still ask for it (FALSE:
                           \* the code before, which looked at the pin alone)
    HandsTheRestOver,      \* the turn that says done gives the other files of
                           \* B's torrent to the settle (FALSE: the code before,
                           \* which named the subtitles itself and wrote one it
                           \* could not name to the log only)
    LetsGoOfTheLost,       \* whatever step finds B gone leaves no pin on it
                           \* (FALSE: the code before, requested and staged
                           \* did not)
    WaitsForDisk,          \* a disk that is away says nothing (FALSE: the
                           \* code before, which read B on it as gone)
    NeedsItsOwnFile,       \* A goes only for a B no other torrent may have
                           \* written (FALSE: the code before)
    WaitsOutDelete         \* a name is given again only once a delete that
                           \* may still land has landed (FALSE: the code before)

Inflight == {"requested", "staged", "old_retired", "placed"}

VARIABLES step, err, active, recorded, oldFile, newFile, name,
          retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
          victim, usurped, strangerTrashed, retiredWith, ghost, settleUp,
          stubborn, subs, cardGone, went,
          told,    \* B's torrent still says that it is whole
          sees,    \* the downloader can list what is on the disk
          answered,\* place_file said that B has the name
          blind,   \* in use or done was written while B was not there
          pinB,    \* the owner chose B
          asked,   \* a question to the owner, or a setting, forbids automatic switches
          rest,    \* B's own subtitle: none | own (raw name) | due (for the
                   \* settle) | named | said (on the page) | unsaid
          away,    \* the disk of the library is
          rival,   \* another torrent may have written B's file too
          late     \* the delete of A: "no" (none, or it landed), "sent" (it
                   \* may still land), "ate" (it took B's file)
aside == <<asked, rest>>
looks == <<told, sees, answered, blind>>
quirks == <<stubborn, subs, looks, pinB>>
world == <<away, rival>>
swap == <<step, err, active, recorded, oldFile, newFile, name,
          retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
          victim, usurped, strangerTrashed, retiredWith, ghost, settleUp, quirks,
          cardGone, went, aside>>
vars == <<swap, world, late>>
others == <<victim, usurped, strangerTrashed, retiredWith, ghost, settleUp, quirks>>

Init ==
    /\ step = "none" /\ err = "none" /\ active = "A"
    /\ recorded = FALSE
    /\ oldFile = "official" /\ name = "A" /\ newFile = "ready"
    /\ retires = 0 /\ intruded = FALSE /\ timeUp = FALSE
    /\ verifyBad \in BOOLEAN /\ refuse \in BOOLEAN /\ shared \in BOOLEAN
    /\ pinned = FALSE /\ trigger = "none"
    /\ victim = "none" /\ usurped = FALSE /\ strangerTrashed = FALSE
    /\ retiredWith = "none" /\ ghost = FALSE /\ settleUp = FALSE
    /\ stubborn \in {"no", "retire", "place", "cannot_retire", "cannot_place", "cannot_name"}
    /\ subs \in {"none", "own", "owners"}
    /\ cardGone = FALSE
    /\ went = {}               \* the releases that went with the card's files
    /\ told = TRUE /\ sees \in BOOLEAN
    /\ answered = FALSE /\ blind = FALSE /\ pinB = FALSE
    /\ asked = FALSE /\ rest \in {"none", "own"}
    /\ away = FALSE /\ rival = FALSE /\ late = "no"

\* B's file is gone, and all there is to go by says that it is whole.
WordOnly == newFile = "lost" /\ told /\ ~(ReadsDisk /\ sees)
\* The disk is away, and that is taken for an answer.
Unseen == away /\ ReadsDisk /\ ~WaitsForDisk
Gone == Unseen \/ (newFile = "lost" /\ ~WordOnly)
Shares == rival /\ NeedsItsOwnFile
NameIsFree == name = "free" /\ ~ghost /\ (WaitsOutDelete => late # "sent")

(* ---- starting a swap ---- *)

\* renamer decide -> Replace, or reconcile_slots: desired_member is the
\* pinned member first, so an automatic swap starts only on an unpinned slot.
AutoStart ==
    /\ step = "none" /\ ~pinned /\ ~asked
    /\ step' = "requested" /\ trigger' = "auto"
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned>>
    /\ UNCHANGED others

\* POST /episodes/{slot}/switch to B: the slot is pinned to it.
ManualStart ==
    /\ step = "none"
    /\ step' = "requested" /\ trigger' = "manual" /\ pinB' = TRUE /\ pinned' = FALSE
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared>>
    /\ UNCHANGED <<victim, usurped, strangerTrashed, retiredWith, ghost, settleUp,
                   stubborn, subs, looks>>

\* POST /episodes/{slot}/switch keeping the active member: 409 while a swap
\* is in flight.
Pin ==
    /\ step \notin Inflight /\ ~pinned
    /\ pinned' = TRUE /\ pinB' = FALSE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, trigger>>
    /\ UNCHANGED <<victim, usurped, strangerTrashed, retiredWith, ghost, settleUp,
                   stubborn, subs, looks>>

\* The planner would not ask for this switch any more.
Unwanted == AsksThePlanner /\ trigger = "auto" /\ asked

Withdraw ==
    /\ Unwanted /\ (step = "requested" \/ (step = "staged" /\ ~recorded))
    /\ step' = "none" /\ trigger' = "none"
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned>>
    /\ UNCHANGED others

(* ---- requested ---- *)

ReqLost ==
    /\ step = "requested" /\ Gone
    /\ WaitsForSettle => oldFile \notin {"stale", "unsettled"}
    /\ step' = "failed" /\ err' = IF LetsGoOfTheLost THEN "source_dead" ELSE "unsupported"
    /\ pinB' = (pinB /\ ~LetsGoOfTheLost)
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED <<victim, usurped, strangerTrashed, retiredWith, ghost, settleUp,
                   stubborn, subs, looks>>

ReqInSeason ==
    /\ step = "requested" /\ ~Gone /\ ~Unwanted
    /\ ChecksComplete => newFile = "ready" \/ WordOnly
    /\ WaitsForSettle => oldFile \notin {"stale", "unsettled"}
    /\ IF Shares \/ verifyBad
       THEN step' = "failed" /\ err' = IF Shares THEN "same_file" ELSE "verify"
       ELSE step' = "staged" /\ err' = err
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

ReqUnsettled ==
    /\ EndsUnsettled /\ step = "requested" /\ oldFile = "unsettled"
    /\ step' = "failed" /\ err' = "in_use"
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

(* ---- staged: record the file in use, then retire it by that id ---- *)

\* The files under the name staged takes for A's: only A's own download, or
\* without the check any file there (Y, the owner's own file).
Holders == IF ChecksBeforeRetire THEN {"A"} ELSE {"A", "Y"}
\* B is still a verified file, whole on disk (without the checks: not looked
\* at, or a file downloading again, or its torrent's word, taken as there).
Present ==
    ChecksBeforeRetire =>
        /\ ~Unseen
        /\ \/ newFile = "ready" \/ WordOnly
           \/ ~ChecksComplete /\ newFile = "downloading"
NewThere == Present /\ ~Shares

\* A was retired: its id stays recorded and the name no longer holds it.
ARetired == recorded /\ name # victim
\* What staged reads: a file still listed counts as there.
SeesAGone == ARetired /\ ~ghost
Unused(gone) == active' = IF gone /\ SaysNothingInUse THEN "none" ELSE active

StLost ==
    /\ ChecksBeforeRetire
    /\ step = "staged" /\ Gone
    /\ step' = "failed" /\ err' = (IF SeesAGone THEN "source_lost" ELSE "source_dead")
    /\ Unused(SeesAGone)
    /\ pinB' = (pinB /\ ~LetsGoOfTheLost /\ ~SeesAGone)
    /\ IF LostKeepsRecordedId \/ SeesAGone
       THEN UNCHANGED <<recorded, victim>>
       ELSE recorded' = FALSE /\ victim' = "none"
    /\ UNCHANGED <<oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger, usurped, strangerTrashed,
                   retiredWith, ghost, settleUp, stubborn, subs, looks>>

StTimeout ==
    /\ ChecksComplete /\ newFile \in {"downloading", "dead"}
    /\ \/ step = "requested" /\ timeUp /\ (WaitsForSettle => oldFile \notin {"stale", "unsettled"})
       \/ step = "staged" /\ ~recorded /\ timeUp
       \/ step = "staged" /\ recorded /\ settleUp /\ LimitsRefusals
    /\ step' = "failed" /\ err' = "timeout"
    /\ Unused(SeesAGone)
    /\ UNCHANGED <<recorded, oldFile, newFile, name, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

StRival ==
    /\ step = "staged" /\ Present /\ Shares
    /\ step' = "failed" /\ err' = "same_file"
    /\ Unused(SeesAGone)
    /\ UNCHANGED <<recorded, oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger, others>>

StNotOwner ==
    /\ ChecksBeforeRetire
    /\ step = "staged" /\ ~recorded /\ name = "Y" /\ NewThere
    /\ step' = "failed" /\ err' = "refused"
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger, others>>

StShared ==
    /\ ChecksSharers /\ shared
    /\ step = "staged" /\ ~recorded /\ name \in Holders /\ NewThere
    /\ step' = "failed" /\ err' = "refused"
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger, others>>

StBlind ==
    /\ RefusesUnseen /\ ~sees
    /\ ChecksSharers => ~shared
    /\ step = "staged" /\ ~recorded /\ name \in Holders /\ NewThere
    /\ step' = "failed" /\ err' = "cannot_see"
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger, others>>

StRecord ==
    /\ ChecksSharers => ~shared
    /\ RefusesUnseen => sees
    /\ step = "staged" /\ ~recorded /\ name \in Holders /\ NewThere
    /\ ~Unwanted
    /\ recorded' = TRUE /\ victim' = name
    /\ UNCHANGED <<step, err, active, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
                   usurped, strangerTrashed, retiredWith, ghost, settleUp, quirks>>

Refuses == refuse \/ (subs = "own" /\ ~RetiresSidecars)

\* PikPak keeps listing the file it moved to the recycle bin for a moment.
StRetire ==
    /\ step = "staged" /\ recorded /\ name = victim /\ ~Refuses /\ NewThere
    /\ stubborn \notin {"retire", "cannot_retire"}
    /\ name' = "free" /\ retires' = retires + 1 /\ retiredWith' = IF rival THEN "another's" ELSE newFile
    /\ ghost' = TRUE
    /\ IF victim = "A"
       THEN oldFile' = "trash" /\ UNCHANGED strangerTrashed
       ELSE strangerTrashed' = TRUE /\ UNCHANGED oldFile
    /\ UNCHANGED <<step, err, active, recorded, newFile,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger, victim, usurped,
                   settleUp, quirks>>

StRefused ==
    /\ step = "staged" /\ recorded /\ name = victim /\ Refuses /\ NewThere
    /\ step' = "failed" /\ err' = "refused" /\ recorded' = FALSE /\ victim' = "none"
    /\ UNCHANGED <<active, oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger, usurped, strangerTrashed,
                   retiredWith, ghost, settleUp, quirks>>

StGivesUp ==
    /\ LimitsRefusals /\ step = "staged" /\ recorded /\ name = victim
    /\ stubborn = "retire" /\ settleUp /\ NewThere
    /\ step' = "failed" /\ err' = "refused"
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

StCannot ==
    /\ EndsUnsupported /\ step = "staged" /\ recorded /\ name = victim
    /\ ~Refuses /\ stubborn = "cannot_retire" /\ NewThere
    /\ step' = "failed" /\ err' = "unsupported"
    /\ UNCHANGED <<active, recorded, oldFile, newFile, name, retires, intruded,
                   timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

\* No file held the name (nothing to retire), or the recorded one is gone,
\* even when another file has taken the name since (that is name_taken next).
StDone ==
    /\ step = "staged" /\ NewThere
    /\ \/ ~recorded /\ name = "free"
       \/ recorded /\ name # victim
    /\ RerunRefusesNewHolder => name # "X"
    /\ step' = "old_retired" /\ settleUp' = FALSE
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
                   victim, usurped, strangerTrashed, retiredWith, ghost, quirks>>

StRerunRefused ==
    /\ RerunRefusesNewHolder
    /\ step = "staged" /\ recorded /\ name = "X"
    /\ step' = "failed" /\ err' = "refused" /\ recorded' = FALSE
    /\ UNCHANGED <<active, oldFile, newFile, name, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

(* ---- old_retired: place B, then record it ---- *)

Whole == ~Unseen /\ (newFile \in {"ready", "official"} \/ WordOnly)
InItsPlace == ~Unseen /\ name = "B" /\ (newFile = "official" \/ WordOnly)
\* What is written now is written of a B that is not there.
Writes == blind' = (blind \/ newFile # "official")

OrPlace ==
    /\ step = "old_retired" /\ NameIsFree
    /\ Whole \/ (~LooksAfterChange /\ newFile = "downloading")
    /\ stubborn \notin {"place", "cannot_place"} /\ ~Shares
    /\ name' = "B" /\ newFile' = IF newFile = "ready" THEN "official" ELSE newFile
    /\ answered' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED <<victim, usurped, strangerTrashed, retiredWith, ghost, settleUp,
                   stubborn, subs, told, sees, blind, pinB>>

OrRecord ==
    /\ step = "old_retired"
    /\ IF LooksAfterChange THEN InItsPlace ELSE name = "B" \/ answered
    /\ step' = "placed" /\ active' = "B" /\ Writes
    /\ UNCHANGED <<err, recorded, oldFile, newFile, name, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED <<victim, usurped, strangerTrashed, retiredWith, ghost, settleUp,
                   stubborn, subs, told, sees, answered, pinB>>

\* Another file under the name fails at once. A name held only by the retired
\* file still listed fails only past the settle time (before the fix: at once).
OrTaken ==
    /\ step = "old_retired"
    /\ SeesItsSource => ~Gone
    /\ LooksAfterChange => newFile \notin {"downloading", "dead"}
    /\ \/ name = "X"
       \/ ghost /\ (settleUp \/ ~WaitsOutGhost)
    /\ step' = "failed" /\ err' = "name_taken"
    /\ Unused(TRUE)
    /\ UNCHANGED <<recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Lost ==
    /\ Gone
    /\ step' = "failed" /\ err' = "source_lost"
    /\ Unused(TRUE) /\ pinB' = FALSE
    /\ UNCHANGED <<recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED <<victim, usurped, strangerTrashed, retiredWith, ghost, settleUp,
                   stubborn, subs, looks>>

OrLost == SeesItsSource /\ step = "old_retired" /\ Lost
PlLost == LooksAfterChange /\ step = "placed" /\ Lost

NewTimeout ==
    /\ LooksAfterChange /\ step \in {"old_retired", "placed"}
    /\ newFile \in {"downloading", "dead"} /\ settleUp
    /\ step' = "failed" /\ err' = "timeout"
    /\ Unused(TRUE)
    /\ UNCHANGED <<recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

OrGivesUp ==
    /\ LimitsRefusals /\ step = "old_retired" /\ settleUp
    /\ \/ stubborn = "place"
       \/ Shares /\ stubborn # "cannot_place"
    /\ name = "free" /\ ~ghost /\ Whole
    /\ step' = "failed" /\ err' = "downloader"
    /\ Unused(TRUE)
    /\ UNCHANGED <<recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

OrCannot ==
    /\ EndsUnsupported /\ step = "old_retired" /\ stubborn = "cannot_place"
    /\ name = "free" /\ ~ghost /\ Whole
    /\ step' = "failed" /\ err' = "unsupported"
    /\ Unused(recorded)
    /\ UNCHANGED <<recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

\* The settle fills an episode that has no file in use, once it can.
SettlePlaces ==
    /\ step = "failed" /\ active = "none" /\ ~ghost
    /\ \/ NameIsFree /\ newFile = "ready"
       \/ name = "B" /\ newFile = "official"
    /\ name' = "B" /\ newFile' = "official" /\ active' = "B"
    /\ UNCHANGED <<step, err, recorded, oldFile, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Finish ==
    /\ step = "placed" /\ step' = "done" /\ Writes
    /\ LooksAfterChange => InItsPlace
    /\ (stubborn = "cannot_name" /\ ~HandsTheRestOver) => EndsUnsupported
    /\ rest' = CASE rest = "none" -> "none"
                 [] HandsTheRestOver -> "due"
                 [] subs = "owners" \/ stubborn = "cannot_name" -> "unsaid"
                 [] OTHER -> "named"
    /\ subs' = IF subs = "owners" /\ ~OnlyItsSubtitles THEN "renamed" ELSE subs
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
                   victim, usurped, strangerTrashed, retiredWith, ghost, settleUp, stubborn,
                   told, sees, answered, pinB>>

\* Another file has the name, or the downloader does not give it.
SettleNames ==
    /\ step = "done" /\ rest = "due"
    /\ rest' = IF subs = "owners" \/ stubborn = "cannot_name" THEN "said" ELSE "named"
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

(* ---- the owner's question ---- *)

QuestionOpens ==
    /\ ~asked /\ ~recorded /\ step \in {"none", "requested", "staged"}
    /\ asked' = TRUE
    /\ IF AsksThePlanner /\ trigger = "auto" /\ step = "requested"
       THEN step' = "none" /\ trigger' = "none"
       ELSE UNCHANGED <<step, trigger>>
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned>>
    /\ UNCHANGED others

QuestionAnswered ==
    /\ asked /\ asked' = FALSE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

(* ---- environment ---- *)

DiskGoes == sees /\ step \in Inflight /\ ~away /\ away' = TRUE /\ UNCHANGED rival
DiskComes == away /\ away' = FALSE /\ UNCHANGED rival

RivalComes ==
    /\ step \in Inflight /\ newFile \in {"ready", "official"}
    /\ ~rival /\ rival' = TRUE /\ UNCHANGED away

DownloadDone ==
    /\ newFile = "downloading" /\ newFile' = IF name = "B" THEN "official" ELSE "ready"
    /\ UNCHANGED <<step, err, active, recorded, oldFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

DownloadDies ==
    /\ newFile = "downloading" /\ newFile' = "dead"
    /\ UNCHANGED <<step, err, active, recorded, oldFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

TimePasses ==
    /\ ~timeUp /\ step \in {"requested", "staged"} /\ timeUp' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile, name,
                   retires, intruded, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Cancel ==
    /\ step = "requested" /\ step' = "cancelled"
    /\ UNCHANGED <<err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Intrude ==
    /\ AllowIntruder /\ ~intruded /\ name = "free"
    /\ name' = "X" /\ intruded' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile,
                   retires, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

\* A torrent that stays says that B is whole, and that B has its name: for
\* who believes it.
Vanish ==
    /\ step \in Inflight /\ newFile \in {"ready", "official", "downloading"}
    /\ newFile' = "lost"
    /\ told' \in IF newFile = "downloading" THEN {FALSE} ELSE BOOLEAN
    /\ name' = IF name = "B" /\ ~(told' /\ ~(ReadsDisk /\ sees)) THEN "free" ELSE name
    /\ UNCHANGED <<step, err, active, recorded, oldFile,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
                   victim, usurped, strangerTrashed, retiredWith, ghost, settleUp,
                   stubborn, subs, sees, answered, blind, pinB>>

LateLands ==
    /\ late = "sent"
    /\ IF name = "B"
       THEN /\ late' = "ate" /\ newFile' = "lost" /\ told' = TRUE
            /\ name' = IF ReadsDisk /\ sees THEN "free" ELSE name
       ELSE late' = "no" /\ UNCHANGED <<newFile, told, name>>
    /\ UNCHANGED <<step, err, active, recorded, oldFile,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
                   victim, usurped, strangerTrashed, retiredWith, ghost, settleUp,
                   stubborn, subs, sees, answered, blind, pinB>>

\* A qBittorrent recheck: B in the Season folder downloads again.
Recheck ==
    /\ step \in Inflight /\ newFile \in {"ready", "official"}
    /\ newFile' = "downloading"
    /\ UNCHANGED <<step, err, active, recorded, oldFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

\* Once the swap ended, ``ghost`` keeps what its last listing showed.
GhostFades ==
    /\ step \in Inflight /\ ghost /\ ghost' = FALSE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
                   victim, usurped, strangerTrashed, retiredWith, settleUp, quirks>>

SettlePasses ==
    /\ step \in {"old_retired", "placed"} \/ (step = "staged" /\ recorded)
    /\ ~settleUp /\ settleUp' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger,
                   victim, usurped, strangerTrashed, retiredWith, ghost, quirks>>

Usurp ==
    /\ ~usurped /\ ~recorded /\ name = "A"
    /\ step \in {"none", "requested", "staged"}
    /\ name' = "Y" /\ oldFile' = "aside" /\ usurped' = TRUE
    /\ UNCHANGED <<step, err, active, recorded, newFile, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger, victim,
                   strangerTrashed, retiredWith, ghost, settleUp, quirks>>

\* Another name is the official one; A's file still has the old one.
Edit ==
    /\ name = "A"
    /\ step \in {"none", "requested"} \/ (~EditWaitsForSwap /\ step = "staged")
    /\ name' = "free" /\ oldFile' = "stale"
    /\ UNCHANGED <<step, err, active, recorded, newFile, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Settles ==
    /\ oldFile = "stale" /\ name = "free"
    /\ name' = "A" /\ oldFile' = "official"
    /\ UNCHANGED <<step, err, active, recorded, newFile, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

\* A was removed from qBittorrent, or another file has its new name.
SettleGivesUp ==
    /\ oldFile = "stale" /\ oldFile' = "unsettled"
    /\ UNCHANGED <<step, err, active, recorded, newFile, name, retires,
                   intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

CardGoes ==
    /\ step \in Inflight \ {"requested"} => ~RemovalWaitsForSwap
    /\ cardGone' = TRUE
    /\ went' \in SUBSET {"A", "B"}
    /\ step' = IF step = "requested" THEN "cancelled" ELSE step
    /\ active' = IF RemovalClearsInUse /\ active \in went' THEN "none" ELSE active
    /\ UNCHANGED <<err, recorded, oldFile, newFile, name,
                   retires, intruded, timeUp, verifyBad, refuse, shared, pinned, trigger>>
    /\ UNCHANGED others

Looks == ~(away /\ WaitsForDisk)
\* Whether the switch is still wanted is read before anything outside.
Steps == Withdraw \/ (Looks /\
   (\/ ReqInSeason \/ ReqUnsettled \/ ReqLost
    \/ StLost \/ StTimeout \/ StRival \/ StNotOwner \/ StShared \/ StBlind \/ StRecord \/ StRetire \/ StRefused
    \/ StGivesUp \/ StCannot \/ StDone \/ StRerunRefused
    \/ OrPlace \/ OrRecord \/ OrTaken \/ OrLost \/ OrGivesUp \/ OrCannot
    \/ NewTimeout \/ PlLost))
Ends == Looks /\ Finish
Time == TimePasses \/ GhostFades \/ SettlePasses

\* The settle asks the same disk and the same torrents.
Settle ==
    ~away /\ (Settles \/ SettleGivesUp \/ (SettlePlaces /\ ~rival))

Next ==
    /\ ~cardGone
    /\ \/ UNCHANGED <<swap, late>> /\ (DiskGoes \/ DiskComes \/ RivalComes)
       \/ CardGoes /\ UNCHANGED <<aside, world, late>>
       \/ /\ UNCHANGED <<cardGone, went, asked, world, late>>
          /\ Ends \/ (~away /\ SettleNames)
       \/ /\ UNCHANGED <<cardGone, went, rest, world, late>>
          /\ QuestionOpens \/ QuestionAnswered
       \/ LateLands /\ UNCHANGED <<cardGone, went, aside, world>>
       \/ /\ UNCHANGED <<cardGone, went, aside, world>>
          /\ \/ AutoStart \/ ManualStart \/ Pin \/ Edit \/ Settle
             \/ Steps \/ Time
             \/ DownloadDone \/ DownloadDies \/ Cancel \/ Intrude \/ Vanish \/ Recheck
             \/ Usurp
          /\ late' \in IF retires' > retires THEN {late, "sent"} ELSE {late}

(* ---- rules ---- *)

TypeOK ==
    /\ step \in Inflight \cup {"none", "done", "failed", "cancelled"}
    /\ active \in {"A", "B", "none"} /\ went \subseteq {"A", "B"}
    /\ name \in {"A", "B", "X", "Y", "free"}
    /\ oldFile \in {"official", "stale", "unsettled", "trash", "aside"}
    /\ newFile \in {"downloading", "ready", "dead", "official", "lost"}
    /\ victim \in {"none", "A", "Y"}
    /\ retiredWith \in {"none", "downloading", "ready", "dead", "official", "lost", "another's"}
    /\ ghost \in BOOLEAN /\ settleUp \in BOOLEAN /\ cardGone \in BOOLEAN
    /\ stubborn \in {"no", "retire", "place", "cannot_retire", "cannot_place", "cannot_name"}
    /\ subs \in {"none", "own", "owners", "renamed"}
    /\ {told, sees, answered, blind, pinB, asked, away, rival} \subseteq BOOLEAN
    /\ late \in {"no", "sent", "ate"}
    /\ rest \in {"none", "own", "due", "named", "said", "unsaid"}

\* A swap ended in staged on a listing that still showed the retired A: it
\* cannot know better, keeps A active with its id, and asks the settle to look
\* at A again, which says that it is gone.
EndedOnGhost == step = "failed" /\ ghost /\ active = "A" /\ recorded

\* I1: with no swap in flight and the show settled, the file of the active
\* member holds the official name (unless the owner put a file of their own
\* there).
OneActiveNamed ==
    (/\ step \in {"none", "done", "failed", "cancelled"}
     /\ ~EndedOnGhost /\ ~usurped /\ oldFile \notin {"stale", "unsettled"})
        => active \in {name, "none"}

\* An episode whose file is gone says so: no file in use.
InUseIsThere ==
    step \in {"done", "failed"} /\ oldFile = "trash" /\ ~EndedOnGhost => active # "A"

\* Past requested the show is locked: a swap can always go on or end, at the
\* latest when its time limit passes, in requested once the show settled, and
\* with the disk away once it is back.
AlwaysEnds ==
    step \in Inflight => away \/ late = "sent" \/ ENABLED (Steps \/ Ends \/ Time \/ Settle)

\* A swap says that B is gone only when it is.
LostMeansLost == err \in {"source_dead", "source_lost"} => newFile = "lost"

\* I3: the file in use is retired only while B is a verified file, whole on
\* disk, and no other torrent's.
DownloadBeforeDelete ==
    oldFile = "trash" => retiredWith = "ready"

\* The delete of A never takes the file that has its name next.
DeletesOnlyTheOld == late # "ate"

\* In use and done are said of a B that is there, by any downloader that can
\* show it.
WritesWhatIsThere == sees => ~blind

\* A swap that ends because B is gone leaves no pin on it: the next version
\* would never be used.
NoPinOnTheLost ==
    (sees /\ step = "failed" /\ newFile = "lost" /\ err # "in_use") => ~pinB

\* I6: an automatic swap never runs on a pinned slot.
PinnedNeverAuto ==
    (trigger = "auto" /\ step \in Inflight) => ~pinned

\* I8: a rerun never retires a second file.
RerunAddsNothing == retires <= 1

\* I9: a failed swap leaves A active and its file where it was (under the
\* name, or where the owner moved it), or it keeps the id of the file it
\* retired: the page says what became of it.
FailedKeepsTheOld ==
    (step = "failed" /\ went = {}) => (active = "A" /\ oldFile # "trash") \/ recorded

\* Only A's own download is ever retired, never a file the owner put under
\* the name.
RetiresOnlyTheOld == ~strangerTrashed

\* A swap that is done left no second file of the episode behind.
DoneRetiresTheOld == step = "done" => oldFile = "trash"

\* A file another card has too is never retired.
KeepsSharedFile == shared => oldFile # "trash"

\* A card deleted without its files leaves the episode a file: under its name,
\* or under its old one after an edit. A swap that failed after the retire
\* had said before that there is none.
DeletedCardLeavesTheEpisode ==
    (cardGone /\ went = {}) =>
        name # "free" \/ oldFile \in {"stale", "unsettled"} \/ (step = "failed" /\ recorded)

\* No swap of a card that is gone goes on.
NoSwapOfAGoneCard == cardGone => step \notin Inflight

\* The release in use is never one whose files went.
NoneInUseWent == active \notin went

\* A release with subtitles of its own is replaced like any other.
SidecarsAreNoReason ==
    err = "refused" => refuse \/ shared \/ usurped \/ stubborn = "retire"

\* A subtitle that is not B's keeps its name.
LeavesTheOwnersSubtitle == subs # "renamed"

\* name_taken means a file holds the name: never the retired file still
\* listed for a moment after the retire (only once the settle time passed).
NameTakenOnlyWhenTaken ==
    (err = "name_taken" /\ name = "free") => settleUp

\* While the owner has a question to answer, no switch they did not ask for
\* takes a file away.
AskedKeepsTheFile ==
    (asked /\ trigger = "auto") => ~recorded /\ oldFile # "trash"

\* A subtitle a switch leaves without its name is on the page.
NothingLeftUnsaid == rest # "unsaid"

\* Witnesses, expected to fail: each of these states is reachable.
NeverDone == step # "done"
NeverNameTaken == err # "name_taken"
NeverLostAfterRetire == err # "source_lost"
NeverFilledAfterFailure == ~(step = "failed" /\ active = "B")
NeverRefusedUnseen == err # "cannot_see"
NeverSameFile == err # "same_file"
NeverLostInPlace == ~(step = "failed" /\ err = "source_lost" /\ answered)
NeverSaidWhatIsLeft == rest # "said"
NeverWaitsForADelete == ~(step = "old_retired" /\ late = "sent" /\ name = "free" /\ ~ghost)
=============================================================================
