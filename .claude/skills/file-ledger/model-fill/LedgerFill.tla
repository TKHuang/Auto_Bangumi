----------------------------- MODULE LedgerFill -----------------------------
(* One owner's legacy-fill (Item 20): the op first makes its own
   prepared/ folder (folder), then the picked video V goes from its inbox
   folder to prepared/ (hop), then into the Season folder A the fill
   approved (place), where the slot switches to it. The release's
   other cut S stays in the inbox and the old version's record R stays.

   The world may change at any time before V lands: A is renamed or moved
   whole, or the season's rules name another path (scopeOK false), A cannot
   be read (readable false), and the owner may drop into A, or take out of
   it, a video of the official stem ("twin") or a subtitle of the official
   name that is another version's ("sub"). The drive may refuse a write; the
   op then stops for the owner, who may retry it.

   services/ledger_executor.py: Write of the folder is _start (the
   _fill_check gate, then ensure_folder); Write of V is _step with
   _check_name (a twin before the place) and _fill_held (before every
   write: the listing's fill_blocks, then folder_chain and out_of_scope of
   ledger_op.season_scope), then _send; Land is the read-back (_verify, the
   slot switching in _bind_member); Retry is LedgerExecutor.retry. The
   checks before the op opens (legacy_binding.fill) are Init; Init also
   lets the op start resumed, its folder made and V maybe in prepared/.

   SCOPE_EACH_WRITE false and SUBTITLE_CHECK false are 9c184671: the
   executor read A's scope never, and a subtitle never. RACE lets the world
   change between the last check, the write and its landing: the known
   limit (the check and the write are two cloud calls, and PikPak lands a
   move 1-2 s later); with RACE false they are one step. START_CHECK false
   is 7271fc3c: the op's folder was made before any read. SCOPE_KEPT false
   is an op of 9c184671 (no season_scope) or an unreadable scope; with
   NO_SCOPE_STOPS false the executor ran it as a plain PLACE (7271fc3c),
   with it true it stops fill_scope_missing before each new write.

   Outside the model: migration 0022's downgrade refusal and the rollback
   contract (test_0022_op_season_scope.py runs them on SQLite), and how a
   fill is told from another PLACE (domain/op_kinds.py _Place.fill,
   test_legacy_fill.py). *)
EXTENDS Naturals

CONSTANTS SCOPE_EACH_WRITE,  \* the fix: A's scope read again before each write
          SUBTITLE_CHECK,    \* the fix: a subtitle of the official name blocks
          RACE,              \* the known limit: the world changes mid-write
          START_CHECK,       \* the fix: the same read before the op's folder is made
          SCOPE_KEPT,        \* the op keeps a readable approved scope
          NO_SCOPE_STOPS     \* the fix: a fill without one stops before each write

Conflicts == {"twin", "sub"}

VARIABLES locV, locS, oldRecord, scopeOK, readable, conflict, op, stop, pending,
          slot, badLand, landedWith, refusedOnce, folder, badWrite

vars == <<locV, locS, oldRecord, scopeOK, readable, conflict, op, stop, pending,
          slot, badLand, landedWith, refusedOnce, folder, badWrite>>

\* legacy_binding.fill read A in full and found it in scope, with no twin
\* (and, fixed, no subtitle) before it opened the op.
Init ==
  /\ folder \in BOOLEAN
  /\ locV \in IF folder THEN {"inbox", "prepared"} ELSE {"inbox"}
  /\ locS = "inbox" /\ oldRecord = "kept"
  /\ scopeOK = TRUE /\ readable = TRUE
  /\ conflict \in IF SUBTITLE_CHECK THEN {{}} ELSE {{}, {"sub"}}
  /\ op = IF folder THEN "running" ELSE "planned"
  /\ stop = "none" /\ pending = "none"
  /\ slot = "R" /\ badLand = FALSE /\ landedWith = {} /\ refusedOnce = FALSE /\ badWrite = FALSE

Target == IF ~folder THEN "folder" ELSE IF locV = "inbox" THEN "hop" ELSE "place"

\* The fill's read (_fill_check) runs before this write: before each move
\* of V, and before the folder only with the START_CHECK fix.
Guarded(t) == SCOPE_KEPT /\ (t = "folder" => START_CHECK)
ScopeRead(t) == Guarded(t) /\ SCOPE_EACH_WRITE

Blocked(t) ==
  \/ "twin" \in conflict /\ (ScopeRead(t) \/ t = "place")
  \/ "sub" \in conflict /\ SUBTITLE_CHECK /\ Guarded(t)

Stop(code) ==
  /\ op' = "needs_owner" /\ stop' = code
  /\ refusedOnce' = (refusedOnce \/ code = "refused")
  /\ UNCHANGED <<locV, locS, oldRecord, scopeOK, readable, conflict, pending, slot, badLand,
                 landedWith, folder, badWrite>>

\* A write sent while A is out of its approved scope, holds a conflict, or
\* the op keeps no approved scope at all.
Sent == badWrite' = (badWrite \/ ~SCOPE_KEPT \/ ~scopeOK \/ conflict # {})

Arrive(t) ==
  CASE t = "folder" ->
         /\ folder' = TRUE /\ op' = "running"
         /\ UNCHANGED <<locV, slot, badLand, landedWith>>
    [] t = "hop" ->
         /\ locV' = "prepared"
         /\ UNCHANGED <<op, slot, badLand, landedWith, folder>>
    [] t = "place" ->
         /\ locV' = "season" /\ slot' = "V" /\ op' = "committed"
         /\ badLand' = ~scopeOK
         /\ landedWith' = conflict
         /\ UNCHANGED folder

\* One write: the fresh checks, then the call. A read that cannot tell (A
\* not readable) sends nothing: the op waits as it is. A refused folder
\* leaves the op as it is (ensure_folder raises); a refused move stops it.
Write ==
  /\ op \in {"planned", "running"} /\ pending = "none" /\ locV # "season"
  /\ IF ~SCOPE_KEPT /\ NO_SCOPE_STOPS
       THEN Stop("noscope")
       ELSE
       \/ /\ ScopeRead(Target) /\ readable /\ ~scopeOK /\ Stop("scope")
       \/ /\ (ScopeRead(Target) => readable /\ scopeOK)
          /\ Blocked(Target) /\ Stop("conflict")
       \/ /\ (ScopeRead(Target) => readable /\ scopeOK) /\ ~Blocked(Target)
          /\ \/ /\ Target # "folder" /\ Stop("refused")
             \/ /\ RACE /\ Target # "folder" /\ pending' = Target /\ Sent
                /\ UNCHANGED <<locV, locS, oldRecord, scopeOK, readable, conflict, op, stop, slot, badLand,
                               landedWith, refusedOnce, folder>>
             \/ /\ (~RACE \/ Target = "folder") /\ Arrive(Target) /\ Sent
                /\ UNCHANGED <<locS, oldRecord, scopeOK, readable, conflict, stop, pending, refusedOnce>>

\* A write sent under RACE lands later, wherever the world is by then.
Land ==
  /\ pending # "none"
  /\ Arrive(pending)
  /\ pending' = "none"
  /\ UNCHANGED <<locS, oldRecord, scopeOK, readable, conflict, stop, refusedOnce, badWrite>>

Retry ==
  /\ op = "needs_owner"
  /\ op' = "running" /\ stop' = "none"
  /\ UNCHANGED <<locV, locS, oldRecord, scopeOK, readable, conflict, pending, slot, badLand, landedWith,
                 refusedOnce, folder, badWrite>>

\* The owner and PikPak: rename, move or put back A, change the rules,
\* lose and regain a read, drop or take away a twin or a subtitle.
World ==
  /\ op # "committed"
  /\ \/ scopeOK' = ~scopeOK /\ UNCHANGED <<readable, conflict>>
     \/ readable' = ~readable /\ UNCHANGED <<scopeOK, conflict>>
     \/ \E c \in Conflicts : conflict' = conflict \cup {c} /\ UNCHANGED <<scopeOK, readable>>
     \/ \E c \in conflict : conflict' = conflict \ {c} /\ UNCHANGED <<scopeOK, readable>>
  /\ UNCHANGED <<locV, locS, oldRecord, op, stop, pending, slot, badLand, landedWith, refusedOnce, folder,
                 badWrite>>

Next == Write \/ Land \/ Retry \/ World

\* Rules.
InApprovedScope == ~badLand
NoKnownConflictAtLanding == landedWith = {}
OnlyThePickedVideoMoves == locS = "inbox" /\ oldRecord = "kept"
SlotPlaysThePlacedVideo == slot = "V" => locV = "season"
EveryWriteChecked == ~badWrite

\* Witnesses: each fails when the behaviour it names is reachable.
NeverRetriedToCommit == ~(refusedOnce /\ op = "committed")
NeverStopsForScope == stop # "scope"
NeverStopsForConflict == stop # "conflict"
NeverStopsForNoScope == stop # "noscope"
NeverStopsBeforeTheFolder == ~(stop \in {"scope", "conflict"} /\ ~folder)
=============================================================================
