---------------------------- MODULE InboxDispatch ----------------------------
(* One torrent row with PikPak (the file ledger's inbox). The scheduled
   refresh and a re-download's wake both send it through
   scheduler/jobs/rss_refresh.py _submit_to_inbox, while the owner queues it
   again, disables or enables its card, or excludes it or filters it out,
   and the ledger finishes the attempt or the cloud refuses the send.

   After a switch from qBittorrent to PikPak the row may still be on its way
   to the qBittorrent used before (qbSent, state DOWNLOADING), which no
   listing takes:
     Unsends     download_submit.py confirm_sent, which every refresh runs
                 before it lists: with PikPak such a row waits again. One
                 queue turn, never in the lane: a refresh that waited for a
                 send in flight there would list the row after its refusal
     PassesOver  before (UnsendsFirst = FALSE) the refresh listed without
                 that, and never sent the row

   A dispatch d (the refresh, or wake_inbox_dispatch's _send_woken):
     List(d)     _submit_to_inbox lists the row (get_downloadable, and the
                 row's newest attempt: Listed, kept as mark[d]) and reads it
                 again with _still_downloadable (sendable_with_owner: the
                 owner card and its filter) in its own queue turn, before
                 the lane; a row that fails it is skipped
     Create(d)   InboxService.submit: takes the lane; the queue turn that
                 creates the attempt. With ListedMark it first compares the
                 newest attempt with mark[d] (another dispatch started or
                 ended one since: skip); with ReadInAttemptTurn it asks
                 still_wanted. uq_attempt_live: no new attempt while one is
                 live.
     Prepare(d)  _make_folder and _folder_is_empty: slow cloud calls, out
                 of the queue; the owner's edits land meanwhile
     PrepareFails(d)  the folder or its listing failed: submit returns with
                 the attempt still submitting and nothing sent ("stuck",
                 live), the lane free; recover_submitting sends it later
     Send(d)     _send: the queue turn that writes the note "sending". With
                 ReadAtSend = "owner" it asks owner_wants there
                 (wanted_with_owner: card, exclusion, filter; not the
                 downloaded flag) and, when the owner turned the row off,
                 fails the attempt (withdrawn_before_send) and sends
                 nothing; else drive.submit is in flight. "row" asks the
                 creation turn's still_wanted again, downloaded flag
                 included (a rejected design); "none" asks nothing.
     Answer(d)   the cloud's answer: a task (accepted; a throttled or
                 unknown send also stays live, which file-ledger models), or
                 a refusal (rejected, a duplicate it cannot forget): the
                 attempt fails and the row keeps waiting. Then the lane is
                 free. With RequeueUnsent an attempt that fails before any
                 task (refused or withdrawn) puts its row back to wait
                 (requeue_unsent): another dispatch that saw it live may
                 have recorded the row downloaded for it. A throttled send
                 made no task: the attempt stays submitting, not_sent
                 ("stuck"), for recover_submitting after the cooldown.
     Record(d)   live_attempt -> _record_submitted
                 (mark_downloaded_if_downloadable)
   With IsPack the row is a collection (domain/collection.py). Once the owner
   asked for it (Queue: TorrentState.QUEUED) and with HoldsRefusedPack, a send
   PikPak refuses (a throttle too, which otherwise waits "stuck") fails the
   attempt and keeps the row downloaded (InboxService._fail_unsent): no dispatch
   or recovery sends it again; only the owner's next Queue does. A refused row
   of a collection the owner never asked for waits like any other.
   Recovery (recover_submitting, from the rename job's ledger tick), on a
   stuck attempt; it holds the lane from its first read to the answer:
     RecoverPrepare   _recover: the folder made, or the empty folder listed
                 in full (and the throttle's cooldown passed); slow cloud
                 calls, out of the queue; the owner's edits land meanwhile
     RecoverSend _send, the queue turn that writes "sending". With
                 RecoveryReadsOwner it asks _owner_wants there
                 (wanted_with_owner) and withdraws as Send(d) does; without
                 it (before this fix) it sends whatever the owner saved
     RecoverAnswer    a task, a refusal (the attempt fails; with
                 RecoveryRequeues the row waits again, requeue_unsent), or a
                 throttle (stuck again). A send of unknown outcome is only
                 read and reconciled afterwards (file-ledger's Recover): it
                 never sends again, so it is a task here
   The owner:
     Queue       bangumi_download._queue_for_inbox: downloaded=False, only
                 for a row of an enabled card
                 that is not excluded; the route refuses any other. It picks
                 the row (torrent.picked), so a filtered one is Kept and then
                 queued: from here no filter drops it (sendable_with_owner,
                 wanted_with_owner). With QueueRefusesLive it also refuses
                 (409) a row whose attempt is live: no dispatch could start
                 one for it (uq_attempt_live), so a 200 would say queued
                 while the dispatch only marks the row downloaded again
                 (prod 2026-12-13, attempt 1041)
     Disable / Enable   bangumi_rules disable keeping files / enable
     Drop / Keep        the row excluded, or filtered out without a pick, or
                 back in (kept = neither)
     RemoveWithFiles    bangumi_rules disable with files, one turn
                 (download_removal.py _decide_ledger; only with
                 RemovesFiles): the card is off; a live attempt surely never
                 sent (surely_unsent) is abandoned, any other is taken off
                 the row (unwant) and goes on as "old"; the row waits to be
                 downloaded again when files or a live attempt of it go
   The ledger:
     Complete    the attempt completes; the inventory marks the row
                 downloaded in the same transaction
     OldEnds     the attempt taken off its row ends once its task stopped
                 writing, and the same turn opens the PURGE of its files
     OldAbandoned  recover_submitting: one the drive said it made no task of
   With WaitsForOld submit starts no attempt while an old one of the hash
   goes on (LedgerRepository.unwanted_live): PikPak would answer the send
   with that same task, whose files are about to go.
   gen counts every change of the row's newest attempt (a new one, or a
   new state), which is what Listed compares. A finished dispatch may run
   again (the next refresh, another wake). *)
EXTENDS Naturals

CONSTANTS
    Dispatchers,
    ReadInAttemptTurn,   \* submit asks still_wanted where it creates the attempt
    ReadAtSend,          \* "owner", "row" or "none": what _send reads where the send begins
    ListedMark,          \* submit skips a row whose newest attempt changed since it was listed
    RequeueUnsent,       \* a dispatch's attempt that ends before any task puts its row back to wait
    RecoveryReadsOwner,  \* recover_submitting's send asks _owner_wants where it begins
    RecoveryRequeues,    \* a refusal of recover_submitting's send puts the row back to wait
    OwnerEdits,          \* FALSE: no disable, enable, exclude or filter edit
    QueueRefusesLive,    \* the owner's Download refuses a row whose attempt is live (409)
    IsPack,              \* the row is a collection
    HoldsRefusedPack,    \* a refused send of a collection the owner asked for waits for them
    RemovesFiles,        \* the owner may disable the card with its files
    WaitsForOld,         \* no new attempt while one taken off the row goes on
    FromQb,              \* the row may have been sent to the qBittorrent used before
    UnsendsFirst,        \* the refresh lets such a row wait again before it lists
    MaxSends, MaxGen     \* state bounds

VARIABLES downloaded, enabled, kept, attempt, gen, lane, pc, mark, stale, rpc,
          sends, unwantedSends, duplicates, refusalResends, withdrawals, wrongWithdrawals,
          refusedWaits, retried, recoverySends,
          queued, queuedAt, bornAt, phantom,
          asked, held, unasked,
          old, removed, qbSent, passedOver
vars == <<downloaded, enabled, kept, attempt, gen, lane, pc, mark, stale, rpc,
          sends, unwantedSends, duplicates, refusalResends, withdrawals, wrongWithdrawals,
          refusedWaits, retried, recoverySends,
          queued, queuedAt, bornAt, phantom,
          asked, held, unasked, old, removed, qbSent, passedOver>>
oldVars == <<old, removed>>
qbVars == <<qbSent, passedOver>>
qVars == <<queued, queuedAt, bornAt, phantom>>
aVars == <<asked, held, unasked>>

Live == {"preparing", "stuck", "sending", "live"}
OwnerWants == enabled /\ kept
Eligible == ~downloaded /\ OwnerWants /\ ~qbSent
Asked == IsPack /\ asked
Holds == HoldsRefusedPack /\ Asked
SendRead == IF ReadAtSend = "owner" THEN OwnerWants
            ELSE IF ReadAtSend = "row" THEN Eligible ELSE TRUE

TypeOK ==
    /\ downloaded \in BOOLEAN /\ enabled \in BOOLEAN /\ kept \in BOOLEAN
    /\ attempt \in {"none", "preparing", "stuck", "sending", "live", "complete", "failed"}
    /\ gen \in Nat
    /\ lane \in Dispatchers \cup {"free", "recovery"}
    /\ pc \in [Dispatchers -> {"idle", "listed", "creating", "prepared", "inflight", "answered"}]
    /\ mark \in [Dispatchers -> Nat]
    /\ stale \in [Dispatchers -> BOOLEAN]
    /\ rpc \in {"idle", "prepared", "inflight"}
    /\ sends \in Nat /\ unwantedSends \in Nat /\ duplicates \in Nat /\ refusalResends \in Nat
    /\ withdrawals \in Nat /\ wrongWithdrawals \in Nat
    /\ refusedWaits \in BOOLEAN /\ retried \in BOOLEAN
    /\ recoverySends \in Nat
    /\ queued \in BOOLEAN /\ queuedAt \in Nat /\ bornAt \in Nat /\ phantom \in BOOLEAN
    /\ asked \in BOOLEAN /\ held \in BOOLEAN /\ unasked \in Nat
    /\ old \in {"none", "stuck", "sending", "live"} /\ removed \in BOOLEAN
    /\ qbSent \in BOOLEAN /\ passedOver \in BOOLEAN

Init ==
    /\ downloaded = FALSE
    /\ enabled = TRUE
    /\ kept = TRUE
    /\ attempt \in {"none", "complete", "failed"}
    /\ qbSent \in IF FromQb /\ attempt = "none" THEN BOOLEAN ELSE {FALSE}
    /\ passedOver = FALSE
    /\ gen = 0
    /\ lane = "free"
    /\ pc = [d \in Dispatchers |-> "idle"]
    /\ mark = [d \in Dispatchers |-> 0]
    /\ stale = [d \in Dispatchers |-> FALSE]
    /\ rpc = "idle"
    /\ sends = 0 /\ unwantedSends = 0 /\ duplicates = 0 /\ refusalResends = 0
    /\ withdrawals = 0 /\ wrongWithdrawals = 0
    /\ refusedWaits = FALSE /\ retried = FALSE
    /\ recoverySends = 0
    /\ queued = FALSE /\ queuedAt = 0 /\ bornAt = 0 /\ phantom = FALSE
    /\ asked = FALSE /\ held = FALSE /\ unasked = 0
    /\ old = "none"        \* the attempt taken off the row, while it goes on
    /\ removed = FALSE     \* the owner removed the row's files and nothing was sent since

Owner == <<downloaded, enabled, kept>>
Counters == <<sends, unwantedSends, duplicates, refusalResends, withdrawals, wrongWithdrawals,
              refusedWaits, retried, recoverySends>>
Requeued == IF RequeueUnsent THEN FALSE ELSE downloaded
RecoveryRequeued == IF RecoveryRequeues THEN FALSE ELSE downloaded
\* Every dispatch that listed the row before a refusal and has not created
\* its attempt yet overlaps that intent.
StaleAfterRefusal(by) == [e \in Dispatchers |-> stale[e] \/ (e # by /\ pc[e] = "listed")]

RowVars == <<downloaded, enabled, kept, attempt, gen, lane, pc, mark, stale, rpc>>

Unsends ==
    /\ UnsendsFirst /\ qbSent
    /\ qbSent' = FALSE
    /\ UNCHANGED passedOver
    /\ UNCHANGED RowVars /\ UNCHANGED Counters /\ UNCHANGED aVars
    /\ UNCHANGED qVars /\ UNCHANGED oldVars

PassesOver ==
    /\ ~UnsendsFirst /\ qbSent /\ ~downloaded /\ OwnerWants /\ pc["refresh"] = "idle"
    /\ passedOver' = TRUE
    /\ UNCHANGED qbSent
    /\ UNCHANGED RowVars /\ UNCHANGED Counters /\ UNCHANGED aVars
    /\ UNCHANGED qVars /\ UNCHANGED oldVars

List(d) ==
    /\ pc[d] = "idle"
    /\ Eligible
    /\ pc' = [pc EXCEPT ![d] = "listed"]
    /\ mark' = [mark EXCEPT ![d] = gen]
    /\ stale' = [stale EXCEPT ![d] = FALSE]
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, gen, lane, rpc>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

Create(d) ==
    /\ pc[d] = "listed" /\ lane = "free"
    /\ IF \/ ListedMark /\ mark[d] # gen
          \/ ReadInAttemptTurn /\ ~Eligible
          \/ attempt \in Live
          \/ WaitsForOld /\ old # "none"
       THEN /\ pc' = [pc EXCEPT ![d] = "answered"]
            /\ UNCHANGED <<attempt, gen, lane>>
       ELSE /\ pc' = [pc EXCEPT ![d] = "creating"]
            /\ attempt' = "preparing"
            /\ gen' = gen + 1
            /\ lane' = d
    /\ bornAt' = IF pc'[d] = "creating" THEN gen' ELSE bornAt
    /\ removed' = (removed /\ pc'[d] # "creating")
    /\ UNCHANGED <<queued, queuedAt, phantom, old>>
    /\ duplicates' = IF pc'[d] = "creating" /\ downloaded THEN duplicates + 1 ELSE duplicates
    /\ UNCHANGED <<downloaded, enabled, kept, mark, stale, rpc>>
    /\ UNCHANGED <<sends, unwantedSends, refusalResends, withdrawals, wrongWithdrawals, refusedWaits, retried,
                   recoverySends>>
    /\ UNCHANGED aVars

Prepare(d) ==
    /\ pc[d] = "creating"
    /\ pc' = [pc EXCEPT ![d] = "prepared"]
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, gen, lane, mark, stale, rpc>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

PrepareFails(d) ==
    /\ pc[d] = "creating"
    /\ pc' = [pc EXCEPT ![d] = "answered"]
    /\ attempt' = IF attempt = "preparing" THEN "stuck" ELSE attempt
    /\ lane' = "free"
    /\ UNCHANGED <<downloaded, enabled, kept, gen, mark, stale, rpc>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

\* The attempt was abandoned while its folder was made (RemoveWithFiles):
\* the turn that would begin the send finds it no longer submitting.
FindsAbandoned(d) ==
    /\ pc[d] = "prepared" /\ attempt # "preparing"
    /\ pc' = [pc EXCEPT ![d] = "answered"]
    /\ lane' = "free"
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, gen, mark, stale, rpc>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

Send(d) ==
    /\ pc[d] = "prepared" /\ attempt = "preparing"
    /\ IF ~SendRead
       THEN /\ pc' = [pc EXCEPT ![d] = "answered"]
            /\ attempt' = "failed"
            /\ gen' = gen + 1
            /\ lane' = "free"
            /\ downloaded' = Requeued
            /\ withdrawals' = withdrawals + 1
            /\ wrongWithdrawals' = IF OwnerWants THEN wrongWithdrawals + 1 ELSE wrongWithdrawals
            /\ UNCHANGED <<sends, unwantedSends, refusalResends, refusedWaits, retried, unasked>>
       ELSE /\ pc' = [pc EXCEPT ![d] = "inflight"]
            /\ unasked' = IF held THEN unasked + 1 ELSE unasked
            /\ attempt' = "sending"
            /\ sends' = sends + 1
            /\ unwantedSends' = IF OwnerWants THEN unwantedSends ELSE unwantedSends + 1
            /\ refusalResends' = IF stale[d] THEN refusalResends + 1 ELSE refusalResends
            /\ retried' = (retried \/ refusedWaits)
            /\ refusedWaits' = FALSE
            /\ UNCHANGED <<downloaded, gen, lane, withdrawals, wrongWithdrawals>>
    /\ UNCHANGED <<enabled, kept, mark, stale, duplicates, rpc, recoverySends, asked, held>>

\* The answer of a send whose attempt was taken off the row meanwhile:
\* nothing is written to the row.
OldAnswered == old' \in {"live", "none", "stuck"}

AnswerOld(d) ==
    /\ pc[d] = "inflight" /\ old = "sending"
    /\ OldAnswered
    /\ pc' = [pc EXCEPT ![d] = "answered"]
    /\ lane' = "free"
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, gen, mark, stale, rpc, removed>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

Answer(d) ==
    /\ pc[d] = "inflight" /\ old # "sending"
    /\ pc' = [pc EXCEPT ![d] = "answered"]
    /\ lane' = "free"
    /\ \/ /\ attempt' = "live"
          /\ gen' = gen + 1
          /\ UNCHANGED <<downloaded, stale, refusedWaits, held>>
       \/ /\ attempt' = "failed"
          /\ gen' = gen + 1
          /\ downloaded' = IF Holds THEN TRUE ELSE Requeued
          /\ held' = (held \/ Asked)
          /\ refusedWaits' = TRUE
          /\ stale' = StaleAfterRefusal(d)
       \/ /\ ~Holds /\ attempt' = "stuck"
          /\ held' = (held \/ Asked)
          /\ UNCHANGED <<gen, downloaded, stale, refusedWaits>>
    /\ UNCHANGED <<enabled, kept, mark, rpc, asked, unasked>>
    /\ UNCHANGED <<sends, unwantedSends, duplicates, refusalResends, withdrawals, wrongWithdrawals, retried,
                   recoverySends>>

Record(d) ==
    /\ pc[d] = "answered"
    /\ pc' = [pc EXCEPT ![d] = "idle"]
    /\ downloaded' = (downloaded \/ attempt \in Live)
    /\ phantom' = (phantom \/ (queued /\ ~downloaded /\ attempt \in Live /\ bornAt <= queuedAt))
    /\ queued' = (queued /\ ~downloaded')
    /\ UNCHANGED <<queuedAt, bornAt>>
    /\ UNCHANGED <<enabled, kept, attempt, gen, lane, mark, stale, rpc>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

RecoverPrepare ==
    /\ rpc = "idle" /\ attempt = "stuck" /\ lane = "free"
    /\ rpc' = "prepared"
    /\ lane' = "recovery"
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, gen, pc, mark, stale>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

RecoverFindsAbandoned ==
    /\ rpc = "prepared" /\ attempt # "stuck"
    /\ rpc' = "idle"
    /\ lane' = "free"
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, gen, pc, mark, stale>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

RecoverSend ==
    /\ rpc = "prepared" /\ attempt = "stuck"
    /\ IF RecoveryReadsOwner /\ ~OwnerWants
       THEN /\ rpc' = "idle"
            /\ attempt' = "failed"
            /\ gen' = gen + 1
            /\ lane' = "free"
            /\ downloaded' = RecoveryRequeued
            /\ withdrawals' = withdrawals + 1
            /\ UNCHANGED <<sends, unwantedSends, refusedWaits, retried, recoverySends, unasked>>
       ELSE /\ rpc' = "inflight"
            /\ unasked' = IF held THEN unasked + 1 ELSE unasked
            /\ attempt' = "sending"
            /\ sends' = sends + 1
            /\ recoverySends' = recoverySends + 1
            /\ unwantedSends' = IF OwnerWants THEN unwantedSends ELSE unwantedSends + 1
            /\ retried' = (retried \/ refusedWaits)
            /\ refusedWaits' = FALSE
            /\ UNCHANGED <<downloaded, gen, lane, withdrawals>>
    /\ UNCHANGED <<enabled, kept, pc, mark, stale, duplicates, refusalResends, wrongWithdrawals, asked, held>>

RecoverAnswerOld ==
    /\ rpc = "inflight" /\ old = "sending"
    /\ OldAnswered
    /\ rpc' = "idle"
    /\ lane' = "free"
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, gen, pc, mark, stale, removed>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

RecoverAnswer ==
    /\ rpc = "inflight" /\ old # "sending"
    /\ rpc' = "idle"
    /\ lane' = "free"
    /\ \/ /\ attempt' = "live"
          /\ gen' = gen + 1
          /\ UNCHANGED <<downloaded, stale, refusedWaits, held>>
       \/ /\ attempt' = "failed"
          /\ gen' = gen + 1
          /\ downloaded' = IF Holds THEN TRUE ELSE RecoveryRequeued
          /\ held' = (held \/ Asked)
          /\ refusedWaits' = TRUE
          /\ stale' = StaleAfterRefusal("none")
       \/ /\ ~Holds /\ attempt' = "stuck"
          /\ held' = (held \/ Asked)
          /\ UNCHANGED <<gen, downloaded, stale, refusedWaits>>
    /\ UNCHANGED <<enabled, kept, pc, mark, asked, unasked>>
    /\ UNCHANGED <<sends, unwantedSends, duplicates, refusalResends, withdrawals, wrongWithdrawals, retried,
                   recoverySends>>

\* A collection's row can be asked for while it waits, too (Download on a
\* refused row).
Queue ==
    /\ enabled /\ kept /\ (downloaded \/ IsPack \/ qbSent)
    /\ QueueRefusesLive => attempt \notin Live
    /\ downloaded' = FALSE
    /\ qbSent' = FALSE /\ UNCHANGED passedOver
    /\ queued' = TRUE
    /\ queuedAt' = gen
    /\ asked' = IsPack
    /\ held' = FALSE
    /\ UNCHANGED <<bornAt, phantom, unasked>>
    /\ UNCHANGED <<enabled, kept, attempt, gen, lane, pc, mark, stale, rpc>>
    /\ UNCHANGED Counters

Disable ==
    /\ OwnerEdits /\ enabled /\ enabled' = FALSE
    /\ UNCHANGED <<downloaded, kept, attempt, gen, lane, pc, mark, stale, rpc>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

Enable ==
    /\ OwnerEdits /\ ~enabled /\ enabled' = TRUE
    /\ UNCHANGED <<downloaded, kept, attempt, gen, lane, pc, mark, stale, rpc>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

Drop ==
    /\ OwnerEdits /\ kept /\ kept' = FALSE
    /\ UNCHANGED <<downloaded, enabled, attempt, gen, lane, pc, mark, stale, rpc>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

Keep ==
    /\ OwnerEdits /\ ~kept /\ kept' = TRUE
    /\ UNCHANGED <<downloaded, enabled, attempt, gen, lane, pc, mark, stale, rpc>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

Complete ==
    /\ attempt = "live"
    /\ attempt' = "complete"
    /\ gen' = gen + 1
    /\ downloaded' = TRUE
    /\ phantom' = (phantom \/ (queued /\ ~downloaded /\ bornAt <= queuedAt))
    /\ queued' = FALSE
    /\ UNCHANGED <<queuedAt, bornAt>>
    /\ UNCHANGED <<enabled, kept, lane, pc, mark, stale, rpc>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

\* A live attempt surely never sent is abandoned at once; any other goes on
\* off the row, and its newest attempt is an earlier one or none.
RemoveWithFiles ==
    /\ RemovesFiles /\ enabled
    /\ enabled' = FALSE
    /\ CASE attempt \in {"preparing", "stuck"} ->
              attempt' = "failed" /\ gen' = gen + 1 /\ downloaded' = FALSE /\ removed' = TRUE /\ UNCHANGED old
         [] attempt \in {"sending", "live"} ->
              attempt' = "none" /\ gen' = gen + 1 /\ downloaded' = FALSE /\ removed' = TRUE /\ old' = attempt
         [] attempt = "complete" ->
              downloaded' = FALSE /\ removed' = TRUE /\ UNCHANGED <<attempt, gen, old>>
         [] OTHER -> UNCHANGED <<attempt, gen, downloaded, removed, old>>
    /\ UNCHANGED <<kept, lane, pc, mark, stale, rpc>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

OldEnds ==
    /\ old = "live"
    /\ old' = "none"
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, gen, lane, pc, mark, stale, rpc, removed>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

OldAbandoned ==
    /\ old = "stuck" /\ lane = "free"
    /\ old' = "none"
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, gen, lane, pc, mark, stale, rpc, removed>>
    /\ UNCHANGED Counters /\ UNCHANGED aVars

Next ==
    \/ (\E d \in Dispatchers : Create(d)) /\ UNCHANGED qbVars
    \/ (\E d \in Dispatchers : Record(d)) /\ UNCHANGED oldVars /\ UNCHANGED qbVars
    \/ /\ \/ \E d \in Dispatchers : \/ List(d) \/ Prepare(d) \/ PrepareFails(d)
                                     \/ FindsAbandoned(d) \/ Send(d) \/ Answer(d)
          \/ RecoverPrepare \/ RecoverFindsAbandoned \/ RecoverSend \/ RecoverAnswer
          \/ Disable \/ Enable \/ Drop \/ Keep
       /\ UNCHANGED qVars /\ UNCHANGED oldVars /\ UNCHANGED qbVars
    \/ /\ \/ \E d \in Dispatchers : AnswerOld(d)
          \/ RecoverAnswerOld \/ RemoveWithFiles \/ OldEnds \/ OldAbandoned
       /\ UNCHANGED qVars /\ UNCHANGED qbVars
    \/ Queue /\ UNCHANGED oldVars
    \/ Complete /\ UNCHANGED oldVars /\ UNCHANGED qbVars
    \/ Unsends \/ PassesOver

Bound == sends <= MaxSends /\ gen <= MaxGen

\* Every attempt starts while the row still waits for the downloader (never
\* one the other dispatch had just sent and the ledger completed), and every
\* send goes out while its card is enabled and the row is neither excluded
\* nor filtered out: never one the owner turned off after a dispatch read it
\* or while its folder was made.
SendsOnlyWhatIsWanted == unwantedSends = 0 /\ duplicates = 0

\* The owner's Download that answered queued (200) is kept by a new
\* attempt: the row is marked downloaded again only by an attempt that
\* started after the queue, never by the one that was already live
\* (which would make the 200 a lie: nothing new is sent).
QueueStartsANewAttempt == ~phantom

\* A send is withdrawn only when the owner turned the row off.
WithdrawsOnlyWhatTheOwnerTurnedOff == wrongWithdrawals = 0

\* A row whose newest attempt failed before any task (refused, withdrawn)
\* waits for the next dispatch: never marked downloaded with no task. The one
\* exception is a refusal the row holds for the owner (HoldsRefusedPack).
UnsentRowWaits == attempt = "failed" /\ ~(HoldsRefusedPack /\ held) => ~downloaded

\* Once PikPak refused a collection the owner asked for, nothing sends it
\* until the owner asks again.
RefusedPackWaitsForOwner == unasked = 0
NeverRefusedAskedPack == ~held

\* No dispatch that listed the row before the cloud refused another
\* dispatch's send of it sends it again: that refusal stands until a later
\* listing (the next refresh, or the owner's Download) picks the row anew.
NeverResendsARefusal == refusalResends = 0

\* A new download is never sent while the removed one of the same torrent
\* still goes on: PikPak would give it the task whose files are about to go.
NewDownloadIsItsOwn == ~(attempt \in {"sending", "live"} /\ old # "none")

\* After a disable with files the row waits to be downloaded again: nothing
\* marks it downloaded before something was sent for it, so enabling the card
\* brings the show back.
RemovedRowWaits == removed => ~downloaded

\* A row the qBittorrent used before was sent is not left behind: no refresh
\* passes over it while the owner wants it and it is not downloaded.
SwitchedRowIsSent == ~passedOver

\* Witness: a row is still on its way to the qBittorrent used before.
NeverLeftByQb == ~qbSent

\* Witnesses: a download is taken off the row while it runs; the row is sent
\* again after its files were removed.
NeverTakenOff == old = "none"
NeverSentAfterRemoval == ~(attempt = "live" /\ sends > 1 /\ ~removed)

\* Witnesses: a send happens; the row is sent again (after a refusal, or
\* completed and queued again); a refused row is sent again by a later
\* listing; a send is withdrawn before it began.
NeverSent == sends = 0
NeverResent == sends <= 1
NeverRetriedAfterRefusal == ~retried
NeverWithdrawn == withdrawals = 0
\* Witness: recover_submitting sends a stuck attempt.
NeverRecoverySent == recoverySends = 0
=============================================================================
