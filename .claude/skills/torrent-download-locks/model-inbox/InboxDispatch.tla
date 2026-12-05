---------------------------- MODULE InboxDispatch ----------------------------
(* One torrent row with PikPak (the file ledger's inbox). The scheduled
   refresh and a re-download's wake both send it through
   scheduler/jobs/rss_refresh.py _submit_to_inbox, while the owner queues it
   again, disables or enables its card, or excludes it or filters it out,
   and the ledger finishes the attempt or the cloud refuses the send.

   A dispatch d (the refresh, or wake_inbox_dispatch's _send_woken):
     Pick(d)     _still_downloadable in its own queue turn, before the lane
                 (get_downloadable, downloadable_with_owner, the owner card
                 and its filter); a row that fails it is skipped
     Attempt(d)  InboxService.submit: in the lane, the queue turn that
                 creates the attempt. With ReadInAttemptTurn it asks
                 still_wanted (_still_downloadable) first. uq_attempt_live:
                 no new attempt while one is live. A new attempt is sent.
     Record(d)   live_attempt -> _record_submitted
                 (mark_downloaded_if_downloadable)
   The owner:
     Queue       bangumi_download._queue_for_inbox: downloaded=False; the
                 route refuses a disabled card or an excluded row
                 (_redownload_owners), so only those are queued
     Disable / Enable   bangumi_rules disable keeping files / enable
     Drop / Keep        the row excluded or filtered out, or back in
   The ledger and the cloud:
     Complete    the attempt completes; the inventory marks the row
                 downloaded in the same transaction
     Refuse      the cloud refused the send (rejected, or a duplicate it
                 cannot forget): the attempt fails and the row keeps
                 waiting. A throttled or unknown send stays live, which
                 the model keeps as a live attempt.
   A finished dispatch may run again (the next refresh, another wake). *)
EXTENDS Naturals

CONSTANTS
    Dispatchers,
    ReadInAttemptTurn,   \* InboxService.submit asks still_wanted in the
                         \* turn that creates the attempt
    OwnerEdits,          \* FALSE: no disable, enable, exclude or filter edit
    MaxSends             \* state bound

VARIABLES downloaded, enabled, kept, attempt, pc, sends, unwantedSends
vars == <<downloaded, enabled, kept, attempt, pc, sends, unwantedSends>>

Eligible == ~downloaded /\ enabled /\ kept

TypeOK ==
    /\ downloaded \in BOOLEAN /\ enabled \in BOOLEAN /\ kept \in BOOLEAN
    /\ attempt \in {"none", "live", "complete", "failed"}
    /\ pc \in [Dispatchers -> {"idle", "picked", "attempted"}]
    /\ sends \in Nat /\ unwantedSends \in Nat

Init ==
    /\ downloaded = FALSE
    /\ enabled = TRUE
    /\ kept = TRUE
    /\ attempt \in {"none", "complete", "failed"}
    /\ pc = [d \in Dispatchers |-> "idle"]
    /\ sends = 0
    /\ unwantedSends = 0

Owner == <<downloaded, enabled, kept>>

Pick(d) ==
    /\ pc[d] = "idle"
    /\ Eligible
    /\ pc' = [pc EXCEPT ![d] = "picked"]
    /\ UNCHANGED <<downloaded, enabled, kept, attempt, sends, unwantedSends>>

Attempt(d) ==
    /\ pc[d] = "picked"
    /\ pc' = [pc EXCEPT ![d] = "attempted"]
    /\ IF (ReadInAttemptTurn /\ ~Eligible) \/ attempt = "live"
       THEN UNCHANGED <<attempt, sends, unwantedSends>>
       ELSE /\ attempt' = "live"
            /\ sends' = sends + 1
            /\ unwantedSends' = IF Eligible THEN unwantedSends ELSE unwantedSends + 1
    /\ UNCHANGED Owner

Record(d) ==
    /\ pc[d] = "attempted"
    /\ pc' = [pc EXCEPT ![d] = "idle"]
    /\ downloaded' = (downloaded \/ attempt = "live")
    /\ UNCHANGED <<enabled, kept, attempt, sends, unwantedSends>>

Queue ==
    /\ enabled /\ kept /\ downloaded
    /\ downloaded' = FALSE
    /\ UNCHANGED <<enabled, kept, attempt, pc, sends, unwantedSends>>

Disable ==
    /\ OwnerEdits /\ enabled /\ enabled' = FALSE
    /\ UNCHANGED <<downloaded, kept, attempt, pc, sends, unwantedSends>>

Enable ==
    /\ OwnerEdits /\ ~enabled /\ enabled' = TRUE
    /\ UNCHANGED <<downloaded, kept, attempt, pc, sends, unwantedSends>>

Drop ==
    /\ OwnerEdits /\ kept /\ kept' = FALSE
    /\ UNCHANGED <<downloaded, enabled, attempt, pc, sends, unwantedSends>>

Keep ==
    /\ OwnerEdits /\ ~kept /\ kept' = TRUE
    /\ UNCHANGED <<downloaded, enabled, attempt, pc, sends, unwantedSends>>

Complete ==
    /\ attempt = "live"
    /\ attempt' = "complete"
    /\ downloaded' = TRUE
    /\ UNCHANGED <<enabled, kept, pc, sends, unwantedSends>>

Refuse ==
    /\ attempt = "live"
    /\ attempt' = "failed"
    /\ UNCHANGED <<downloaded, enabled, kept, pc, sends, unwantedSends>>

Next ==
    \/ \E d \in Dispatchers : Pick(d) \/ Attempt(d) \/ Record(d)
    \/ Queue \/ Disable \/ Enable \/ Drop \/ Keep \/ Complete \/ Refuse

Bound == sends <= MaxSends

\* Every send went out while the row was still waiting for the downloader,
\* its card enabled and the row neither excluded nor filtered out: never one
\* the other dispatch had just sent (and the ledger completed), or one the
\* owner turned off after a dispatch read it.
SendsOnlyWhatIsWanted == unwantedSends = 0

\* Witnesses: a send happens, and a row the cloud refused is sent again.
NeverSent == sends = 0
NeverResent == sends <= 1
=============================================================================
