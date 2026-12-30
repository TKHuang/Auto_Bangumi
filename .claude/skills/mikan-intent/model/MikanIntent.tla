---------------------------- MODULE MikanIntent ----------------------------
(***************************************************************************)
(* The owner's subscribe and unsubscribe of two subgroups of one Mikan     *)
(* show from the WebUI, against a lost answer, a restart at any step, the  *)
(* login, and a card that changes meanwhile                                *)
(* (backend/src/module/services/subscription.py).                          *)
(*                                                                         *)
(*   Click      the owner clicks; the request reaches AutoBangumi          *)
(*   Ask        its queue turn writes the command (`_ask`,                 *)
(*              MikanCommandRepository.open): the login id, the subgroup,  *)
(*              what is wanted, the card as the owner saw it. It takes the *)
(*              place of the open command of the same subgroup and keeps   *)
(*              that one's sent_at                                         *)
(*   Send       `_send`: marks it sent and POSTs, one request of the show  *)
(*              at a time (`_one_show`). Refused when a newer command took *)
(*              its place or the login is another one                      *)
(*   Apply      Mikan does it, maybe long after the client stopped waiting *)
(*   Vanish     the POST never reaches Mikan                               *)
(*   Answer     {"success": true} is back                                  *)
(*   Lose       no answer, or not that one: nobody knows                   *)
(*   Local      `_do_here`: the local half, one queue turn that also       *)
(*              deletes the command (LocalHalf below)                      *)
(*   Look       `finish_commands` reads, fresh and under the command's own *)
(*              login, what Mikan subscribes now. A page that does not say *)
(*              it is no step: the command waits                           *)
(*   Conclude   `_finish`: the wanted state is the local half; the other   *)
(*              one, long enough after the send, ends the command          *)
(*   Age        NEVER_DONE_AFTER passed: no POST of it is still on its way *)
(*   Restart    the process dies: every request and look is gone           *)
(*                                                                         *)
(* Each switch is one rule; the config named after it turns it off.        *)
(*                                                                         *)
(* Agree is the point of it: once nothing is open for a subgroup, Mikan    *)
(* and its card say the same. `apart` marks where the rules themselves     *)
(* leave the two sides different, which the Mikan page shows as out of     *)
(* sync; NeverApart lists that they exist:                                 *)
(*   - the card or the login changed meanwhile, so nothing local changes;  *)
(*   - Mikan did the older of two choices and never the newer one;         *)
(*   - Mikan does an older choice, whose answer was lost, after the look   *)
(*     that finished the newer one.                                        *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    CommandKept,       \* the command is a row; FALSE: it lived in the request
    PerSubgroup,       \* a newer choice replaces those of its subgroup only
    SendWindow,        \* "Mikan never did it" only once no POST can be on its way
    TargetSerialized,  \* the POSTs of one show run one at a time (_one_show)
    LoginChecked,      \* the local half checks the login inside its queue turn
    CardChecked,       \* it checks the card's identity and version; FALSE: its id
    ArrivalOrder,      \* the turns that write commands run in the order of the clicks
    IdsReused,         \* SQLite hands a deleted card's id to the next card
    MaxReqs,
    MaxRestarts,
    MaxLogins,
    MaxChanges

Subs == {1, 2}
Kinds == {"sub", "unsub"}
Phases == {"clicked", "asked", "sending", "answered", "done"}

VARIABLES
    remote,       \* what Mikan holds, by subgroup
    cards,        \* each subgroup's card: id, gen (which card it really is), ver, on
    login,        \* the login id: new with every login the owner makes
    loggedIn,
    cmds,         \* the open commands
    reqs,         \* the requests, in the order of the clicks
    look,         \* the finisher's look at Mikan: the command's request, or 0
    restarts,
    changes,
    apart,        \* by subgroup: the rules left the two sides different
    wrongLogin,   \* ghost: a local half ran under another login
    wrongCard,    \* ghost: a local half changed a card the owner did not see
    overrun       \* ghost: a local half ran after a newer opposite choice

vars == <<remote, cards, login, loggedIn, cmds, reqs, look, restarts, changes,
          apart, wrongLogin, wrongCard, overrun>>
ghosts == <<wrongLogin, wrongCard, overrun>>

NoLook == [req |-> 0, saw |-> "sub", sure |-> FALSE]

Init ==
    /\ remote \in [Subs -> Kinds]
    /\ cards = [s \in Subs |-> [id |-> s, gen |-> 1, ver |-> 1, on |-> remote[s] = "sub"]]
    /\ login = 1
    /\ loggedIn = TRUE
    /\ cmds = {}
    /\ reqs = << >>
    /\ look = NoLook
    /\ restarts = 0
    /\ changes = 0
    /\ apart = [s \in Subs |-> FALSE]
    /\ wrongLogin = FALSE
    /\ wrongCard = FALSE
    /\ overrun = FALSE

Reqs == 1..Len(reqs)
Open(n) == \E c \in cmds : c.req = n
Cmd(n) == CHOOSE c \in cmds : c.req = n
Running(n) == reqs[n].phase \in {"asked", "sending", "answered"}
Usable(c) == loggedIn /\ c.login = login
\* j was asked after i, for the same subgroup.
Newer(j, i) == reqs[j].sub = reqs[i].sub /\ reqs[j].turn > reqs[i].turn

Click(s, kind) ==
    /\ Len(reqs) < MaxReqs
    /\ reqs' = Append(reqs, [sub |-> s, kind |-> kind, phase |-> "clicked", post |-> "none", turn |-> 0])
    /\ UNCHANGED <<remote, cards, login, loggedIn, cmds, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Ask(i) ==
    LET r == reqs[i]
        replaced == {c \in cmds : PerSubgroup => c.sub = r.sub}
        sentBefore == IF \E c \in replaced : c.sent = "recent" THEN "recent"
                      ELSE IF \E c \in replaced : c.sent = "old" THEN "old" ELSE "no"
        turn == Cardinality({j \in Reqs : reqs[j].turn > 0}) + 1 IN
    /\ r.phase = "clicked"
    /\ ArrivalOrder => \A j \in 1..(i - 1) : reqs[j].phase # "clicked"
    /\ IF loggedIn
       THEN /\ reqs' = [reqs EXCEPT ![i].phase = "asked", ![i].turn = turn]
            /\ cmds' = (cmds \ replaced) \cup
                  {[req |-> i, sub |-> r.sub, kind |-> r.kind, login |-> login,
                    id |-> cards[r.sub].id, gen |-> cards[r.sub].gen, ver |-> cards[r.sub].ver,
                    sent |-> sentBefore, took |-> sentBefore # "no"]}
       ELSE /\ reqs' = [reqs EXCEPT ![i].phase = "done"]
            /\ UNCHANGED cmds
    /\ UNCHANGED <<remote, cards, login, loggedIn, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Send(i) ==
    /\ reqs[i].phase = "asked"
    /\ TargetSerialized => \A j \in Reqs : reqs[j].phase # "sending"
    /\ IF ~Open(i)
       THEN reqs' = [reqs EXCEPT ![i].phase = "done"] /\ UNCHANGED cmds
       ELSE LET c == Cmd(i) IN
            IF Usable(c)
            THEN /\ reqs' = [reqs EXCEPT ![i].phase = "sending", ![i].post = "flying"]
                 /\ cmds' = (cmds \ {c}) \cup {[c EXCEPT !.sent = "recent"]}
            ELSE \* Surely not sent. An older send it took over stays open.
                 /\ reqs' = [reqs EXCEPT ![i].phase = "done"]
                 /\ cmds' = IF c.took THEN cmds ELSE cmds \ {c}
    /\ UNCHANGED <<remote, cards, login, loggedIn, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

\* Mikan does the POSTs of one show in the order they were sent, once the
\* client no longer waits for the older one.
Apply(i) ==
    LET s == reqs[i].sub IN
    /\ reqs[i].post = "flying"
    /\ remote' = [remote EXCEPT ![s] = reqs[i].kind]
    /\ reqs' = [j \in Reqs |->
          IF j = i THEN [reqs[j] EXCEPT !.post = "applied"]
          ELSE IF Newer(i, j) /\ reqs[j].phase = "done" /\ reqs[j].post = "flying"
               THEN [reqs[j] EXCEPT !.post = "gone"]
               ELSE reqs[j]]
    /\ apart' = [apart EXCEPT ![s] = @ \/
          (/\ reqs[i].phase = "done"
           /\ \E j \in Reqs : Newer(j, i) /\ reqs[j].phase = "done" /\ ~Open(j))]
    /\ UNCHANGED <<cards, login, loggedIn, cmds, look, restarts, changes>>
    /\ UNCHANGED ghosts

Vanish(i) ==
    /\ reqs[i].post = "flying"
    /\ reqs' = [reqs EXCEPT ![i].post = "gone"]
    /\ UNCHANGED <<remote, cards, login, loggedIn, cmds, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Answer(i) ==
    /\ reqs[i].phase = "sending" /\ reqs[i].post = "applied"
    /\ reqs' = [reqs EXCEPT ![i].phase = "answered"]
    /\ UNCHANGED <<remote, cards, login, loggedIn, cmds, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Lose(i) ==
    /\ reqs[i].phase = "sending"
    /\ reqs' = [reqs EXCEPT ![i].phase = "done"]
    /\ cmds' = IF CommandKept THEN cmds ELSE {c \in cmds : c.req # i}
    /\ UNCHANGED <<remote, cards, login, loggedIn, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

\* The turn of the local half of request n's command (`_do_here`): act, or
\* change nothing local; the command goes either way. `late`: Mikan did an
\* abandoned older choice since the look this rests on.
LocalHalf(n, late) ==
    IF ~Open(n) THEN UNCHANGED <<cmds, cards, apart>> /\ UNCHANGED ghosts ELSE
    LET c == Cmd(n)
        card == cards[c.sub]
        seen == c.id = card.id /\ c.gen = card.gen /\ c.ver = card.ver
        found == IF CardChecked THEN seen ELSE c.id = card.id
        leave(differ) == /\ apart' = [apart EXCEPT ![c.sub] = differ]
                         /\ UNCHANGED cards /\ UNCHANGED ghosts IN
    /\ cmds' = cmds \ {c}
    /\ IF LoginChecked /\ ~Usable(c) THEN leave(TRUE)
       ELSE IF c.kind = "sub" /\ card.on THEN leave(late)   \* nothing to bring back
       ELSE IF ~found THEN leave(TRUE)
       ELSE /\ cards' = [cards EXCEPT ![c.sub].on = (c.kind = "sub"), ![c.sub].ver = @ + 1]
            /\ apart' = [apart EXCEPT ![c.sub] = late]
            /\ wrongLogin' = (wrongLogin \/ ~Usable(c))
            /\ wrongCard' = (wrongCard \/ ~seen)
            /\ overrun' = (overrun \/
                  \E j \in (n + 1)..Len(reqs) :
                      reqs[j].turn > 0 /\ reqs[j].sub = c.sub /\ reqs[j].kind # c.kind)

Local(i) ==
    /\ reqs[i].phase = "answered"
    /\ LocalHalf(i, FALSE)
    /\ reqs' = [reqs EXCEPT ![i].phase = "done"]
    /\ UNCHANGED <<remote, login, loggedIn, look, restarts, changes>>

Look ==
    /\ look.req = 0
    /\ \E c \in cmds :
          /\ Usable(c) /\ ~Running(c.req)
          /\ look' = [req |-> c.req, saw |-> remote[c.sub], sure |-> SendWindow => c.sent # "recent"]
    /\ UNCHANGED <<remote, cards, login, loggedIn, cmds, reqs, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Conclude ==
    /\ look.req # 0
    /\ look' = NoLook
    /\ IF look.saw = reqs[look.req].kind
       THEN LocalHalf(look.req, remote[reqs[look.req].sub] # look.saw)
       ELSE IF look.sure /\ Open(look.req)
       THEN LET c == Cmd(look.req) IN
            /\ cmds' = cmds \ {c}
            /\ apart' = [apart EXCEPT ![c.sub] = @ \/ c.took]
            /\ UNCHANGED cards /\ UNCHANGED ghosts
       ELSE UNCHANGED <<cmds, cards, apart>> /\ UNCHANGED ghosts
    /\ UNCHANGED <<remote, login, loggedIn, reqs, restarts, changes>>

Age ==
    /\ \E c \in cmds :
          /\ c.sent = "recent"
          /\ \A i \in Reqs : reqs[i].sub = c.sub => reqs[i].post # "flying"
          /\ cmds' = (cmds \ {c}) \cup {[c EXCEPT !.sent = "old"]}
    /\ UNCHANGED <<remote, cards, login, loggedIn, reqs, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Restart ==
    /\ restarts < MaxRestarts
    /\ restarts' = restarts + 1
    /\ reqs' = [i \in Reqs |-> [reqs[i] EXCEPT !.phase = "done"]]
    /\ look' = NoLook
    /\ cmds' = IF CommandKept THEN cmds ELSE {}
    /\ UNCHANGED <<remote, cards, login, loggedIn, changes, apart>>
    /\ UNCHANGED ghosts

Logout ==
    /\ loggedIn /\ login < MaxLogins
    /\ loggedIn' = FALSE
    /\ UNCHANGED <<remote, cards, login, cmds, reqs, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Login ==
    /\ login < MaxLogins
    /\ loggedIn' = TRUE /\ login' = login + 1
    /\ UNCHANGED <<remote, cards, cmds, reqs, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

\* Another tab edits the card (another feed, new torrents).
Edit(s) ==
    /\ changes < MaxChanges
    /\ changes' = changes + 1
    /\ cards' = [cards EXCEPT ![s].ver = @ + 1]
    /\ UNCHANGED <<remote, login, loggedIn, cmds, reqs, look, restarts, apart>>
    /\ UNCHANGED ghosts

\* The owner deletes the card, and another one is made in its place. No
\* choice on Mikan made that one, so it says nothing about Mikan until one
\* of its subgroup is finished.
Replace(s) ==
    /\ changes < MaxChanges
    /\ changes' = changes + 1
    /\ cards' = [cards EXCEPT ![s] =
          [id |-> IF IdsReused THEN @.id ELSE @.id + Cardinality(Subs), gen |-> @.gen + 1, ver |-> 1, on |-> TRUE]]
    /\ apart' = [apart EXCEPT ![s] = TRUE]
    /\ UNCHANGED <<remote, login, loggedIn, cmds, reqs, look, restarts>>
    /\ UNCHANGED ghosts

Next ==
    \/ \E s \in Subs, kind \in Kinds : Click(s, kind)
    \/ \E i \in Reqs : Ask(i) \/ Send(i) \/ Apply(i) \/ Vanish(i) \/ Answer(i) \/ Lose(i) \/ Local(i)
    \/ Look \/ Conclude \/ Age
    \/ Restart \/ Logout \/ Login
    \/ \E s \in Subs : Edit(s) \/ Replace(s)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ remote \in [Subs -> Kinds]
    /\ login \in 1..MaxLogins
    /\ \A i \in Reqs : reqs[i].phase \in Phases /\ reqs[i].kind \in Kinds
    /\ \A c \in cmds : c.sent \in {"no", "recent", "old"}
    /\ \A c, d \in cmds : c.sub = d.sub => c = d

\* Nothing of the subgroup is under way anywhere, and nothing is listed as open.
Quiet(s) ==
    /\ \A i \in Reqs : reqs[i].sub = s => reqs[i].phase = "done" /\ reqs[i].post # "flying"
    /\ \A c \in cmds : c.sub # s

\* Rules.
\* With nothing open, Mikan and the card agree, but for the marked cases.
Agree == \A s \in Subs : Quiet(s) /\ ~apart[s] => cards[s].on = (remote[s] = "sub")
\* A local half runs only under the login the owner asked it with.
NoWrongLogin == ~wrongLogin
\* It changes only the card the owner saw, as they saw it.
NoUnseenCardChanged == ~wrongCard
\* It never runs after a newer opposite choice of the owner.
LastClickHonored == ~overrun
\* Known not to hold: the marked cases exist (see the header).
NeverApart == \A s \in Subs : Quiet(s) => cards[s].on = (remote[s] = "sub")
=============================================================================
