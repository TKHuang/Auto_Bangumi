---------------------------- MODULE InboxDispatch ----------------------------
(* One torrent row with PikPak (the file ledger's inbox). The scheduled
   refresh and a re-download's wake both send it through
   scheduler/jobs/rss_refresh.py _submit_to_inbox, while the owner queues it
   again, disables or enables its card, or excludes it or filters it out,
   and the ledger finishes the attempt or the cloud refuses the send.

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
                 have recorded the row downloaded for it.
     Record(d)   live_attempt -> _record_submitted
                 (mark_downloaded_if_downloadable)
   The owner:
     Queue       bangumi_download._queue_for_inbox: downloaded=False, only
                 for a row the dispatch sends (sendable_with_owner: card
                 enabled, row not excluded, not filtered out); the route
                 refuses any other
     Disable / Enable   bangumi_rules disable keeping files / enable
     Drop / Keep        the row excluded or filtered out, or back in
   The ledger:
     Complete    the attempt completes; the inventory marks the row
                 downloaded in the same transaction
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
    OwnerEdits,          \* FALSE: no disable, enable, exclude or filter edit
    MaxSends, MaxGen     \* state bounds

VARIABLES downloaded, enabled, kept, attempt, gen, lane, pc, mark, stale,
          sends, unwantedSends, duplicates, refusalResends, withdrawals, wrongWithdrawals,
          refusedWaits, retried
vars == <<downloaded, enabled, kept, attempt, gen, lane, pc, mark, stale,
          sends, unwantedSends, duplicates, refusalResends, withdrawals, wrongWithdrawals,
          refusedWaits, retried>>

Live == {"preparing", "sending", "live"}
OwnerWants == enabled /\ kept
Eligible == ~downloaded /\ OwnerWants
SendRead == IF ReadAtSend = "owner" THEN OwnerWants
            ELSE IF ReadAtSend = "row" THEN Eligible ELSE TRUE

TypeOK ==
    /\ downloaded \in BOOLEAN /\ enabled \in BOOLEAN /\ kept \in BOOLEAN
    /\ attempt \in {"none", "preparing", "sending", "live", "complete", "failed"}
    /\ gen \in Nat
    /\ lane \in Dispatchers \cup {"free"}
    /\ pc \in [Dispatchers -> {"idle", "listed", "creating", "prepared", "inflight", "answered"}]
    /\ mark \in [Dispatchers -> Nat]
    /\ stale \in [Dispatchers -> BOOLEAN]
    /\ sends \in Nat /\ unwantedSends \in Nat /\ duplicates \in Nat /\ refusalResends \in Nat
    /\ withdrawals \in Nat /\ wrongWithdrawals \in Nat
    /\ refusedWaits \in BOOLEAN /\ retried \in BOOLEAN

Init ==
    /\ downloaded = FALSE
    /\ enabled = TRUE
    /\ kept = TRUE
    /\ attempt \in {"none", "complete", "failed"}
    /\ gen = 0
    /\ lane = "free"
    /\ pc = [d \in Dispatchers |-> "idle"]
    /\ mark = [d \in Dispatchers |-> 0]
    /\ stale = [d \in Dispatchers |-> FALSE]
    /\ sends = 0 /\ unwantedSends = 0 /\ duplicates = 0 /\ refusalResends = 0
    /\ withdrawals = 0 /\ wrongWithdrawals = 0
    /\ refusedWaits = FALSE /\ retried = FALSE

Owner == <<downloaded, enabled, kept>>
Counters == <<sends, unwantedSends, duplicates, refusalResends, withdrawals, wrongWithdrawals,
              refusedWaits, retried>>
Requeued == IF RequeueUnsent THEN FALSE ELSE downloaded

List(d) ==
    /\ pc[d] = "idle"
    /\ Eligible
    /\ pc' = [pc EXCEPT ![d] = "listed"]
    /\ mark' = [mark EXCEPT ![d] = gen]
    /\ stale' = [stale EXCEPT ![d] = FALSE]
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, gen, lane>>
    /\ UNCHANGED Counters

Create(d) ==
    /\ pc[d] = "listed" /\ lane = "free"
    /\ IF (ListedMark /\ mark[d] # gen) \/ (ReadInAttemptTurn /\ ~Eligible) \/ attempt \in Live
       THEN /\ pc' = [pc EXCEPT ![d] = "answered"]
            /\ UNCHANGED <<attempt, gen, lane>>
       ELSE /\ pc' = [pc EXCEPT ![d] = "creating"]
            /\ attempt' = "preparing"
            /\ gen' = gen + 1
            /\ lane' = d
    /\ duplicates' = IF pc'[d] = "creating" /\ downloaded THEN duplicates + 1 ELSE duplicates
    /\ UNCHANGED <<downloaded, enabled, kept, mark, stale>>
    /\ UNCHANGED <<sends, unwantedSends, refusalResends, withdrawals, wrongWithdrawals, refusedWaits, retried>>

Prepare(d) ==
    /\ pc[d] = "creating"
    /\ pc' = [pc EXCEPT ![d] = "prepared"]
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, gen, lane, mark, stale>>
    /\ UNCHANGED Counters

Send(d) ==
    /\ pc[d] = "prepared"
    /\ IF ~SendRead
       THEN /\ pc' = [pc EXCEPT ![d] = "answered"]
            /\ attempt' = "failed"
            /\ gen' = gen + 1
            /\ lane' = "free"
            /\ downloaded' = Requeued
            /\ withdrawals' = withdrawals + 1
            /\ wrongWithdrawals' = IF OwnerWants THEN wrongWithdrawals + 1 ELSE wrongWithdrawals
            /\ UNCHANGED <<sends, unwantedSends, refusalResends, refusedWaits, retried>>
       ELSE /\ pc' = [pc EXCEPT ![d] = "inflight"]
            /\ attempt' = "sending"
            /\ sends' = sends + 1
            /\ unwantedSends' = IF OwnerWants THEN unwantedSends ELSE unwantedSends + 1
            /\ refusalResends' = IF stale[d] THEN refusalResends + 1 ELSE refusalResends
            /\ retried' = (retried \/ refusedWaits)
            /\ refusedWaits' = FALSE
            /\ UNCHANGED <<downloaded, gen, lane, withdrawals, wrongWithdrawals>>
    /\ UNCHANGED <<enabled, kept, mark, stale, duplicates>>

Answer(d) ==
    /\ pc[d] = "inflight"
    /\ pc' = [pc EXCEPT ![d] = "answered"]
    /\ lane' = "free"
    /\ gen' = gen + 1
    /\ \/ /\ attempt' = "live"
          /\ UNCHANGED <<downloaded, stale, refusedWaits>>
       \/ /\ attempt' = "failed"
          /\ downloaded' = Requeued
          /\ refusedWaits' = TRUE
          \* Every other dispatch that listed the row before this refusal
          \* and has not created its attempt yet overlaps this intent.
          /\ stale' = [e \in Dispatchers |-> stale[e] \/ (e # d /\ pc[e] = "listed")]
    /\ UNCHANGED <<enabled, kept, mark>>
    /\ UNCHANGED <<sends, unwantedSends, duplicates, refusalResends, withdrawals, wrongWithdrawals, retried>>

Record(d) ==
    /\ pc[d] = "answered"
    /\ pc' = [pc EXCEPT ![d] = "idle"]
    /\ downloaded' = (downloaded \/ attempt \in Live)
    /\ UNCHANGED <<enabled, kept, attempt, gen, lane, mark, stale>>
    /\ UNCHANGED Counters

Queue ==
    /\ enabled /\ kept /\ downloaded
    /\ downloaded' = FALSE
    /\ UNCHANGED <<enabled, kept, attempt, gen, lane, pc, mark, stale>>
    /\ UNCHANGED Counters

Disable ==
    /\ OwnerEdits /\ enabled /\ enabled' = FALSE
    /\ UNCHANGED <<downloaded, kept, attempt, gen, lane, pc, mark, stale>>
    /\ UNCHANGED Counters

Enable ==
    /\ OwnerEdits /\ ~enabled /\ enabled' = TRUE
    /\ UNCHANGED <<downloaded, kept, attempt, gen, lane, pc, mark, stale>>
    /\ UNCHANGED Counters

Drop ==
    /\ OwnerEdits /\ kept /\ kept' = FALSE
    /\ UNCHANGED <<downloaded, enabled, attempt, gen, lane, pc, mark, stale>>
    /\ UNCHANGED Counters

Keep ==
    /\ OwnerEdits /\ ~kept /\ kept' = TRUE
    /\ UNCHANGED <<downloaded, enabled, attempt, gen, lane, pc, mark, stale>>
    /\ UNCHANGED Counters

Complete ==
    /\ attempt = "live"
    /\ attempt' = "complete"
    /\ gen' = gen + 1
    /\ downloaded' = TRUE
    /\ UNCHANGED <<enabled, kept, lane, pc, mark, stale>>
    /\ UNCHANGED Counters

Next ==
    \/ \E d \in Dispatchers : List(d) \/ Create(d) \/ Prepare(d) \/ Send(d) \/ Answer(d) \/ Record(d)
    \/ Queue \/ Disable \/ Enable \/ Drop \/ Keep \/ Complete

Bound == sends <= MaxSends /\ gen <= MaxGen

\* Every attempt starts while the row still waits for the downloader (never
\* one the other dispatch had just sent and the ledger completed), and every
\* send goes out while its card is enabled and the row is neither excluded
\* nor filtered out: never one the owner turned off after a dispatch read it
\* or while its folder was made.
SendsOnlyWhatIsWanted == unwantedSends = 0 /\ duplicates = 0

\* A send is withdrawn only when the owner turned the row off.
WithdrawsOnlyWhatTheOwnerTurnedOff == wrongWithdrawals = 0

\* A row whose newest attempt failed before any task (refused, withdrawn)
\* waits for the next dispatch: never marked downloaded with no task.
UnsentRowWaits == attempt = "failed" => ~downloaded

\* No dispatch that listed the row before the cloud refused another
\* dispatch's send of it sends it again: that refusal stands until a later
\* listing (the next refresh, or the owner's Download) picks the row anew.
NeverResendsARefusal == refusalResends = 0

\* Witnesses: a send happens; the row is sent again (after a refusal, or
\* completed and queued again); a refused row is sent again by a later
\* listing; a send is withdrawn before it began.
NeverSent == sends = 0
NeverResent == sends <= 1
NeverRetriedAfterRefusal == ~retried
NeverWithdrawn == withdrawals = 0
=============================================================================
