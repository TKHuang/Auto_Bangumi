---------------------------- MODULE MikanIntent ----------------------------
(***************************************************************************)
(* The owner's subscribe and unsubscribe of one Mikan show from the        *)
(* WebUI, against the login (its epoch), the order Mikan answers in, and   *)
(* a card replaced by another one meanwhile.                               *)
(*                                                                         *)
(* A request takes the login's epoch and a new intent version when it     *)
(* arrives (subscription._Ticket, _Intent.new), is sent to Mikan           *)
(* (unsubscribe_bangumi / subscribe_bangumi), and then takes its local     *)
(* step in a queue turn (_act_for_account: bury the card and delete its    *)
(* files; mikan_subscribe: revive it).                                     *)
(*                                                                         *)
(* The switches are the round-4 and round-5 fixes; each FALSE (TRUE for           *)
(* IdsReused) is the code before it, kept as a counterexample config.      *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    TargetSerialized,     \* the requests of one show run one at a time (_one_show)
    IntentVersion,        \* a request older than the latest leaves local alone
    EpochRecheckInQueue,  \* the local step checks the login inside its queue turn
    IdsReused,            \* SQLite hands a deleted card's id to the next card
    IntentAtArrival       \* the intent version is taken before the request's first await

MaxReqs == 2
MaxEpoch == 2

VARIABLES
    remote,       \* what Mikan holds: "sub" or "unsub"
    epoch,        \* the login's epoch (every login and logout changes it)
    loggedIn,
    latest,       \* the newest intent version handed out
    reqs,         \* the requests, in arrival order
    card,         \* the show's card: id, gen (which card it really is), buried, files
    nextId,
    replaced,     \* the card was deleted and another one made (once)
    staleDelete,  \* ghost: files deleted for a request Mikan or the login overtook
    wrongDelete,  \* ghost: files deleted of a card the request was not about
    overrun       \* ghost: files deleted though the owner clicked subscribe after it

vars == <<remote, epoch, loggedIn, latest, reqs, card, nextId, replaced, staleDelete, wrongDelete, overrun>>

Kinds == {"sub", "unsub"}
Phases == {"waiting", "answered", "done"}

Init ==
    /\ remote = "sub"
    /\ epoch = 0
    /\ loggedIn = TRUE
    /\ latest = 0
    /\ reqs = << >>
    /\ card = [id |-> 1, gen |-> 1, buried |-> FALSE, files |-> TRUE]
    /\ nextId = 2
    /\ replaced = FALSE
    /\ staleDelete = FALSE
    /\ wrongDelete = FALSE
    /\ overrun = FALSE

TypeOK ==
    /\ remote \in Kinds
    /\ epoch \in 0..MaxEpoch
    /\ loggedIn \in BOOLEAN
    /\ latest \in 0..MaxReqs
    /\ \A i \in 1..Len(reqs) : reqs[i].phase \in Phases /\ reqs[i].kind \in Kinds
    /\ card.buried \in BOOLEAN /\ card.files \in BOOLEAN

InFlight(i) == reqs[i].phase = "answered"

\* The owner clicks subscribe or unsubscribe for the card shown now. With
\* IntentAtArrival it takes its intent version at once (`_arrived()` on
\* the first line); without, later (`Take`), after an await another
\* request may pass.
Ask(kind) ==
    /\ Len(reqs) < MaxReqs
    /\ loggedIn
    /\ latest' = IF IntentAtArrival THEN latest + 1 ELSE latest
    /\ reqs' = Append(reqs, [kind |-> kind, phase |-> "waiting",
                             ver |-> IF IntentAtArrival THEN latest + 1 ELSE 0,
                             ep |-> epoch, target |-> card.id, gen |-> card.gen])
    /\ UNCHANGED <<remote, epoch, loggedIn, card, nextId, replaced, staleDelete, wrongDelete, overrun>>

\* The code before round 5: the version was handed out after an await.
Take(i) ==
    /\ reqs[i].ver = 0
    /\ latest' = latest + 1
    /\ reqs' = [reqs EXCEPT ![i].ver = latest + 1]
    /\ UNCHANGED <<remote, epoch, loggedIn, card, nextId, replaced, staleDelete, wrongDelete, overrun>>

\* Mikan receives the request and applies it; its answer comes back later.
\* Refused before sending when the login changed or a newer request came.
Send(i) ==
    /\ reqs[i].phase = "waiting" /\ reqs[i].ver > 0
    /\ TargetSerialized => ~\E j \in 1..Len(reqs) : InFlight(j)
    /\ IF (IntentVersion /\ reqs[i].ver # latest) \/ reqs[i].ep # epoch \/ ~loggedIn
       THEN /\ reqs' = [reqs EXCEPT ![i].phase = "done"]
            /\ UNCHANGED remote
       ELSE /\ remote' = reqs[i].kind
            /\ reqs' = [reqs EXCEPT ![i].phase = "answered"]
    /\ UNCHANGED <<epoch, loggedIn, latest, card, nextId, replaced, staleDelete, wrongDelete, overrun>>

Done(i) == reqs' = [reqs EXCEPT ![i].phase = "done"]

\* The answer is back; the local step runs in its queue turn.
Local(i) ==
    LET r == reqs[i] IN
    /\ r.phase = "answered"
    /\ IF (EpochRecheckInQueue /\ (r.ep # epoch \/ ~loggedIn))
          \/ (IntentVersion /\ r.ver # latest)
          \/ card.id # r.target
       THEN /\ Done(i)
            /\ UNCHANGED <<card, staleDelete, wrongDelete, overrun>>
       ELSE IF r.kind = "unsub"
            THEN /\ card' = [card EXCEPT !.buried = TRUE, !.files = FALSE]
                 /\ staleDelete' = (staleDelete \/ (card.files /\ (remote # "unsub" \/ r.ep # epoch)))
                 /\ wrongDelete' = (wrongDelete \/ (card.files /\ card.gen # r.gen))
                 /\ overrun' = (overrun \/ (card.files /\
                                 \E j \in (i + 1)..Len(reqs) : reqs[j].kind = "sub"))
                 /\ Done(i)
            ELSE /\ card' = [card EXCEPT !.buried = FALSE, !.files = TRUE]
                 /\ Done(i)
                 /\ UNCHANGED <<staleDelete, wrongDelete, overrun>>
    /\ UNCHANGED <<remote, epoch, loggedIn, latest, nextId, replaced>>

Logout ==
    /\ loggedIn /\ epoch < MaxEpoch
    /\ loggedIn' = FALSE /\ epoch' = epoch + 1
    /\ UNCHANGED <<remote, latest, reqs, card, nextId, replaced, staleDelete, wrongDelete, overrun>>

Login ==
    /\ ~loggedIn /\ epoch < MaxEpoch
    /\ loggedIn' = TRUE /\ epoch' = epoch + 1
    /\ UNCHANGED <<remote, latest, reqs, card, nextId, replaced, staleDelete, wrongDelete, overrun>>

\* The owner deletes the card and a pending resolve or a subscribe of
\* another show makes a new one, with files of its own.
Replace ==
    /\ ~replaced
    /\ replaced' = TRUE
    /\ card' = [id |-> IF IdsReused THEN card.id ELSE nextId, gen |-> card.gen + 1,
                buried |-> FALSE, files |-> TRUE]
    /\ nextId' = nextId + 1
    /\ UNCHANGED <<remote, epoch, loggedIn, latest, reqs, staleDelete, wrongDelete, overrun>>

Next ==
    \/ \E k \in Kinds : Ask(k)
    \/ \E i \in 1..Len(reqs) : Take(i) \/ Send(i) \/ Local(i)
    \/ Logout \/ Login \/ Replace

Spec == Init /\ [][Next]_vars

\* Rules.
\* Files go only for an unsubscribe Mikan still holds, under the login that sent it.
NoStaleDelete == ~staleDelete
\* Files go only of the card the owner asked about.
NoWrongCardDeleted == ~wrongDelete
\* Files never go for an unsubscribe the owner followed with a subscribe.
LastClickHonored == ~overrun
=============================================================================
