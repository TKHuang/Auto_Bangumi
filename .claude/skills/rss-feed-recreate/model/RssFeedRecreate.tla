---------------------------- MODULE RssFeedRecreate ----------------------------
(* One RSS feed's rssitem.last_status while the user re-subscribes it
   ("recreate", WebUI ab-rss-recreate.vue -> POST /rss/subscribe) and the
   scheduled refresh runs, including an app restart at any point.

   feedLock is the feed's asyncio.Lock in concurrency/rss_lock.py
   (shared_rss_locks()). It lives in memory, so a restart frees it.

   Subscribe = services/collector.py SeasonCollectorService.subscribe:
     SubStart        shared_rss_locks().hold(rss_id): waits for the lock
     SubCommitRows   commit: the new bangumi rows (no status is written)
     SubFinish       set_status("Success"), commit, release the lock
     SubFail         except -> undo_submitted, _mark_rss_error ("Error"),
                     release the lock
   Refresh = scheduler/jobs/rss_refresh.py run_refresh_once:
     RefreshListsFeeds  get_enabled(), copied to _Feed (id, name, url)
     RefreshFetchFails  fetch error: update_status("Error"), commit
     RefreshLocks       RssPipeline.run_for_feed try_acquire: held -> skip
                        (skipped_locked, no status write), else process
     RefreshPipelineDone  run_for_feed adds torrents, commits, releases
     RefreshDone        update_status("Success"), commit
   Restart: the process stops; an uncommitted transaction rolls back and the
   lock is gone. Migration 0013 cleared any "Recreating" an older version
   stored, so no state starts with it. *)
EXTENDS Naturals

CONSTANTS
    RefreshRacesSubscribe    \* FALSE: a refresh starts only while no
                             \* re-subscribe runs (chart scope only)

VARIABLES status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts
vars == <<status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts>>

Statuses == {"none", "Success", "Error", "Recreating"}

Init ==
    /\ status \in {"none", "Success", "Error"}
    /\ sub = "idle"
    /\ ref = "idle"
    /\ feedLock = "free"
    /\ lastSub = "none"
    /\ refreshedSinceSub = FALSE
    /\ restarts = 0

SubStart ==
    /\ sub = "idle" /\ feedLock = "free"
    /\ sub' = "inTx"
    /\ feedLock' = "sub"
    /\ lastSub' = "none"
    /\ refreshedSinceSub' = FALSE
    /\ UNCHANGED <<status, ref, restarts>>

SubCommitRows ==
    /\ sub = "inTx"
    /\ sub' = "working"
    /\ UNCHANGED <<status, ref, feedLock, lastSub, refreshedSinceSub, restarts>>

SubFinish ==
    /\ sub = "working"
    /\ sub' = "idle"
    /\ feedLock' = "free"
    /\ status' = "Success"
    /\ lastSub' = "ok"
    /\ UNCHANGED <<ref, refreshedSinceSub, restarts>>

SubFail ==
    /\ sub \in {"inTx", "working"}
    /\ sub' = "idle"
    /\ feedLock' = "free"
    /\ status' = "Error"
    /\ lastSub' = "failed"
    /\ UNCHANGED <<ref, refreshedSinceSub, restarts>>

RefreshListsFeeds ==
    /\ ref = "idle"
    /\ RefreshRacesSubscribe \/ sub = "idle"
    /\ ref' = "listed"
    /\ UNCHANGED <<status, sub, feedLock, lastSub, refreshedSinceSub, restarts>>

RefreshFetchFails ==
    /\ ref = "listed"
    /\ ref' = "idle"
    /\ status' = "Error"
    /\ refreshedSinceSub' = TRUE
    /\ UNCHANGED <<sub, feedLock, lastSub, restarts>>

RefreshLocks ==
    /\ ref = "listed"
    /\ IF feedLock = "free"
       THEN ref' = "processing" /\ feedLock' = "ref"
       ELSE ref' = "idle" /\ UNCHANGED feedLock
    /\ UNCHANGED <<status, sub, lastSub, refreshedSinceSub, restarts>>

RefreshPipelineDone ==
    /\ ref = "processing"
    /\ ref' = "writing"
    /\ feedLock' = "free"
    /\ UNCHANGED <<status, sub, lastSub, refreshedSinceSub, restarts>>

RefreshDone ==
    /\ ref = "writing"
    /\ ref' = "idle"
    /\ status' = "Success"
    /\ refreshedSinceSub' = TRUE
    /\ UNCHANGED <<sub, feedLock, lastSub, restarts>>

Restart ==
    /\ sub' = "idle"
    /\ ref' = "idle"
    /\ feedLock' = "free"
    /\ restarts' = restarts + 1
    /\ UNCHANGED <<status, lastSub, refreshedSinceSub>>

Next ==
    \/ SubStart \/ SubCommitRows \/ SubFinish \/ SubFail
    \/ RefreshListsFeeds \/ RefreshFetchFails \/ RefreshLocks
    \/ RefreshPipelineDone \/ RefreshDone
    \/ Restart

Bound == restarts <= 1

TypeOK ==
    /\ status \in Statuses
    /\ sub \in {"idle", "inTx", "working"}
    /\ ref \in {"idle", "listed", "processing", "writing"}
    /\ feedLock \in {"free", "sub", "ref"}

(* Rules *)

\* When no re-subscribe is running, nothing marks the feed as being
\* recreated (no stored status, no held lock), so the refresh does not
\* skip it.
FeedNotStuck == sub = "idle" => (status # "Recreating" /\ feedLock # "sub")

\* The refresh adds no torrents to a feed while it is being recreated.
RefreshWaitsForRecreate == ~(ref = "processing" /\ sub # "idle")

\* After a re-subscribe fails, the feed shows Error until a later refresh.
FailedRecreateShowsError ==
    (sub = "idle" /\ lastSub = "failed" /\ ~refreshedSinceSub) => status = "Error"

=============================================================================
