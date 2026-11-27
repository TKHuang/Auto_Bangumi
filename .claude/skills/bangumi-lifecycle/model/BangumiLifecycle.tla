---------------------------- MODULE BangumiLifecycle ----------------------------
(* The life of a saved bangumi rule: the flags deleted, active and
   pending_review on the bangumi row, and the merge history rows.

   Each action is one request or job that commits once, so it is one step:
     RssFeedCreates   services/pipeline/rss_pipeline.py finalize_resolved_item
                      (active=True, pending_review=item.globally_filtered);
                      also rss_feeds.add_rss / collector.subscribe / rss/analyser
     ActivatePending  services/bangumi_download.py activate_pending ->
                      repositories/bangumi.py activate_pending
     Disable          services/bangumi_rules.py _disable_rule / _disable_rules
                      (writes deleted=True; "disable" in the WebUI; refuses
                      a pending-review rule)
     Enable           services/bangumi_rules.py enable_rule
                      (refuses a merged loser, then deleted=False, active=True)
     Merge            services/bangumi_merge.py BangumiMergeService.merge
     Undo             services/bangumi_merge.py BangumiMergeService.undo
                      (restores the loser's deleted and active from
                      loser_snapshot, which merge wrote from _serialize_bangumi)
     HardDelete       services/bangumi_rules.py _delete_rule -> delete_one
                      (merge_history FKs go to NULL, migration 0010)

   What the WebUI shows (repositories/bangumi.py get_listed, get_pending_review,
   webui/src/store/bangumi.ts) and what the refresh downloads
   (repositories/torrent.py _subscribable) are the operators below.

   Enable and Disable take any saved id: the API accepts it, and a WebUI page
   loaded before a merge or a background change still offers the old card. *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    Rules,                     \* bangumi ids
    EnableRefusesMergedLoser,  \* bangumi_rules.enable_rule: is_merged_loser -> 409
    MaxMerges                  \* bound on merge history rows (model size only)

None == 0

VARIABLES exists, deleted, active, pending, merges
vars == <<exists, deleted, active, pending, merges>>

IsLoser(r) == \E i \in 1..Len(merges) : merges[i].l = r /\ ~merges[i].undone

\* repositories/torrent.py _subscribable: what the refresh submits for.
Downloads(r) == exists[r] /\ active[r] /\ ~deleted[r] /\ ~pending[r]

\* repositories/bangumi.py get_listed; webui store/bangumi.ts splits on deleted.
Listed(r) == exists[r] /\ ~pending[r] /\ ~IsLoser(r)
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

Init ==
    /\ exists = [r \in Rules |-> FALSE]
    /\ deleted = [r \in Rules |-> FALSE]
    /\ active = [r \in Rules |-> FALSE]
    /\ pending = [r \in Rules |-> FALSE]
    /\ merges = <<>>

RssFeedCreates(r) ==
    /\ ~exists[r]
    /\ \E globallyFiltered \in BOOLEAN :
         /\ exists' = [exists EXCEPT ![r] = TRUE]
         /\ deleted' = [deleted EXCEPT ![r] = FALSE]
         /\ active' = [active EXCEPT ![r] = TRUE]
         /\ pending' = [pending EXCEPT ![r] = globallyFiltered]
    /\ UNCHANGED merges

ActivatePending(r) ==
    /\ exists[r] /\ pending[r]
    /\ pending' = [pending EXCEPT ![r] = FALSE]
    /\ UNCHANGED <<exists, deleted, active, merges>>

Disable(r) ==
    /\ exists[r] /\ ~deleted[r]
    /\ ~pending[r]   \* _disable_rule answers 409, _disable_rules skips it
    /\ deleted' = [deleted EXCEPT ![r] = TRUE]
    /\ UNCHANGED <<exists, active, pending, merges>>

Enable(r) ==
    /\ exists[r]
    /\ EnableRefusesMergedLoser => ~IsLoser(r)
    /\ deleted' = [deleted EXCEPT ![r] = FALSE]
    /\ active' = [active EXCEPT ![r] = TRUE]
    /\ UNCHANGED <<exists, pending, merges>>

Merge(w, l) ==
    /\ w # l /\ exists[w] /\ exists[l]
    /\ ~Blacklisted(w, l)
    /\ deleted' = [deleted EXCEPT ![l] = TRUE]
    /\ active' = [active EXCEPT ![l] = FALSE]
    /\ merges' = Append(merges, [w |-> w, l |-> l, undone |-> FALSE,
                                  sd |-> deleted[l], sa |-> active[l]])
    /\ UNCHANGED <<exists, pending>>

Undo(i) ==
    /\ i \in 1..Len(merges)
    /\ ~merges[i].undone
    /\ merges[i].w # None /\ merges[i].l # None
    /\ ~Blocked(i)
    /\ LET l == merges[i].l IN
         /\ deleted' = [deleted EXCEPT ![l] = merges[i].sd]
         /\ active' = [active EXCEPT ![l] = merges[i].sa]
    /\ merges' = [merges EXCEPT ![i].undone = TRUE]
    /\ UNCHANGED <<exists, pending>>

HardDelete(r) ==
    /\ exists[r]
    /\ exists' = [exists EXCEPT ![r] = FALSE]
    /\ deleted' = [deleted EXCEPT ![r] = FALSE]
    /\ active' = [active EXCEPT ![r] = FALSE]
    /\ pending' = [pending EXCEPT ![r] = FALSE]
    /\ merges' = [i \in 1..Len(merges) |->
                    [merges[i] EXCEPT !.w = IF @ = r THEN None ELSE @,
                                      !.l = IF @ = r THEN None ELSE @]]

Next ==
    \/ \E r \in Rules : RssFeedCreates(r)
    \/ \E r \in Rules : ActivatePending(r)
    \/ \E r \in Rules : Disable(r)
    \/ \E r \in Rules : Enable(r)
    \/ \E w, l \in Rules : Merge(w, l)
    \/ \E i \in 1..MaxMerges : Undo(i)
    \/ \E r \in Rules : HardDelete(r)

Bound == Len(merges) <= MaxMerges

TypeOK ==
    /\ \A r \in Rules : exists[r] \in BOOLEAN /\ deleted[r] \in BOOLEAN
                        /\ active[r] \in BOOLEAN /\ pending[r] \in BOOLEAN
    /\ \A i \in 1..Len(merges) : merges[i].undone \in BOOLEAN

(* Rules. Each says what the user sees and relies on. *)

\* A card in the WebUI's enabled list gets new episodes.
EnabledCardDownloads == \A r \in Rules : ShownEnabled(r) => Downloads(r)

\* A bangumi merged into another one never downloads on its own.
MergedLoserNeverDownloads == \A r \in Rules : IsLoser(r) => ~Downloads(r)

\* Every saved rule appears somewhere in the WebUI: the bangumi list, the
\* pending-review list, or the merge history (as a loser).
NoInvisibleRule ==
    \A r \in Rules : exists[r] => Listed(r) \/ InPendingList(r) \/ IsLoser(r)

=============================================================================
