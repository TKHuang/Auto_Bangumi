---------------------------- MODULE BangumiLifecycle ----------------------------
(* The life of a saved bangumi rule: the flags deleted, active and
   pending_review on the bangumi row, and the merge history rows.

   Each action is one request or job that commits once, so it is one step:
     RefreshCreates   services/pipeline/rss_pipeline.py finalize_resolved_item
                      (the scheduled refresh and enrichment_retry; active=True,
                      pending_review=item.globally_filtered). It attaches to
                      the rule get_by_series_and_subgroup finds, and skips the
                      item when has_disabled_for_series_and_subgroup finds a
                      disabled rule of the same Mikan identity (a tombstone)
     UserCreates      rss_feeds.add_rss / collector.subscribe /
                      api/v1/pending_resolution.py resolve: the user adds the
                      show on purpose, so a tombstone does not stop it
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
   loaded before a merge or a background change still offers the old card.

   Identity: a rule's Mikan identity is (series_id, mikan_subgroup_id). Rules
   in SameShow share one identity; every other rule has its own. The partial
   UNIQUE index (series_id, mikan_subgroup_id) WHERE deleted=0 (domain/models/
   bangumi.py) lets at most one undeleted rule hold an identity, so a write
   that would make a second one fails (IntegrityError) and changes nothing.

   off is a history variable, not a column: the identities whose latest
   explicit user action was Disable. *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    Rules,                     \* bangumi ids
    SameShow,                  \* rules sharing one Mikan identity
    EnableRefusesMergedLoser,  \* bangumi_rules.enable_rule: is_merged_loser -> 409
    RefreshSkipsDisabled,      \* rss_pipeline: a disabled rule is a tombstone
    MaxMerges                  \* bound on merge history rows (model size only)

None == 0

\* Mikan identity. Rules are positive ids, so 0 never clashes with one.
Key(r) == IF r \in SameShow THEN 0 ELSE r

VARIABLES exists, deleted, active, pending, merges, off
vars == <<exists, deleted, active, pending, merges, off>>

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

Create(r) ==
    /\ ~exists[r]
    /\ ~Taken(r)    \* the refresh attaches to that rule; add_rss/subscribe fail
    /\ \E globallyFiltered \in BOOLEAN :
         /\ exists' = [exists EXCEPT ![r] = TRUE]
         /\ deleted' = [deleted EXCEPT ![r] = FALSE]
         /\ active' = [active EXCEPT ![r] = TRUE]
         /\ pending' = [pending EXCEPT ![r] = globallyFiltered]
    /\ UNCHANGED merges

RefreshCreates(r) ==
    /\ RefreshSkipsDisabled => ~Tombstone(r)
    /\ Create(r)
    /\ UNCHANGED off

UserCreates(r) ==
    /\ Create(r)
    /\ off' = off \ {Key(r)}

ActivatePending(r) ==
    /\ exists[r] /\ pending[r]
    /\ pending' = [pending EXCEPT ![r] = FALSE]
    /\ UNCHANGED <<exists, deleted, active, merges, off>>

Disable(r) ==
    /\ exists[r] /\ ~deleted[r]
    /\ ~pending[r]   \* _disable_rule answers 409, _disable_rules skips it
    /\ deleted' = [deleted EXCEPT ![r] = TRUE]
    /\ off' = off \cup {Key(r)}
    /\ UNCHANGED <<exists, active, pending, merges>>

Enable(r) ==
    /\ exists[r]
    /\ EnableRefusesMergedLoser => ~IsLoser(r)
    /\ deleted[r] => ~Taken(r)
    /\ deleted' = [deleted EXCEPT ![r] = FALSE]
    /\ active' = [active EXCEPT ![r] = TRUE]
    /\ off' = off \ {Key(r)}
    /\ UNCHANGED <<exists, pending, merges>>

Merge(w, l) ==
    /\ w # l /\ exists[w] /\ exists[l]
    /\ ~Blacklisted(w, l)
    /\ deleted' = [deleted EXCEPT ![l] = TRUE]
    /\ active' = [active EXCEPT ![l] = FALSE]
    /\ merges' = Append(merges, [w |-> w, l |-> l, undone |-> FALSE,
                                  sd |-> deleted[l], sa |-> active[l]])
    /\ UNCHANGED <<exists, pending, off>>

Undo(i) ==
    /\ i \in 1..Len(merges)
    /\ ~merges[i].undone
    /\ merges[i].w # None /\ merges[i].l # None
    /\ ~Blocked(i)
    /\ LET l == merges[i].l IN
         /\ ~merges[i].sd => ~Taken(l)
         /\ deleted' = [deleted EXCEPT ![l] = merges[i].sd]
         /\ active' = [active EXCEPT ![l] = merges[i].sa]
         \* the user turns the loser back on
         /\ off' = IF merges[i].sd THEN off ELSE off \ {Key(l)}
    /\ merges' = [merges EXCEPT ![i].undone = TRUE]
    /\ UNCHANGED <<exists, pending>>

HardDelete(r) ==
    /\ exists[r]
    /\ exists' = [exists EXCEPT ![r] = FALSE]
    /\ deleted' = [deleted EXCEPT ![r] = FALSE]
    /\ active' = [active EXCEPT ![r] = FALSE]
    /\ pending' = [pending EXCEPT ![r] = FALSE]
    \* D2: deleting a rule says the user accepts it coming back
    /\ off' = off \ {Key(r)}
    /\ merges' = [i \in 1..Len(merges) |->
                    [merges[i] EXCEPT !.w = IF @ = r THEN None ELSE @,
                                      !.l = IF @ = r THEN None ELSE @]]

Next ==
    \/ \E r \in Rules : RefreshCreates(r)
    \/ \E r \in Rules : UserCreates(r)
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

\* A show the user disabled gets no new episodes until the user turns it back
\* on (enables it, adds it again, deletes the rule, or undoes the merge).
DisabledShowStaysOff ==
    \A s \in Rules : Downloads(s) => Key(s) \notin off

=============================================================================
