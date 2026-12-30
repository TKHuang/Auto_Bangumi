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
                     ones are inserted, each owing the first read of its own
                     feed (Bangumi.read_owed, OwesFirstRead) and, with "delete
                     the files", what the old ones downloaded is owed
                     (download_removal.py decide_removal); no status is
                     written
     RemovalRuns     finish_removal right after that turn, a ledger or
                     rename tick, or the submit of the same torrent: the
                     files go, the debt is paid; a file no delete takes is
                     listed for the owner ("left"; KeepCurrent.tla)
     SwapStarts / SwapEnds  a version swap of an episode of these cards goes
                     past requested, and ends (services/version_swap.py)
     SubReads        RSSEngine.first_read: the new cards' feed was read; the
                     turn that stores what it lists pays the read
     SubReadFails    it gave no answer (FeedUnread, a timeout), or a page that
                     is no feed (network/request_contents.py get_torrents,
                     OnlyAFeedAnswers): the read stays owed
     PageReadsAsEmpty  the code before: a page that is well-formed XML and no
                     feed, as a site shows while it is down, read as a feed
                     that lists nothing
     SubFinish       _mark_rss, release the lock; the answer says the show is
                     subscribed. "Success", or "Error" with READ_OWED as its
                     reason ("Unread" here) while a read is owed
     SubFail         an error of the turn: _mark_rss ("Error"), release the
                     lock; nothing was replaced. Before (OwesFirstRead =
                     FALSE) a feed that could not be read ended here too, its
                     cards already replaced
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
     RefreshTakesOwed   _finish_first_reads, whether the feed is enabled or
                        not: try_acquire of the feed lock (held -> skip) for
                        a card that owes its first read
     RefreshPays        its feed was read: the turn that stores what it lists
                        pays the read and clears an "Unread" status
                        (first_reads_paid)
     RefreshStillUnread it was not: the read stays owed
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
    SwapsInScope,            \* FALSE: leave the swaps out (chart scope only)
    OwesFirstRead,           \* a new card owes the first read of its feed
                             \* until it was read; FALSE: only the request knew
    OnlyAFeedAnswers         \* a page that is no feed pays no read

VARIABLES status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts,
          cards, files, swap, owes, read, replaced
vars == <<status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts,
          cards, files, swap, owes, read, replaced>>
readVars == <<owes, read, replaced>>
rowVars == <<cards, files, swap, readVars>>

Statuses == {"none", "Success", "Error", "Unread", "Recreating"}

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
    /\ owes = FALSE       \* a card of the feed owes its first read
    /\ read = TRUE        \* the feed of the cards it has was ever read
    /\ replaced = FALSE   \* the last re-subscribe replaced the cards

SubStart ==
    /\ sub = "idle" /\ feedLock = "free"
    /\ sub' = "inTx"
    /\ feedLock' = "sub"
    /\ lastSub' = "none"
    /\ refreshedSinceSub' = FALSE
    /\ replaced' = FALSE
    /\ UNCHANGED <<status, ref, restarts, cards, files, swap, owes, read>>

SubRefused ==
    /\ sub = "inTx"
    /\ sub' = "idle"
    /\ feedLock' = "free"
    /\ UNCHANGED <<status, ref, lastSub, refreshedSinceSub, restarts>> /\ UNCHANGED rowVars

FilesFirst ==
    /\ ~OneTurn /\ sub = "inTx" /\ files = "there"
    /\ files' = "gone"
    /\ UNCHANGED <<status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts, cards, swap>>
    /\ UNCHANGED readVars

SubReplaces ==
    /\ sub = "inTx"
    /\ WaitsForSwap => swap = "idle"
    /\ sub' = "working"
    /\ cards' = "new"
    /\ files' = IF OneTurn /\ files = "there" THEN "owed" ELSE files
    /\ owes' = OwesFirstRead /\ read' = FALSE /\ replaced' = TRUE
    /\ UNCHANGED <<status, ref, feedLock, lastSub, refreshedSinceSub, restarts, swap>>

RemovalRuns ==
    /\ files = "owed"
    /\ files' \in {"gone", "left"}
    /\ UNCHANGED <<status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts, cards, swap>>
    /\ UNCHANGED readVars

SwapStarts ==
    /\ SwapsInScope /\ swap = "idle" /\ cards = "old" /\ files = "there"
    /\ swap' = "running"
    /\ UNCHANGED <<status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts, cards, files>>
    /\ UNCHANGED readVars

SwapEnds ==
    /\ swap = "running"
    /\ swap' = "idle"
    /\ UNCHANGED <<status, sub, ref, feedLock, lastSub, refreshedSinceSub, restarts, cards, files>>
    /\ UNCHANGED readVars

SubReads ==
    /\ sub = "working"
    /\ sub' = "told"
    /\ owes' = FALSE /\ read' = TRUE
    /\ status' = IF status = "Unread" THEN "Success" ELSE status
    /\ UNCHANGED <<ref, feedLock, lastSub, refreshedSinceSub, restarts, cards, files, swap, replaced>>

SubReadFails ==
    /\ OwesFirstRead /\ sub = "working"
    /\ sub' = "told"
    /\ UNCHANGED <<status, ref, feedLock, lastSub, refreshedSinceSub, restarts>> /\ UNCHANGED rowVars

PageReadsAsEmpty ==
    /\ ~OnlyAFeedAnswers
    /\ \/ sub = "working" /\ sub' = "told" /\ UNCHANGED <<ref, feedLock>>
       \/ ref = "reading" /\ ref' = "idle" /\ feedLock' = "free" /\ UNCHANGED sub
    /\ owes' = FALSE
    /\ status' = IF status = "Unread" THEN "Success" ELSE status
    /\ UNCHANGED <<lastSub, refreshedSinceSub, restarts, cards, files, swap, read, replaced>>

SubFinish ==
    /\ sub = "told"
    /\ sub' = "idle"
    /\ feedLock' = "free"
    /\ status' = IF owes THEN "Unread" ELSE "Success"
    /\ lastSub' = "ok"
    /\ UNCHANGED <<ref, refreshedSinceSub, restarts>> /\ UNCHANGED rowVars

SubFail ==
    /\ sub = "inTx" \/ (~OwesFirstRead /\ sub = "working")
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

RefreshTakesOwed ==
    /\ ref = "idle" /\ owes /\ feedLock = "free"
    /\ RefreshRacesSubscribe \/ sub = "idle"
    /\ ref' = "reading"
    /\ feedLock' = "ref"
    /\ UNCHANGED <<status, sub, lastSub, refreshedSinceSub, restarts>> /\ UNCHANGED rowVars

RefreshPays ==
    /\ ref = "reading"
    /\ ref' = "idle"
    /\ feedLock' = "free"
    /\ owes' = FALSE /\ read' = TRUE
    /\ status' = IF status = "Unread" THEN "Success" ELSE status
    /\ UNCHANGED <<sub, lastSub, refreshedSinceSub, restarts, cards, files, swap, replaced>>

RefreshStillUnread ==
    /\ ref = "reading"
    /\ ref' = "idle"
    /\ feedLock' = "free"
    /\ UNCHANGED <<status, sub, lastSub, refreshedSinceSub, restarts>> /\ UNCHANGED rowVars

Restart ==
    /\ sub' = "idle"
    /\ ref' = "idle"
    /\ feedLock' = "free"
    /\ restarts' = restarts + 1
    /\ UNCHANGED <<status, lastSub, refreshedSinceSub>> /\ UNCHANGED rowVars

Next ==
    \/ SubStart \/ SubRefused \/ FilesFirst \/ SubReplaces \/ RemovalRuns
    \/ SubReads \/ SubReadFails \/ SubFinish \/ SubFail
    \/ RefreshListsFeeds \/ RefreshFetchFails \/ RefreshLocks
    \/ RefreshPipelineDone \/ RefreshDone
    \/ SwapStarts \/ SwapEnds
    \/ RefreshTakesOwed \/ RefreshPays \/ RefreshStillUnread \/ PageReadsAsEmpty
    \/ Restart

Bound == restarts <= 1

TypeOK ==
    /\ status \in Statuses
    /\ sub \in {"idle", "inTx", "working", "told"}
    /\ ref \in {"idle", "listed", "processing", "writing", "reading"}
    /\ feedLock \in {"free", "sub", "ref"}
    /\ cards \in {"old", "new"}
    /\ files \in {"there", "owed", "gone", "left"}
    /\ swap \in {"idle", "running"}
    /\ owes \in BOOLEAN /\ read \in BOOLEAN /\ replaced \in BOOLEAN

(* Rules *)

\* When no re-subscribe is running, nothing marks the feed as being
\* recreated (no stored status, no held lock), so the refresh does not
\* skip it.
FeedNotStuck == sub = "idle" => (status # "Recreating" /\ feedLock # "sub")

\* The refresh adds no torrents to a feed while it is being recreated.
RefreshWaitsForRecreate == ~(ref \in {"processing", "reading"} /\ sub # "idle")

\* A card whose own feed was never read is known to owe that read, so the
\* refresh gets its episodes whatever stopped the re-subscribe.
FirstReadNotForgotten == sub = "idle" => read \/ owes

\* A feed says it could not be read only while a card still owes that read.
UnreadOnlyWhileOwed == sub = "idle" /\ status = "Unread" => owes

\* A re-subscribe that answers failure replaced nothing.
FailedMeansUnchanged == sub = "idle" /\ lastSub = "failed" => ~replaced

\* A card whose files were deleted is never left in the list as if it still
\* had them.
OldCardKeepsItsFiles == cards = "old" => files = "there"

\* Once the old cards are gone, their files are gone or on their way out.
NoFileForgotten == cards = "new" => files # "there"

\* A swap that has the old file removed and the new one not named yet never
\* loses its cards and episodes: nothing would name the new file any more.
SwapKeepsItsCards == swap = "running" => cards = "old"

\* Witness: a refresh pays a read the app that owed it was stopped in.
NeverPaidAfterRestart == ~(ref = "reading" /\ restarts = 1)

\* Witness: a removal outlives the request and the app that decided it.
NeverOwedAfterRestart == ~(files = "owed" /\ restarts = 1 /\ sub = "idle")

\* After a re-subscribe fails, the feed shows Error until a later refresh.
FailedRecreateShowsError ==
    (sub = "idle" /\ lastSub = "failed" /\ ~refreshedSinceSub) => status = "Error"

=============================================================================
