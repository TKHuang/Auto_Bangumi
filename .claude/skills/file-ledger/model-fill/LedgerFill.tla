----------------------------- MODULE LedgerFill -----------------------------
(* One owner's legacy-fill (Item 20): the picked video V goes from its
   inbox folder to the op's prepared/ (hop), then into the Season folder A
   the fill approved (place), where the slot switches to it. The release's
   other cut S stays in the inbox and the old version's record R stays.

   The world may change at any time before V lands: A is renamed or moved
   whole, or the season's rules name another path (scopeOK false), A cannot
   be read (readable false), and the owner may drop into A, or take out of
   it, a video of the official stem ("twin") or a subtitle of the official
   name that is another version's ("sub"). The drive may refuse a write; the
   op then stops for the owner, who may retry it.

   services/ledger_executor.py: Write is _step with _check_name (a twin
   before the place) and _fill_held (before every write: the listing's
   fill_blocks, then folder_chain and out_of_scope of ledger_op.season_scope),
   then _send; Land is the read-back (_verify, the slot switching in
   _bind_member); Retry is LedgerExecutor.retry. The checks before the op
   opens (legacy_binding.fill) are Init.

   SCOPE_EACH_WRITE false and SUBTITLE_CHECK false are 9c184671: the
   executor read A's scope never, and a subtitle never. RACE lets the world
   change between the last check, the write and its landing: the known
   limit (the check and the write are two cloud calls, and PikPak lands a
   move 1-2 s later); with RACE false they are one step. *)
EXTENDS Naturals

CONSTANTS SCOPE_EACH_WRITE,  \* the fix: A's scope read again before each write
          SUBTITLE_CHECK,    \* the fix: a subtitle of the official name blocks
          RACE               \* the known limit: the world changes mid-write

Conflicts == {"twin", "sub"}

VARIABLES locV, locS, oldRecord, scopeOK, readable, conflict, op, stop, pending,
          slot, badLand, landedWith, refusedOnce

vars == <<locV, locS, oldRecord, scopeOK, readable, conflict, op, stop, pending,
          slot, badLand, landedWith, refusedOnce>>

\* legacy_binding.fill read A in full and found it in scope, with no twin
\* (and, fixed, no subtitle) before it opened the op.
Init ==
  /\ locV = "inbox" /\ locS = "inbox" /\ oldRecord = "kept"
  /\ scopeOK = TRUE /\ readable = TRUE
  /\ conflict \in IF SUBTITLE_CHECK THEN {{}} ELSE {{}, {"sub"}}
  /\ op = "running" /\ stop = "none" /\ pending = "none"
  /\ slot = "R" /\ badLand = FALSE /\ landedWith = {} /\ refusedOnce = FALSE

Target == IF locV = "inbox" THEN "hop" ELSE "place"

Blocked(t) ==
  \/ "twin" \in conflict /\ (SCOPE_EACH_WRITE \/ t = "place")
  \/ "sub" \in conflict /\ SUBTITLE_CHECK

Stop(code) ==
  /\ op' = "needs_owner" /\ stop' = code
  /\ refusedOnce' = (refusedOnce \/ code = "refused")
  /\ UNCHANGED <<locV, locS, oldRecord, scopeOK, readable, conflict, pending, slot, badLand,
                 landedWith>>

Arrive(t) ==
  IF t = "hop"
    THEN /\ locV' = "prepared"
         /\ UNCHANGED <<op, slot, badLand, landedWith>>
    ELSE /\ locV' = "season" /\ slot' = "V" /\ op' = "committed"
         /\ badLand' = ~scopeOK
         /\ landedWith' = conflict

\* One write of V: the fresh checks, then the call. A read that cannot
\* tell (A not readable) sends nothing: the op waits as it is.
Write ==
  /\ op = "running" /\ pending = "none" /\ locV # "season"
  /\ \/ /\ SCOPE_EACH_WRITE /\ readable /\ ~scopeOK /\ Stop("scope")
     \/ /\ (SCOPE_EACH_WRITE => readable /\ scopeOK)
        /\ Blocked(Target) /\ Stop("conflict")
     \/ /\ (SCOPE_EACH_WRITE => readable /\ scopeOK) /\ ~Blocked(Target)
        /\ \/ Stop("refused")
           \/ /\ RACE /\ pending' = Target
              /\ UNCHANGED <<locV, locS, oldRecord, scopeOK, readable, conflict, op, stop, slot, badLand,
                             landedWith, refusedOnce>>
           \/ /\ ~RACE /\ Arrive(Target)
              /\ UNCHANGED <<locS, oldRecord, scopeOK, readable, conflict, stop, pending, refusedOnce>>

\* A write sent under RACE lands later, wherever the world is by then.
Land ==
  /\ pending # "none"
  /\ Arrive(pending)
  /\ pending' = "none"
  /\ UNCHANGED <<locS, oldRecord, scopeOK, readable, conflict, stop, refusedOnce>>

Retry ==
  /\ op = "needs_owner"
  /\ op' = "running" /\ stop' = "none"
  /\ UNCHANGED <<locV, locS, oldRecord, scopeOK, readable, conflict, pending, slot, badLand, landedWith,
                 refusedOnce>>

\* The owner and PikPak: rename, move or put back A, change the rules,
\* lose and regain a read, drop or take away a twin or a subtitle.
World ==
  /\ op # "committed"
  /\ \/ scopeOK' = ~scopeOK /\ UNCHANGED <<readable, conflict>>
     \/ readable' = ~readable /\ UNCHANGED <<scopeOK, conflict>>
     \/ \E c \in Conflicts : conflict' = conflict \cup {c} /\ UNCHANGED <<scopeOK, readable>>
     \/ \E c \in conflict : conflict' = conflict \ {c} /\ UNCHANGED <<scopeOK, readable>>
  /\ UNCHANGED <<locV, locS, oldRecord, op, stop, pending, slot, badLand, landedWith, refusedOnce>>

Next == Write \/ Land \/ Retry \/ World

\* Rules.
InApprovedScope == ~badLand
NoKnownConflictAtLanding == landedWith = {}
OnlyThePickedVideoMoves == locS = "inbox" /\ oldRecord = "kept"
SlotPlaysThePlacedVideo == slot = "V" => locV = "season"

\* Witnesses: each fails when the behaviour it names is reachable.
NeverRetriedToCommit == ~(refusedOnce /\ op = "committed")
NeverStopsForScope == stop # "scope"
NeverStopsForConflict == stop # "conflict"
=============================================================================
