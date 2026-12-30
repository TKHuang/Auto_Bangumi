---------------------------- MODULE MikanResolution ----------------------------
(* One torrent (one info_hash) from an RSS feed on its way to a Torrent row:
   the Mikan episode-page cache (mikan_episode_ref.parse_status), the
   pending_torrent_enrichment queue, and the bangumi it binds to.

   Two processes resolve it; they interleave between the feed's lock turns:
     pipe  = services/pipeline/rss_pipeline.py RssPipeline._process_item
             (each refresh that sees the item; rss lock per feed)
     drain = services/pending_resolve.py resolve_pending_row (rss lock per row),
             run for every queued row by scheduler/jobs/enrichment_retry.py
             drain_pending and for one by the page's Retry
             (api/v1/pending_resolution.py retry_pending); the lock keeps
             the two apart, so one process stands for both
   Resolve   = mikan/resolver.py MikanResolver.resolve: a cached "ok" or
               "non_mikan" answers without a fetch; "failed" or no row fetches;
               a fetch error caches "failed", a page that is not a Mikan
               episode page caches "non_mikan".
   Unresolved: pipe drops a globally filtered item, else enqueue (insert or
               ignore); drain mark_attempted.
   Finalize  = rss_pipeline.py finalize_resolved_item: a new bangumi (pending
               review when the item is globally filtered; drain items never
               are); an existing bangumi whose filter excludes the item adds no
               row; else create_or_ignore the Torrent row. Every one of these
               outcomes then removes the queue row, the only automatic removal.
   ManualResolve = api/v1/pending_resolution.py resolve_pending: creates the
               bangumi from a pasted Mikan URL and removes the queue row. *)
EXTENDS Naturals

CONSTANTS NonMikanAnswersFromCache   \* resolver.py:54 returns None, no fetch

VARIABLES pageIsMikan, globallyFiltered, cache, queued, torrentRow,
          bangumi, bangumiExcludes, pipe, drain, refetchedNonMikan
vars == <<pageIsMikan, globallyFiltered, cache, queued, torrentRow,
          bangumi, bangumiExcludes, pipe, drain, refetchedNonMikan>>

Init ==
    /\ pageIsMikan \in BOOLEAN
    /\ globallyFiltered \in BOOLEAN
    /\ cache = "absent"
    /\ queued = FALSE
    /\ torrentRow = FALSE
    /\ bangumi \in BOOLEAN            \* the show and fansub group already saved
    /\ bangumiExcludes \in BOOLEAN    \* that bangumi's own filter rejects it
    /\ pipe = "idle" /\ drain = "idle"
    /\ refetchedNonMikan = FALSE

Others(p) == IF p = "pipe" THEN <<drain>> ELSE <<pipe>>
SetPc(p, v) == IF p = "pipe" THEN pipe' = v /\ UNCHANGED drain
                             ELSE drain' = v /\ UNCHANGED pipe
Pc(p) == IF p = "pipe" THEN pipe ELSE drain
ItemFiltered(p) == p = "pipe" /\ globallyFiltered

\* Both take the feed's lock (concurrency/rss_lock.py shared_rss_locks()) with
\* try_acquire and skip when it is held: RssPipeline.run_for_feed for the
\* whole feed, resolve_pending_row per row through its commit.
RefreshSeesItem ==
    /\ pipe = "idle" /\ drain = "idle"
    /\ pipe' = "resolving"
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, cache, queued, torrentRow,
                   bangumi, bangumiExcludes, drain, refetchedNonMikan>>

DrainPicksRow ==
    /\ drain = "idle" /\ queued /\ pipe = "idle"
    /\ drain' = "resolving"
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, cache, queued, torrentRow,
                   bangumi, bangumiExcludes, pipe, refetchedNonMikan>>

Resolve(p) ==
    /\ Pc(p) = "resolving"
    /\ IF cache = "ok"
       THEN SetPc(p, "finalizing") /\ UNCHANGED <<cache, refetchedNonMikan>>
       ELSE IF cache = "non_mikan" /\ NonMikanAnswersFromCache
       THEN SetPc(p, "unresolved") /\ UNCHANGED <<cache, refetchedNonMikan>>
       ELSE /\ refetchedNonMikan' = (refetchedNonMikan \/ cache = "non_mikan")
            /\ \E reachable \in BOOLEAN :
                 IF ~reachable
                 THEN cache' = "failed" /\ SetPc(p, "unresolved")
                 ELSE IF ~pageIsMikan
                 THEN cache' = "non_mikan" /\ SetPc(p, "unresolved")
                 ELSE cache' = "ok" /\ SetPc(p, "finalizing")
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, queued, torrentRow,
                   bangumi, bangumiExcludes>>

Unresolved(p) ==
    /\ Pc(p) = "unresolved"
    /\ queued' = IF p = "pipe" /\ ~globallyFiltered THEN TRUE ELSE queued
    /\ SetPc(p, "idle")
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, cache, torrentRow,
                   bangumi, bangumiExcludes, refetchedNonMikan>>

Finalize(p) ==
    /\ Pc(p) = "finalizing"
    /\ IF ~bangumi
       THEN /\ bangumi' = TRUE
            /\ bangumiExcludes' = ItemFiltered(p)
            /\ torrentRow' = TRUE
       ELSE IF bangumiExcludes
       THEN UNCHANGED <<bangumi, bangumiExcludes, torrentRow>>
       ELSE /\ torrentRow' = TRUE
            /\ UNCHANGED <<bangumi, bangumiExcludes>>
    \* finalize_resolved_item removes the queue row after every outcome
    \* _persist_resolved_item decides.
    /\ queued' = FALSE
    /\ SetPc(p, "idle")
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, cache, refetchedNonMikan>>

ManualResolve ==
    /\ queued
    /\ queued' = FALSE
    /\ bangumi' = TRUE
    /\ bangumiExcludes' = IF bangumi THEN bangumiExcludes ELSE FALSE
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, cache, torrentRow, pipe, drain,
                   refetchedNonMikan>>

Next ==
    \/ RefreshSeesItem \/ DrainPicksRow
    \/ \E p \in {"pipe", "drain"} : Resolve(p) \/ Unresolved(p) \/ Finalize(p)
    \/ ManualResolve

TypeOK ==
    /\ cache \in {"absent", "failed", "ok", "non_mikan"}
    /\ pipe \in {"idle", "resolving", "unresolved", "finalizing"}
    /\ drain \in {"idle", "resolving", "unresolved", "finalizing"}

(* Rules *)

\* A torrent Mikan has resolved leaves the pending queue (the Dashboard
\* "pending" count and the pending-resolution page) once nothing is working
\* on it.
ResolvedLeavesQueue ==
    (pipe = "idle" /\ drain = "idle" /\ cache = "ok") => ~queued

\* A page found not to be a Mikan episode page is never fetched again.
NonMikanNeverRefetched == ~refetchedNonMikan

=============================================================================
