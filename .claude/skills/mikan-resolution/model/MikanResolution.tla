---------------------------- MODULE MikanResolution ----------------------------
(* One torrent (one info_hash) from an RSS feed on its way to a Torrent row:
   the Mikan episode-page cache (mikan_episode_ref.parse_status), the
   pending_torrent_enrichment queue, the card (bangumi) it goes to, and what
   the owner is told became of it.

   Two processes ask Mikan for its show:
     pipe  = services/pipeline/rss_pipeline.py RssPipeline._process_item
             (each refresh that sees the item; rss lock per feed)
     drain = services/pending_resolve.py resolve_pending_row (rss lock per row),
             run for every queued row by scheduler/jobs/enrichment_retry.py
             drain_pending and for one by the page's Retry
             (api/v1/pending_resolution.py retry_pending); the lock keeps
             the two apart, so one process stands for both
   The owner does not take the feed's lock, so every owner step may fall
   between any two steps of either.

   Resolve   = mikan/resolver.py MikanResolver.resolve: a cached "ok",
               "owner" or "non_mikan" answers without a fetch; "failed" or no
               row fetches.
   Answered  = its cache write (repositories/mikan_ref.py upsert): a fetch
               error caches "failed", a page that is not a Mikan episode page
               "non_mikan"; a row the owner named meanwhile stays.
   Turn      = the queue turn that decides. pipe takes the show the owner
               named over what Mikan answered; drain finds the row gone and
               changes nothing. No show: pipe drops a globally filtered item
               or enqueues, drain counts the attempt. Else finalize_resolved_item:
               the show's card, a new one (pending review when the global
               filter matches the name: feed_item, one builder for both), or
               none while its rule is disabled; then store_in_card, which
               the card's filter does not stop for a release the owner picked
               (torrent.picked; a pick of a release not stored yet is a hidden
               row that store_in_card fills). Every
               outcome removes the queue row, the only automatic removal.
   ManualResolve = resolve_with_mikan_url: the owner names the show. Its card
               is there, comes back on, or is made (never pending review); the
               torrent goes through the same store_in_card; the cache keeps the
               show as "owner"; the queue row goes. One turn.
   The other owner steps change the card between turns. *)
EXTENDS Naturals

CONSTANTS
    NonMikanAnswersFromCache,  \* resolver.py: "non_mikan" returns None, no fetch
    OwnersShowIsKept,          \* "owner" in the cache; FALSE: a resolve left the cache as it was
    AnswerReadsTheCard,        \* store_in_card; FALSE: a row "stored" whoever holds it
    PickBeatsFilter            \* a picked release passes the card's filter; FALSE:
                               \* the code before, where no row kept the pick

VARIABLES pageIsMikan, globallyFiltered, cache, queued, card, excludes, row,
          named, pipe, drain, refetchedNonMikan, said, sends
vars == <<pageIsMikan, globallyFiltered, cache, queued, card, excludes, row,
          named, pipe, drain, refetchedNonMikan, said, sends>>
torrentVars == <<card, excludes, row, said, sends>>

Outcomes == {"stored", "held", "filtered", "disabled", "deselected"}

Init ==
    /\ pageIsMikan \in BOOLEAN
    /\ globallyFiltered \in BOOLEAN
    /\ cache = "absent"
    /\ queued = FALSE
    \* The card of the show and subgroup Mikan names: none yet, on, waiting for
    \* review, or disabled (deleted, or not active).
    /\ card \in {"none", "on", "review", "disabled"}
    /\ excludes \in BOOLEAN           \* that card's own filter rejects the name
    \* That card's row of this torrent; "excluded": the owner left it out;
    \* "picked": the owner asked for it.
    /\ row \in {"none", "waiting", "excluded", "picked"}
    /\ card = "none" => (row = "none" /\ ~excludes)
    /\ named = FALSE                  \* history: the owner named the show
    /\ pipe = "idle" /\ drain = "idle"
    /\ refetchedNonMikan = FALSE
    /\ said = "nothing" /\ sends = FALSE

SetPc(p, v) == IF p = "pipe" THEN pipe' = v /\ UNCHANGED drain
                             ELSE drain' = v /\ UNCHANGED pipe
Pc(p) == IF p = "pipe" THEN pipe ELSE drain

Rejects(x, r) == x /\ ~(PickBeatsFilter /\ r = "picked")

\* repositories/torrent.py get_sendable: what the next refresh sends.
Sendable(c, x, r) == c = "on" /\ r \in {"waiting", "picked"} /\ ~Rejects(x, r)

\* Both take the feed's lock (concurrency/rss_lock.py shared_rss_locks()) with
\* try_acquire and skip when it is held: RssPipeline.run_for_feed for the
\* whole feed, resolve_pending_row per row through its commit.
RefreshSeesItem ==
    /\ pipe = "idle" /\ drain = "idle"
    /\ pipe' = "resolving"
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, cache, queued, named, drain,
                   refetchedNonMikan, torrentVars>>

DrainPicksRow ==
    /\ drain = "idle" /\ queued /\ pipe = "idle"
    /\ drain' = "resolving"
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, cache, queued, named, pipe,
                   refetchedNonMikan, torrentVars>>

Resolve(p) ==
    /\ Pc(p) = "resolving"
    /\ IF cache \in {"ok", "owner"}
       THEN SetPc(p, "show") /\ UNCHANGED refetchedNonMikan
       ELSE IF cache = "non_mikan" /\ NonMikanAnswersFromCache
       THEN SetPc(p, "no_show") /\ UNCHANGED refetchedNonMikan
       ELSE /\ refetchedNonMikan' = (refetchedNonMikan \/ cache = "non_mikan")
            /\ SetPc(p, "fetching")
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, cache, queued, named, torrentVars>>

Answered(p) ==
    /\ Pc(p) = "fetching"
    /\ \E answer \in {"failed", IF pageIsMikan THEN "ok" ELSE "non_mikan"} :
         /\ cache' = IF cache = "owner" THEN cache ELSE answer
         /\ SetPc(p, IF answer = "ok" THEN "show" ELSE "no_show")
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, queued, named, refetchedNonMikan,
                   torrentVars>>

\* store_in_card(c, x, r): the outcome, and the row after it.
Outcome(c, x, r) ==
    IF ~AnswerReadsTheCard
    THEN IF c = "disabled" \/ (x /\ c # "review") THEN "filtered" ELSE "stored"
    ELSE IF c = "disabled" THEN "disabled"
    ELSE IF r = "excluded" THEN "deselected"
    ELSE IF c = "review" THEN "held"
    ELSE IF Rejects(x, r) THEN "filtered" ELSE "stored"

RowAfter(c, x, r) ==
    IF r = "none" /\ (c = "review" \/ (c = "on" /\ ~x)) THEN "waiting" ELSE r

Store(c, x) ==
    /\ card' = c
    /\ excludes' = x
    /\ row' = RowAfter(c, x, row)
    /\ said' = Outcome(c, x, row)
    /\ sends' = Sendable(c, x, row')

Turn(p) ==
    /\ Pc(p) \in {"show", "no_show"}
    /\ SetPc(p, "idle")
    /\ IF p = "drain" /\ ~queued
       THEN UNCHANGED <<queued, torrentVars>>
       ELSE IF Pc(p) = "no_show" /\ ~(p = "pipe" /\ cache = "owner")
       THEN /\ queued' = (queued \/ (p = "pipe" /\ ~globallyFiltered))
            /\ UNCHANGED torrentVars
       ELSE /\ queued' = FALSE
            /\ IF card = "none"
               THEN Store(IF globallyFiltered THEN "review" ELSE "on", globallyFiltered)
               ELSE Store(card, excludes)
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, cache, named, refetchedNonMikan>>

ManualResolve ==
    /\ queued
    /\ queued' = FALSE
    /\ named' = TRUE
    /\ cache' = IF OwnersShowIsKept THEN "owner" ELSE cache
    /\ IF card = "none"
       THEN Store("on", globallyFiltered)
       ELSE Store(IF card = "disabled" THEN "on" ELSE card, excludes)
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, pipe, drain, refetchedNonMikan>>

\* The owner changes the card meanwhile: disable, enable, activate after a
\* review (with or without this torrent), a new filter.
OwnerChangesCard ==
    /\ card # "none"
    /\ \/ card' = "disabled" /\ UNCHANGED <<excludes, row>>
       \/ card = "disabled" /\ card' = "on" /\ UNCHANGED <<excludes, row>>
       \/ /\ card = "review" /\ card' = "on" /\ UNCHANGED excludes
          /\ row' \in {row, "excluded", "picked"}
       \/ card = "on" /\ row = "waiting" /\ row' = "picked" /\ UNCHANGED <<card, excludes>>
       \/ excludes' = ~excludes /\ UNCHANGED <<card, row>>
    /\ said' = "nothing" /\ sends' = FALSE
    /\ UNCHANGED <<pageIsMikan, globallyFiltered, cache, queued, named, pipe, drain,
                   refetchedNonMikan>>

Next ==
    \/ RefreshSeesItem \/ DrainPicksRow
    \/ \E p \in {"pipe", "drain"} : Resolve(p) \/ Answered(p) \/ Turn(p)
    \/ ManualResolve
    \/ OwnerChangesCard

TypeOK ==
    /\ cache \in {"absent", "failed", "ok", "non_mikan", "owner"}
    /\ card \in {"none", "on", "review", "disabled"}
    /\ row \in {"none", "waiting", "excluded", "picked"}
    /\ {pipe, drain} \subseteq {"idle", "resolving", "fetching", "show", "no_show"}
    /\ said \in Outcomes \cup {"nothing"}

(* Rules *)

\* A torrent whose show is known, from Mikan or from the owner, leaves the
\* pending queue (the Dashboard "pending" count and the pending-resolution
\* page) once nothing is working on it.
ResolvedLeavesQueue ==
    (pipe = "idle" /\ drain = "idle" /\ (cache = "ok" \/ named)) => ~queued

\* A page found not to be a Mikan episode page is never fetched again.
NonMikanNeverRefetched == ~refetchedNonMikan

\* The owner is never told a torrent downloads when nothing will send it, nor
\* that it does not when the next refresh sends it. said and sends are of the
\* turn that answered; a later change of the card clears both.
AnswerIsTrue == said # "nothing" => ((said = "stored") <=> sends)

\* A torrent the owner left out of the card is never sent for being resolved.
DeselectedStaysOut == row = "excluded" => ~sends

\* A release the owner picked is sent for a card that is on, whatever its filter.
PickedIsSent == (said # "nothing" /\ row = "picked" /\ card = "on") => sends

=============================================================================
