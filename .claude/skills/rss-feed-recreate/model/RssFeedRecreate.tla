---------------------------- MODULE RssFeedRecreate ----------------------------
(* One RSS feed's rssitem.last_status, its cards and their files while the
   user re-subscribes it ("recreate", WebUI ab-rss-recreate.vue -> POST
   /rss/subscribe) and the scheduled refresh runs, including an app restart
   at any point.

   feedLock is the feed's asyncio.Lock in concurrency/rss_lock.py
   (shared_rss_locks()). It lives in memory, so a restart frees it.

   Subscribe = services/collector.py SeasonCollectorService.subscribe:
     SubStart        shared_rss_locks().hold(rss_id): waits for the lock
     SubRefused      _replace_cards: the feed or its cards are no longer what
                     the page showed, or an unfinished operation holds one of
                     them (RecreateRefused, 409): nothing is written. With
                     qBittorrent that is a version swap past requested too
                     (held_answer, swap_in_flight), files kept or not
     SubReplaces     _replace_cards, one turn: the old cards go, the new
                     ones are inserted and, with "delete the files", what the
                     old ones downloaded is owed (download_removal.py
                     decide_removal); no status is written
     RemovalRuns     finish_removal right after that turn, a ledger or
                     rename tick, or the submit of the same torrent: the
                     files go, the debt is paid; a file no delete takes is
                     listed for the owner ("left"; KeepCurrent.tla)
     SwapStarts / SwapEnds  a version swap of an episode of these cards goes
                     past requested, and ends (services/version_swap.py)
     SubFinish       set_status("Success"), commit, release the lock
     SubFail         except -> _mark_rss ("Error"), release the lock; the
                     cards and torrent rows already stored stay, and a later
                     refresh sends what still waits
     FilesFirst      the code before (OneTurn = FALSE): the old files were
                     deleted, then a later turn replaced the cards, and was
                     refused when they had changed meanwhile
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
    RefreshRacesSubscribe,   \* FALSE: a refresh starts only while no
                             \* re-subscribe runs (chart scope only)
    OneTurn,                 \* the cards and what is owed for them change in
                             \* one turn; FALSE: the files went before it
    WaitsForSwap,            \* refused while a swap changes files of the
                             \* cards; FALSE: the code before
    SwapsInScope             \* FALSE: leave the swaps out (chart scope only)

VARIABLES status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts,
          cards, files, swap
vars == <<status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts,
          cards, files, swap>>
rowVars == <<cards, files, swap>>

Statuses == {"none", "Success", "Error", "Recreating"}

Init ==
    /\ status \in {"none", "Success", "Error"}
    /\ sub = "idle"
    /\ ref = "idle"
    /\ feedLock = "free"
    /\ lastSub = "none"
    /\ refreshedSinceSub = FALSE
    /\ restarts = 0
    /\ cards = "old"      \* the cards the feed has: the old ones or the new
    /\ files = "there"    \* the old cards' files: there, owed, gone or left
    /\ swap = "idle"

SubStart ==
    /\ sub = "idle" /\ feedLock = "free"
    /\ sub' = "inTx"
    /\ feedLock' = "sub"
    /\ lastSub' = "none"
    /\ refreshedSinceSub' = FALSE
    /\ UNCHANGED <<status, ref, restarts>> /\ UNCHANGED rowVars

SubRefused ==
    /\ sub = "inTx"
    /\ sub' = "idle"
    /\ feedLock' = "free"
    /\ UNCHANGED <<status, ref, lastSub, refreshedSinceSub, restarts>> /\ UNCHANGED rowVars

FilesFirst ==
    /\ ~OneTurn /\ sub = "inTx" /\ files = "there"
    /\ files' = "gone"
    /\ UNCHANGED <<status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts, cards, swap>>

SubReplaces ==
    /\ sub = "inTx"
    /\ WaitsForSwap => swap = "idle"
    /\ sub' = "working"
    /\ cards' = "new"
    /\ files' = IF OneTurn /\ files = "there" THEN "owed" ELSE files
    /\ UNCHANGED <<status, ref, feedLock, lastSub, refreshedSinceSub, restarts, swap>>

RemovalRuns ==
    /\ files = "owed"
    /\ files' \in {"gone", "left"}
    /\ UNCHANGED <<status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts, cards, swap>>

SwapStarts ==
    /\ SwapsInScope /\ swap = "idle" /\ cards = "old" /\ files = "there"
    /\ swap' = "running"
    /\ UNCHANGED <<status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts, cards, files>>

SwapEnds ==
    /\ swap = "running"
    /\ swap' = "idle"
    /\ UNCHANGED <<status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts, cards, files>>

SubFinish ==
    /\ sub = "working"
    /\ sub' = "idle"
    /\ feedLock' = "free"
    /\ status' = "Success"
    /\ lastSub' = "ok"
    /\ UNCHANGED <<ref, refreshedSinceSub, restarts>> /\ UNCHANGED rowVars

SubFail ==
    /\ sub \in {"inTx", "working"}
    /\ sub' = "idle"
    /\ feedLock' = "free"
    /\ status' = "Error"
    /\ lastSub' = "failed"
    /\ UNCHANGED <<ref, refreshedSinceSub, restarts>> /\ UNCHANGED rowVars

RefreshListsFeeds ==
    /\ ref = "idle"
    /\ RefreshRacesSubscribe \/ sub = "idle"
    /\ ref' = "listed"
    /\ UNCHANGED <<status, sub, feedLock, lastSub, refreshedSinceSub, restarts>> /\ UNCHANGED rowVars

RefreshFetchFails ==
    /\ ref = "listed"
    /\ ref' = "idle"
    /\ status' = "Error"
    /\ refreshedSinceSub' = TRUE
    /\ UNCHANGED <<sub, feedLock, lastSub, restarts>> /\ UNCHANGED rowVars

RefreshLocks ==
    /\ ref = "listed"
    /\ IF feedLock = "free"
       THEN ref' = "processing" /\ feedLock' = "ref"
       ELSE ref' = "idle" /\ UNCHANGED feedLock
    /\ UNCHANGED <<status, sub, lastSub, refreshedSinceSub, restarts>> /\ UNCHANGED rowVars

RefreshPipelineDone ==
    /\ ref = "processing"
    /\ ref' = "writing"
    /\ feedLock' = "free"
    /\ UNCHANGED <<status, sub, lastSub, refreshedSinceSub, restarts>> /\ UNCHANGED rowVars

RefreshDone ==
    /\ ref = "writing"
    /\ ref' = "idle"
    /\ status' = "Success"
    /\ refreshedSinceSub' = TRUE
    /\ UNCHANGED <<sub, feedLock, lastSub, restarts>> /\ UNCHANGED rowVars

Restart ==
    /\ sub' = "idle"
    /\ ref' = "idle"
    /\ feedLock' = "free"
    /\ restarts' = restarts + 1
    /\ UNCHANGED <<status, lastSub, refreshedSinceSub>> /\ UNCHANGED rowVars

Next ==
    \/ SubStart \/ SubRefused \/ FilesFirst \/ SubReplaces \/ RemovalRuns
    \/ SubFinish \/ SubFail
    \/ RefreshListsFeeds \/ RefreshFetchFails \/ RefreshLocks
    \/ RefreshPipelineDone \/ RefreshDone
    \/ SwapStarts \/ SwapEnds
    \/ Restart

Bound == restarts <= 1

TypeOK ==
    /\ status \in Statuses
    /\ sub \in {"idle", "inTx", "working"}
    /\ ref \in {"idle", "listed", "processing", "writing"}
    /\ feedLock \in {"free", "sub", "ref"}
    /\ cards \in {"old", "new"}
    /\ files \in {"there", "owed", "gone", "left"}
    /\ swap \in {"idle", "running"}

(* Rules *)

\* When no re-subscribe is running, nothing marks the feed as being
\* recreated (no stored status, no held lock), so the refresh does not
\* skip it.
FeedNotStuck == sub = "idle" => (status # "Recreating" /\ feedLock # "sub")

\* The refresh adds no torrents to a feed while it is being recreated.
RefreshWaitsForRecreate == ~(ref = "processing" /\ sub # "idle")

\* A card whose files were deleted is never left in the list as if it still
\* had them.
OldCardKeepsItsFiles == cards = "old" => files = "there"

\* Once the old cards are gone, their files are gone or on their way out.
NoFileForgotten == cards = "new" => files # "there"

\* A swap that has the old file removed and the new one not named yet never
\* loses its cards and episodes: nothing would name the new file any more.
SwapKeepsItsCards == swap = "running" => cards = "old"

\* Witness: a removal outlives the request and the app that decided it.
NeverOwedAfterRestart == ~(files = "owed" /\ restarts = 1 /\ sub = "idle")

\* After a re-subscribe fails, the feed shows Error until a later refresh.
FailedRecreateShowsError ==
    (sub = "idle" /\ lastSub = "failed" /\ ~refreshedSinceSub) => status = "Error"

=============================================================================
