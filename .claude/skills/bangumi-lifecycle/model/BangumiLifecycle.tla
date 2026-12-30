---------------------------- MODULE BangumiLifecycle ----------------------------
(* The life of a saved bangumi rule: the flags deleted, active and
   pending_review on the bangumi row, and the merge history rows.

   Every change waits in one queue (backend/src/module/concurrency/
   mutation.py): its checks, its write and its commit run while it holds the
   queue, so no other change runs in between. Most actions are one step.
   Enable and UserSubscribes are two, a check (Check) and a write (Write),
   with the request in flight in between (inflight). GlobalQueue = TRUE
   lets nothing else run while one is in flight (the queue);
   GlobalQueue = FALSE is the code before it, where another session could
   commit between a check and its write (BangumiLifecycleBeforeQueue):

     RefreshCreates   services/pipeline/rss_pipeline.py finalize_resolved_item
                      (the scheduled refresh, enrichment_retry and the
                      pending page's Retry; active=True,
                      pending_review=item.globally_filtered). It attaches to
                      the rule get_by_series_and_subgroup finds, and skips the
                      item when has_disabled_for_series_and_subgroup finds a
                      disabled rule of the same Mikan identity (a tombstone)
     UserSubscribes   the user subscribes the show on purpose:
                      subscription.mikan_subscribe (the Mikan page),
                      rss_feeds.add_feed (a single feed of it) and
                      collector._insert, and the pending-resolution
                      resolve (services/pending_resolve.py
                      resolve_with_mikan_url). bangumi_rules
                      revive_for_subscribe turns a tombstone of the show
                      (disabled or buried) back on instead of a rule beside
                      it; with none, add_feed and the collector create one
                      and the Mikan page leaves it to the refresh. An
                      enabled rule of the show changes nothing.
                      mikan_subscribe picks the tombstone (revivable), asks
                      Mikan, and brings it back (revive) in a later turn,
                      which picks again and changes nothing when the pick
                      differs (the steps between: mikan-intent).
                      SubscribeCheck picks what to do (revive which
                      tombstone, create, nothing), SubscribeWrite does it
     ActivatePending  services/bangumi_download.py activate_pending ->
                      repositories/bangumi.py activate_pending
     FirstRead        services/rss_engine.py download_bangumi: the card's own
                      feed is read and its episodes stored, right after the
                      subscribe or activation that saved the card
                      (first_read) or by a refresh (_finish_first_reads). A
                      subscribe or an activation owes it from the turn that
                      saves the card (Bangumi.read_owed) until it is done,
                      whatever happens to the request; one just subscribed
                      whose filter leaves nothing goes to review. The Mikan
                      page's subscribe owes none (its episodes come with the
                      account's feed); here every subscribe does.
                      OwesFirstRead = FALSE is the code before it: only the
                      request knew (BangumiLifecycleBeforeOwedRead)
     Disable          services/bangumi_rules.py _disable_rule / _disable_rules
                      (writes deleted=True; "disable" in the WebUI; refuses
                      a pending-review rule)
     Enable           services/bangumi_rules.py enable_rule
                      (refuses a merged loser, and a show another shown card,
                      enabled or disabled, holds: repositories/bangumi.py
                      cards_of_identity; then deleted=False, active=True.
                      Before, a stale page could turn a buried card on
                      beside the show's card: EnableRefusesTakenShow = FALSE.
                      EnableCheck, then EnableWrite)
     Merge            services/bangumi_merge.py BangumiMergeService.merge
     Undo             services/bangumi_merge.py BangumiMergeService.undo
                      (restores the loser's deleted and active from
                      loser_snapshot, which merge wrote from _serialize_bangumi;
                      refuses while another shown card, enabled or disabled,
                      holds the loser's show: repositories/bangumi.py
                      cards_of_identity, in the same queue turn as its
                      write, so it is one step. Before that it
                      restored the loser beside it:
                      UndoRefusesTakenShow = FALSE)
     HardDelete       services/bangumi_rules.py _delete_rule -> delete_one
                      (merge_history FKs go to NULL, migration 0010)
     Unsubscribe      services/subscription.py unsubscribe_card and
                      mikan_unsubscribe of a Mikan aggregate rule with
                      keep_bangumi=False -> services/bangumi_rules.py
                      bury_cards -> repositories/bangumi.py bury (deleted=True,
                      active=False: a hidden tombstone); unsubscribe_card
                      refuses a merged loser and a disabled card whose show
                      another card has on. Before it buried, it deleted
                      the row (UnsubscribeBuries = FALSE)
     UnsubscribeKeep  the same with keep_bangumi=True, and a single or
                      shared feed removed keeping its cards: the card keeps
                      its files, loses its feed and is disabled
                      (repositories/bangumi.py stop_kept_many;
                      deleted=True, pending_review=False), a tombstone the
                      refresh respects. Before, it only lost its feed and
                      kept downloading what another feed brought
                      (UnsubscribeKeepDisables = FALSE)

     StartMove        with the file ledger, a card edit of title, season,
                      year or offset that opens a RELOCATE op of the show
                      (services/relocate.py RelocateService.start); FinishMove
                      its commit or rollback. While it runs, HardDelete,
                      Unsubscribe (before Mikan is asked, and bury_cards),
                      Merge and Undo of the card answer 409 relocating
                      (services/download_removal.py held_answer, in their
                      queue turn); a disable that keeps the files and
                      UnsubscribeKeep go on. A feed recreate is refused the
                      same way (stale-view), and so is each of them while any
                      other unfinished ledger op holds a file or an episode of
                      the card (409 op_in_flight). With qBittorrent the move
                      stands for a version swap past requested of an episode of
                      the card, which answers 409 swap_in_flight in the same
                      places (held_answer). RelocateGuard = FALSE is
                      the code before Wave 2's guards
                      (BangumiLifecycleBeforeRelocateGuard)
     FeedDelete       services/rss_feeds.py delete_feed / delete_feeds ->
                      delete_feeds_of -> repositories/rss.py cascade_delete:
                      the owner deletes the card's feed, with its files or
                      keeping them; the card's row (and its episode slots) goes
                      either way, in the turn that checked it. A moving card
                      answers 409 in both modes (refuse_held).
                      FeedDeleteKeepGuard = FALSE is the code before it: only
                      a delete with files refused it
                      (BangumiLifecycleBeforeFeedDeleteGuard)

   What the WebUI shows (repositories/bangumi.py get_listed, get_pending_review,
   webui/src/store/bangumi.ts) and what the refresh downloads
   (repositories/torrent.py _subscribable) are the operators below.

   Enable and Disable take any saved id: the API accepts it, and a WebUI page
   loaded before a merge or a background change still offers the old card.

   Identity: a rule's Mikan identity is (series_id, mikan_subgroup_id). Rules
   in SameShow share one identity; every other rule has its own. The partial
   UNIQUE index (series_id, mikan_subgroup_id) WHERE deleted=0 (domain/models/
   bangumi.py) lets at most one undeleted rule hold an identity, so a write
   that would make a second one fails (IntegrityError) and changes nothing.

   off, on and unsub are history variables, not columns: off holds the
   identities whose latest explicit user action was Disable or Unsubscribe,
   on those whose latest one was UserSubscribes, unsub the rules the user
   unsubscribed without keeping the card. *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    Rules,                     \* bangumi ids
    SameShow,                  \* rules sharing one Mikan identity
    EnableRefusesMergedLoser,  \* bangumi_rules.enable_rule: is_merged_loser -> 409
    RefreshSkipsDisabled,      \* rss_pipeline: a disabled rule is a tombstone
    UnsubscribeBuries,         \* bury_cards keeps the row; FALSE: it was deleted
    SubscribeRevives,          \* revive_for_subscribe; FALSE: the tombstone stays
    UndoRefusesTakenShow,      \* undo refuses a show another shown card holds
    UnsubscribeKeepDisables,   \* a kept card is disabled; FALSE: only detached
    ReviveShownFirst,          \* revive a shown disabled card before a hidden one
    EnableRefusesTakenShow,    \* enable refuses a show another shown card holds
    GlobalQueue,               \* nothing runs between a check and its write
    RelocateGuard,             \* delete, unsubscribe, merge and undo refuse a card that is moving
    FeedDeleteKeepGuard,       \* a feed delete that keeps the files refuses a moving card too
    Movable,                   \* rules a card edit may move (model size: {} outside the relocate configs)
    Readable,                  \* rules whose first read is followed (model size: {} outside the read configs)
    OwesFirstRead,             \* a subscribe or activation owes it until it is done
    MaxMerges                  \* bound on merge history rows (model size only)

None == 0

\* Mikan identity. Rules are positive ids, so 0 never clashes with one.
Key(r) == IF r \in SameShow THEN 0 ELSE r

VARIABLES exists, deleted, active, pending, merges, off, on, unsub, inflight, moving,
          owes, unread
vars == <<exists, deleted, active, pending, merges, off, on, unsub, inflight, moving,
          owes, unread>>
readVars == <<owes, unread>>

\* The card is free of a running RELOCATE or swap (or the guard is off).
Still(r) == RelocateGuard => r \notin moving

NoOp == [op |-> "none", r |-> 0, s |-> 0]
Rows == <<exists, deleted, active, pending, merges, off, on, unsub>>

IsLoser(r) == \E i \in 1..Len(merges) : merges[i].l = r /\ ~merges[i].undone

\* repositories/torrent.py _subscribable: what the refresh submits for.
Downloads(r) == exists[r] /\ active[r] /\ ~deleted[r] /\ ~pending[r]

\* repositories/bangumi.py buried: an unsubscribed rule kept as a tombstone.
Buried(r) == exists[r] /\ deleted[r] /\ ~active[r] /\ ~IsLoser(r)

\* repositories/bangumi.py get_listed; webui store/bangumi.ts splits on deleted.
Listed(r) == exists[r] /\ ~pending[r] /\ ~IsLoser(r) /\ ~Buried(r)
ShownEnabled(r) == Listed(r) /\ ~deleted[r]
ShownDisabled(r) == Listed(r) /\ deleted[r]
\* repositories/bangumi.py get_pending_review
InPendingList(r) == exists[r] /\ ~deleted[r] /\ pending[r]

\* repositories/merge_history.py is_pair_blacklisted: either order, undone or not.
Blacklisted(a, b) == \E i \in 1..Len(merges) : {merges[i].w, merges[i].l} = {a, b}

\* repositories/merge_history.py find_cascade_blockers
Blocked(i) == \E j \in (i + 1)..Len(merges) :
                 /\ ~merges[j].undone
                 /\ {merges[j].w, merges[j].l} \cap {merges[i].w, merges[i].l} # {}

\* Another undeleted rule holds r's identity (the partial UNIQUE index).
Taken(r) == \E s \in Rules : s # r /\ exists[s] /\ ~deleted[s] /\ Key(s) = Key(r)
\* A disabled rule (or merged loser) of r's identity: a tombstone.
Tombstone(r) == \E s \in Rules : s # r /\ exists[s] /\ deleted[s] /\ Key(s) = Key(r)

Init ==
    /\ exists = [r \in Rules |-> FALSE]
    /\ deleted = [r \in Rules |-> FALSE]
    /\ active = [r \in Rules |-> FALSE]
    /\ pending = [r \in Rules |-> FALSE]
    /\ merges = <<>>
    /\ off = {}
    /\ on = {}
    /\ unsub = {}
    /\ inflight = NoOp
    /\ moving = {}
    /\ owes = [r \in Rules |-> "nothing"]   \* read_owed: nothing, or by whom
    /\ unread = {}    \* rules the owner turned on whose feed was not read since

\* The owner's subscribe or activation of r is saved; its feed is still to be
\* read.
OwnerTakes(r, by) ==
    IF r \in Readable
    THEN /\ unread' = unread \cup {r}
         /\ owes' = [owes EXCEPT ![r] = IF OwesFirstRead THEN by ELSE @]
    ELSE UNCHANGED readVars

FirstRead(r) ==
    /\ Downloads(r) /\ r \in Readable
    /\ OwesFirstRead => owes[r] # "nothing"
    /\ unread' = unread \ {r}
    /\ owes' = [owes EXCEPT ![r] = "nothing"]
    /\ \E allFiltered \in BOOLEAN :
         pending' = [pending EXCEPT ![r] = allFiltered /\ owes[r] = "subscribed"]
    /\ UNCHANGED <<exists, deleted, active, merges, off, on, unsub>>

Create(r) ==
    /\ ~exists[r]
    /\ ~Taken(r)    \* the refresh attaches to that rule; add_rss/subscribe fail
    /\ \E globallyFiltered \in BOOLEAN :
         /\ exists' = [exists EXCEPT ![r] = TRUE]
         /\ deleted' = [deleted EXCEPT ![r] = FALSE]
         /\ active' = [active EXCEPT ![r] = TRUE]
         /\ pending' = [pending EXCEPT ![r] = globallyFiltered]
    /\ unsub' = unsub \ {r}
    /\ UNCHANGED merges

RefreshCreates(r) ==
    /\ RefreshSkipsDisabled => ~Tombstone(r)
    /\ Create(r)
    /\ UNCHANGED <<off, on>>

\* A tombstone of r's show that a subscribe may turn back on.
Revivable(s, r) == exists[s] /\ deleted[s] /\ ~IsLoser(s) /\ Key(s) = Key(r)

\* revive_for_subscribe sorts the tombstones so a disabled card the WebUI
\* still lists comes back before a hidden one. Without that, a show with both
\* (a merge undo left the disabled card, an unsubscribe buried the other)
\* came back as two cards (BangumiLifecycleBeforeReviveShownFirst).
RevivePick(s, r) ==
    /\ Revivable(s, r)
    /\ (ReviveShownFirst /\ Buried(s)) =>
           ~\E t \in Rules : Revivable(t, r) /\ ~Buried(t)

Revive(s) ==
    /\ deleted' = [deleted EXCEPT ![s] = FALSE]
    /\ active' = [active EXCEPT ![s] = TRUE]
    /\ unsub' = unsub \ {s}
    /\ UNCHANGED <<exists, pending, merges>>

\* What a subscribe of r's show decides under its check: nothing (an enabled
\* card of the show is there), revive a tombstone s, or create r.
SubscribePlan(r) ==
    IF \E s \in Rules : exists[s] /\ ~deleted[s] /\ Key(s) = Key(r)
    THEN {[op |-> "keep", r |-> r, s |-> 0]}
    ELSE IF \E s \in Rules : Revivable(s, r)
    THEN IF SubscribeRevives
         THEN {[op |-> "revive", r |-> r, s |-> s] : s \in {t \in Rules : RevivePick(t, r)}}
         ELSE {[op |-> "keep", r |-> r, s |-> 0]}
    ELSE IF ~exists[r] THEN {[op |-> "create", r |-> r, s |-> r]}
    ELSE {}

SubscribeCheck(r) ==
    /\ inflight = NoOp
    /\ \E plan \in SubscribePlan(r) : inflight' = plan
    /\ UNCHANGED Rows

\* The write the check chose, on the rows as they are now: a revive is an
\* UPDATE of that row by id (nothing when it is gone, or when the partial
\* UNIQUE index refuses a second undeleted rule), a create an INSERT the
\* index may refuse.
SubscribeWrite ==
    /\ inflight.op \in {"keep", "revive", "create"}
    /\ inflight' = NoOp
    /\ LET r == inflight.r
           s == inflight.s IN
         /\ off' = off \ {Key(r)}
         /\ on' = on \cup {Key(r)}
         /\ IF inflight.op = "revive" /\ exists[s] /\ ~Taken(s)
            THEN Revive(s) /\ OwnerTakes(s, "subscribed")
            ELSE IF inflight.op = "create" /\ ~exists[r] /\ ~Taken(r)
            THEN Create(r) /\ OwnerTakes(r, "subscribed")
            ELSE UNCHANGED <<exists, deleted, active, pending, merges, unsub>> /\ UNCHANGED readVars

ActivatePending(r) ==
    /\ exists[r] /\ pending[r]
    /\ pending' = [pending EXCEPT ![r] = FALSE]
    /\ OwnerTakes(r, "activated")
    /\ UNCHANGED <<exists, deleted, active, merges, off, on, unsub>>

Disable(r) ==
    /\ exists[r] /\ ~deleted[r]
    /\ ~pending[r]   \* _disable_rule answers 409, _disable_rules skips it
    /\ deleted' = [deleted EXCEPT ![r] = TRUE]
    /\ off' = off \cup {Key(r)}
    /\ on' = on \ {Key(r)}
    /\ UNCHANGED <<exists, active, pending, merges, unsub>>

\* Another card the WebUI shows (enabled or disabled) holds r's show
\* (repositories/bangumi.py cards_of_identity).
ShownElsewhere(r) ==
    \E s \in Rules : s # r /\ exists[s] /\ ~IsLoser(s) /\ ~Buried(s) /\ Key(s) = Key(r)

EnableAllowed(r) ==
    /\ exists[r]
    /\ EnableRefusesMergedLoser => ~IsLoser(r)
    /\ EnableRefusesTakenShow => ~ShownElsewhere(r)

\* The write; the partial UNIQUE index still refuses a second undeleted rule.
EnableWrites(r) ==
    /\ deleted[r] => ~Taken(r)
    /\ deleted' = [deleted EXCEPT ![r] = FALSE]
    /\ active' = [active EXCEPT ![r] = TRUE]
    /\ off' = off \ {Key(r)}
    /\ unsub' = unsub \ {r}
    /\ UNCHANGED <<exists, pending, merges, on>>

EnableCheck(r) ==
    /\ inflight = NoOp
    /\ EnableAllowed(r)
    /\ inflight' = [op |-> "enable", r |-> r, s |-> r]
    /\ UNCHANGED Rows

EnableWrite ==
    /\ inflight.op = "enable"
    /\ inflight' = NoOp
    /\ LET r == inflight.r IN
         IF exists[r] /\ (deleted[r] => ~Taken(r))
         THEN EnableWrites(r)
         ELSE UNCHANGED Rows

Merge(w, l) ==
    /\ w # l /\ exists[w] /\ exists[l]
    /\ Still(w) /\ Still(l)
    /\ ~Blacklisted(w, l)
    /\ deleted' = [deleted EXCEPT ![l] = TRUE]
    /\ active' = [active EXCEPT ![l] = FALSE]
    /\ merges' = Append(merges, [w |-> w, l |-> l, undone |-> FALSE,
                                  sd |-> deleted[l], sa |-> active[l]])
    /\ on' = on \ {Key(l)}
    /\ UNCHANGED <<exists, pending, off, unsub>>

Undo(i) ==
    /\ i \in 1..Len(merges)
    /\ ~merges[i].undone
    /\ merges[i].w # None /\ merges[i].l # None
    /\ ~Blocked(i)
    /\ Still(merges[i].w) /\ Still(merges[i].l)
    /\ LET l == merges[i].l IN
         /\ ~merges[i].sd => ~Taken(l)
         /\ UndoRefusesTakenShow => ~ShownElsewhere(l)
         /\ deleted' = [deleted EXCEPT ![l] = merges[i].sd]
         /\ active' = [active EXCEPT ![l] = merges[i].sa]
         \* the user turns the loser back on
         /\ off' = IF merges[i].sd THEN off ELSE off \ {Key(l)}
         /\ on' = IF merges[i].sd THEN on \ {Key(l)} ELSE on
    /\ merges' = [merges EXCEPT ![i].undone = TRUE]
    /\ UNCHANGED <<exists, pending, unsub>>

DeleteRow(r) ==
    /\ exists' = [exists EXCEPT ![r] = FALSE]
    /\ deleted' = [deleted EXCEPT ![r] = FALSE]
    /\ active' = [active EXCEPT ![r] = FALSE]
    /\ pending' = [pending EXCEPT ![r] = FALSE]
    /\ merges' = [i \in 1..Len(merges) |->
                    [merges[i] EXCEPT !.w = IF @ = r THEN None ELSE @,
                                      !.l = IF @ = r THEN None ELSE @]]
    /\ unsub' = unsub \ {r}
    /\ owes' = [owes EXCEPT ![r] = "nothing"]
    /\ unread' = unread \ {r}

HardDelete(r) ==
    /\ exists[r] /\ Still(r)
    /\ DeleteRow(r)
    \* D2: deleting a rule says the user accepts it coming back
    /\ off' = off \ {Key(r)}
    /\ on' = on \ {Key(r)}

\* The owner deletes the card's feed, with its files or keeping them: the
\* card's row goes either way (cascade_delete).
FeedDelete(r, files) ==
    /\ exists[r]
    /\ (files \/ FeedDeleteKeepGuard) => Still(r)
    /\ DeleteRow(r)
    /\ off' = off \ {Key(r)}
    /\ on' = on \ {Key(r)}

\* Stop the source and drop the card with its files: the user wants no more
\* episodes of this show.
Unsubscribe(r) ==
    /\ exists[r] /\ Still(r)
    /\ ~IsLoser(r)
    \* unsubscribe_card refuses a disabled card whose show another card has on
    /\ deleted[r] => ~Taken(r)
    /\ off' = off \cup {Key(r)}
    /\ on' = on \ {Key(r)}
    /\ IF UnsubscribeBuries
       THEN /\ deleted' = [deleted EXCEPT ![r] = TRUE]
            /\ active' = [active EXCEPT ![r] = FALSE]
            /\ unsub' = unsub \cup {r}
            /\ UNCHANGED <<exists, pending, merges>> /\ UNCHANGED readVars
       ELSE DeleteRow(r)

\* Stop the source and keep the card with its files.
UnsubscribeKeep(r) ==
    /\ exists[r]
    /\ ~IsLoser(r)
    /\ deleted[r] => ~Taken(r)
    /\ off' = off \cup {Key(r)}
    /\ on' = on \ {Key(r)}
    /\ IF UnsubscribeKeepDisables
       THEN /\ deleted' = [deleted EXCEPT ![r] = TRUE]
            /\ pending' = [pending EXCEPT ![r] = FALSE]
       ELSE UNCHANGED <<deleted, pending>>
    /\ UNCHANGED <<exists, active, merges, unsub>>

\* The queue: while a check waits for its write, nothing else runs.
QueueFree == GlobalQueue => inflight = NoOp

\* A card edit opens a RELOCATE of the card's show; its commit or rollback ends
\* it. With qBittorrent: a version swap goes past requested, and ends.
StartMove(r) ==
    /\ r \in Movable /\ exists[r] /\ ~IsLoser(r) /\ ~Buried(r) /\ r \notin moving
    /\ moving' = moving \cup {r}
    /\ UNCHANGED Rows /\ UNCHANGED readVars

FinishMove(r) ==
    /\ r \in moving
    /\ moving' = moving \ {r}
    /\ UNCHANGED Rows /\ UNCHANGED readVars

Next ==
    \/ /\ UNCHANGED moving
       /\ \/ (\E r \in Rules : EnableCheck(r) \/ SubscribeCheck(r)) /\ UNCHANGED readVars
          \/ EnableWrite /\ UNCHANGED readVars
          \/ SubscribeWrite
          \/ /\ QueueFree
             /\ UNCHANGED inflight
             /\ \/ /\ \/ \E r \in Rules : RefreshCreates(r) \/ Disable(r) \/ UnsubscribeKeep(r)
                      \/ \E w, l \in Rules : Merge(w, l)
                      \/ \E i \in 1..MaxMerges : Undo(i)
                   /\ UNCHANGED readVars
                \/ \E r \in Rules : \/ ActivatePending(r) \/ FirstRead(r)
                                    \/ HardDelete(r) \/ Unsubscribe(r)
                \/ \E r \in Rules, files \in BOOLEAN : FeedDelete(r, files)
    \/ /\ QueueFree
       /\ UNCHANGED inflight
       /\ \E r \in Rules : StartMove(r) \/ FinishMove(r)

Bound == Len(merges) <= MaxMerges

TypeOK ==
    /\ \A r \in Rules : exists[r] \in BOOLEAN /\ deleted[r] \in BOOLEAN
                        /\ active[r] \in BOOLEAN /\ pending[r] \in BOOLEAN
    /\ \A i \in 1..Len(merges) : merges[i].undone \in BOOLEAN
    /\ owes \in [Rules -> {"nothing", "subscribed", "activated"}] /\ unread \subseteq Rules

(* Rules. Each says what the user sees and relies on. *)

\* A card in the WebUI's enabled list gets new episodes.
EnabledCardDownloads == \A r \in Rules : ShownEnabled(r) => Downloads(r)

\* A bangumi merged into another one never downloads on its own.
MergedLoserNeverDownloads == \A r \in Rules : IsLoser(r) => ~Downloads(r)

\* Every saved rule appears somewhere in the WebUI: the bangumi list, the
\* pending-review list, or the merge history (as a loser), unless the user
\* unsubscribed it without keeping the card.
NoInvisibleRule ==
    \A r \in Rules : exists[r] =>
        Listed(r) \/ InPendingList(r) \/ IsLoser(r) \/ r \in unsub

\* A show the user subscribed again is on, or nothing stops the refresh from
\* building it.
ResubscribedShowComesBack ==
    \A k \in on :
        \/ \E r \in Rules : exists[r] /\ ~deleted[r] /\ Key(r) = k
        \/ ~\E s \in Rules : exists[s] /\ deleted[s] /\ Key(s) = k

\* A show has at most one card in the WebUI. Undoing the merge of a disabled
\* loser after the show was added again broke it until the undo refused a
\* show another card holds (BangumiLifecycleBeforeUndoGuard expects the old
\* failure), and a subscribe of a show with a disabled card and a hidden
\* tombstone listed both until it revived the shown one first
\* (BangumiLifecycleBeforeReviveShownFirst), and enabling a buried card a
\* stale page offered listed it beside the show's card after such an undo
\* (BangumiLifecycleBeforeEnableGuard), and an enable or a subscribe whose
\* check ran before another session's change wrote listed both until every
\* change waited in one queue (BangumiLifecycleBeforeQueue, where a merge
\* between the check and the write also left a loser downloading);
\* BangumiLifecycleSameShowNoMerge shows that no subscribe, refresh,
\* disable, enable or unsubscribe does.
OneCardPerShow ==
    \A r, s \in Rules : r # s /\ Listed(r) /\ Listed(s) => Key(r) # Key(s)

\* A card the user unsubscribed without keeping stays out of every list.
UnsubscribedCardStaysHidden ==
    \A r \in unsub : exists[r] => ~Listed(r) /\ ~InPendingList(r)

\* A card the owner subscribed or activated gets the episodes its own feed
\* lists: until that feed was read, the card is known to owe the read, however
\* often it is disabled, enabled, merged or moved meanwhile.
OwnerCardIsRead == \A r \in unread : owes[r] # "nothing"

\* Witnesses: a card is on while it owes its first read; one that owes it is
\* turned off.
NeverOwesWhileOn == ~\E r \in Rules : owes[r] # "nothing" /\ Downloads(r)
NeverOwesWhileOff == ~\E r \in Rules : owes[r] # "nothing" /\ deleted[r]

\* A card whose files a RELOCATE or a swap moves keeps its row, its files and its own
\* history: it is never deleted, buried or merged into another meanwhile.
MovingCardKept == \A r \in moving : exists[r] /\ ~Buried(r) /\ ~IsLoser(r)

\* A show the user disabled gets no new episodes until the user turns it back
\* on (enables it, adds it again, deletes the rule, or undoes the merge).
DisabledShowStaysOff ==
    \A s \in Rules : Downloads(s) => Key(s) \notin off

=============================================================================
