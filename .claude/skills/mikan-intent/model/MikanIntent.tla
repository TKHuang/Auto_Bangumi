---------------------------- MODULE MikanIntent ----------------------------
(***************************************************************************)
(* The owner's subscribe and unsubscribe of two subgroups of one Mikan     *)
(* show from the WebUI, against a lost answer, a request that arrives      *)
(* late, a restart at any step, the login, and a card that changes         *)
(* meanwhile (backend/src/module/services/subscription.py).                *)
(*                                                                         *)
(*   Click      the owner clicks; the request reaches AutoBangumi          *)
(*   Ask        its queue turn writes the command (`_ask`,                 *)
(*              MikanCommandRepository.open): the login id, the subgroup,  *)
(*              what is wanted, the card as the owner saw it. The open     *)
(*              command of the same subgroup is over                       *)
(*   Send       `_send`: marks it sent and POSTs, one request of the show  *)
(*              at a time (`_one_show`). Refused when a newer command took *)
(*              its place or the login is another one                      *)
(*   Apply      Mikan does it, maybe long after the client stopped waiting *)
(*              and after a newer one                                      *)
(*   Vanish     the POST never reaches Mikan                               *)
(*   Answer     {"success": true} is back; the command says so             *)
(*   Lose       no answer, or not that one: nobody knows                   *)
(*   Check      `_do_here` begins: its queue turn reads the login          *)
(*   Local      that turn commits: the local half, and the command is over *)
(*              or waits in force (LocalHalf below)                        *)
(*   Look       `finish_commands` reads, fresh and under the command's own *)
(*              login, what Mikan subscribes now. A page that does not say *)
(*              it is no step: the command waits                           *)
(*   Conclude   `_finish`: the wanted state is the local half. The other   *)
(*              one, once no POST can arrive any more: with an older       *)
(*              opposite POST the command is sent again, else it is over   *)
(*   Age        NEVER_DONE_AFTER passed: a POST is no longer on its way    *)
(*   Sweep      `forget_requests`                                          *)
(*   Dismiss    `stop_following`: the owner takes a command whose login    *)
(*              does not work any more, or that is open for long, off the  *)
(*              list. The model has no time, so "for long" is any moment   *)
(*   Restart    the process dies: every request and look is gone           *)
(*                                                                         *)
(* A command that is over stays as a row while its POST may still arrive,  *)
(* and, when Mikan did it but its local half never ran, while the newer    *)
(* one that took its place is open.                                        *)
(*                                                                         *)
(* Each switch is one rule; the config named after it turns it off.        *)
(*                                                                         *)
(* Agree is the point of it: once nothing is open for a subgroup, Mikan    *)
(* and its card say the same. `apart` marks where the rules themselves     *)
(* leave the two sides different, which the Mikan page shows as out of     *)
(* sync; NeverApart lists that they exist: the card or the login changed   *)
(* meanwhile, so nothing local changes; the owner took the command off the *)
(* list; or Mikan left a subgroup of a show the owner unsubscribed whole.  *)
(*                                                                         *)
(* A subgroup in Beside stands for a whole show with another subgroup of   *)
(* it subscribed: without the whole show, its page says "partly". One in   *)
(* Silent is on no page of Mikan any more, or Mikan never answers for it.  *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    CommandKept,       \* the command is a row; FALSE: it lived in the request
    PerSubgroup,       \* a newer choice replaces those of its subgroup only
    SendWindow,        \* Mikan's state decides only once no POST can be on its way
    LateKept,          \* a command that is over stays while its POST may arrive, and a
                       \* newer opposite one waits for it; FALSE: it was forgotten
    TargetSerialized,  \* the POSTs of one show run one at a time (_one_show)
    LoginChecked,      \* the local half checks the login inside its queue turn
    LoginOrdered,      \* a login or a logout is saved in a queue turn of its own
    PartlyTold,        \* the finisher reads "partly" as what it is; FALSE: as a page
                       \* that does not say
    Dismissable,       \* the owner can take a command of a dead login off the list
    LongDismissable,   \* and one that is open for long, although its login works
    Beside,            \* see above
    Silent,            \* see above
    CardChecked,       \* it checks the card's identity and version; FALSE: its id
    ArrivalOrder,      \* the turns that write commands run in the order of the clicks
    IdsReused,         \* SQLite hands a deleted card's id to the next card
    MaxReqs,
    MaxRestarts,
    MaxLogins,
    MaxChanges

Subs == {1, 2}
Kinds == {"sub", "unsub"}
Phases == {"clicked", "asked", "sending", "answered", "turn", "done"}

VARIABLES
    remote,       \* what Mikan holds, by subgroup
    cards,        \* each subgroup's card: id, gen (which card it really is), ver, on
    login,        \* the login id: new with every login the owner makes
    loggedIn,
    cmds,         \* the commands: "asked", "there" (Mikan said it did it), "force"
                  \* (done here, waits) or "over"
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

NoLook == [req |-> 0, saw |-> "sub", calm |-> FALSE, sure |-> FALSE]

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
IsOpen(c) == c.state # "over"
Open(n) == \E c \in cmds : c.req = n /\ IsOpen(c)
Cmd(n) == CHOOSE c \in cmds : c.req = n
Saw(s) == IF remote[s] = "unsub" /\ s \in Beside THEN "partly" ELSE remote[s]
Running(n) == reqs[n].phase \in {"asked", "sending", "answered", "turn"}
Usable(c) == loggedIn /\ c.login = login
CanLook(c) == Usable(c) /\ c.sub \notin Silent /\ (PartlyTold \/ Saw(c.sub) # "partly")
CanDismiss(c) == Dismissable /\ (LongDismissable \/ ~Usable(c))
\* The turn of a local half is open: no other queue turn runs.
QueueBusy == \E i \in Reqs : reqs[i].phase = "turn"

\* What is left of a command that ends: a row while its POST may still arrive.
Ended(c) == IF LateKept /\ c.sent # "no" THEN {[c EXCEPT !.state = "over"]} ELSE {}
Replaced(c) == IF LateKept /\ c.state = "there" THEN {[c EXCEPT !.state = "over"]} ELSE Ended(c)
Older(c) == {d \in cmds : ~IsOpen(d) /\ d.sub = c.sub}
Opposite(c) == {d \in Older(c) : d.kind # c.kind}
Recent(S) == \E d \in S : d.sent = "recent"

Click(s, kind) ==
    /\ Len(reqs) < MaxReqs
    /\ reqs' = Append(reqs, [sub |-> s, kind |-> kind, phase |-> "clicked", post |-> "none", turn |-> 0,
                             calm |-> FALSE, ok |-> FALSE])
    /\ UNCHANGED <<remote, cards, login, loggedIn, cmds, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Ask(i) ==
    LET r == reqs[i]
        overlaps(c) == PerSubgroup => c.sub = r.sub
        replaced == {c \in cmds : IsOpen(c) /\ overlaps(c)}
        left == (cmds \ replaced) \cup UNION {Replaced(c) : c \in replaced}
        first == ~(replaced # {} /\ \E c \in left : ~IsOpen(c) /\ overlaps(c))
        turn == Cardinality({j \in Reqs : reqs[j].turn > 0}) + 1 IN
    /\ r.phase = "clicked" /\ ~QueueBusy
    /\ ArrivalOrder => \A j \in 1..(i - 1) : reqs[j].phase # "clicked"
    /\ IF loggedIn
       THEN /\ reqs' = [reqs EXCEPT ![i].phase = "asked", ![i].turn = turn]
            /\ cmds' = left \cup
                  {[req |-> i, sub |-> r.sub, kind |-> r.kind, login |-> login,
                    id |-> cards[r.sub].id, gen |-> cards[r.sub].gen, ver |-> cards[r.sub].ver,
                    sent |-> "no", first |-> first, state |-> "asked"]}
       ELSE /\ reqs' = [reqs EXCEPT ![i].phase = "done"]
            /\ UNCHANGED cmds
    /\ UNCHANGED <<remote, cards, login, loggedIn, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Send(i) ==
    /\ reqs[i].phase = "asked" /\ ~QueueBusy
    /\ TargetSerialized => \A j \in Reqs : reqs[j].phase # "sending"
    /\ IF ~Open(i)
       THEN reqs' = [reqs EXCEPT ![i].phase = "done"] /\ UNCHANGED cmds
       ELSE LET c == Cmd(i) IN
            IF Usable(c)
            THEN /\ reqs' = [reqs EXCEPT ![i].phase = "sending", ![i].post = "flying",
                                         ![i].calm = SendWindow => ~Recent(Opposite(c))]
                 /\ cmds' = (cmds \ {c}) \cup {[c EXCEPT !.sent = "recent"]}
            ELSE \* Surely not sent. What an older one did stays unknown.
                 /\ reqs' = [reqs EXCEPT ![i].phase = "done"]
                 /\ cmds' = (cmds \ {c}) \cup (IF c.first THEN {} ELSE {[c EXCEPT !.sent = "no"]})
    /\ UNCHANGED <<remote, cards, login, loggedIn, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Apply(i) ==
    /\ reqs[i].post = "flying"
    /\ remote' = [remote EXCEPT ![reqs[i].sub] = reqs[i].kind]
    /\ reqs' = [reqs EXCEPT ![i].post = "applied"]
    /\ UNCHANGED <<cards, login, loggedIn, cmds, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Vanish(i) ==
    /\ reqs[i].post = "flying"
    /\ reqs' = [reqs EXCEPT ![i].post = "gone"]
    /\ UNCHANGED <<remote, cards, login, loggedIn, cmds, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Answer(i) ==
    /\ reqs[i].phase = "sending" /\ reqs[i].post = "applied" /\ ~QueueBusy
    /\ reqs' = [reqs EXCEPT ![i].phase = "answered"]
    /\ cmds' = {IF c.req # i THEN c
                ELSE [c EXCEPT !.sent = "no", !.state = IF @ = "asked" THEN "there" ELSE @] : c \in cmds}
    /\ UNCHANGED <<remote, cards, login, loggedIn, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Lose(i) ==
    /\ reqs[i].phase = "sending"
    /\ reqs' = [reqs EXCEPT ![i].phase = "done"]
    /\ cmds' = IF CommandKept THEN cmds ELSE {c \in cmds : c.req # i}
    /\ UNCHANGED <<remote, cards, login, loggedIn, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

\* The turn of the local half of request n's command (`_do_here`): act, or
\* change nothing local. `ok`: the login it read is the command's. `calm`: no
\* older opposite POST can have come after Mikan did this one; else the
\* command stays in force until Mikan was read again.
LocalHalf(n, ok, calm) ==
    IF ~Open(n) THEN UNCHANGED <<cmds, cards, apart>> /\ UNCHANGED ghosts ELSE
    LET c == Cmd(n)
        card == cards[c.sub]
        seen == c.id = card.id /\ c.gen = card.gen /\ c.ver = card.ver
        found == IF CardChecked THEN seen ELSE c.id = card.id
        rest == cmds \ {c}
        settled == rest \cup (IF calm \/ ~LateKept THEN Ended(c) ELSE {[c EXCEPT !.state = "force"]})
        giveUp == /\ cmds' = rest \cup Ended(c)
                  /\ apart' = [apart EXCEPT ![c.sub] = TRUE]
                  /\ UNCHANGED cards /\ UNCHANGED ghosts IN
    IF c.state = "force" THEN cmds' = settled /\ UNCHANGED <<cards, apart>> /\ UNCHANGED ghosts
    ELSE IF ~ok THEN giveUp
    ELSE IF c.kind = "sub" /\ card.on   \* nothing to bring back
    THEN /\ cmds' = settled /\ apart' = [apart EXCEPT ![c.sub] = FALSE]
         /\ UNCHANGED cards /\ UNCHANGED ghosts
    ELSE IF ~found THEN giveUp
    ELSE /\ cmds' = settled
         /\ cards' = [cards EXCEPT ![c.sub].on = (c.kind = "sub"), ![c.sub].ver = @ + 1]
         /\ apart' = [apart EXCEPT ![c.sub] = FALSE]
         /\ wrongLogin' = (wrongLogin \/ ~Usable(c))
         /\ wrongCard' = (wrongCard \/ ~seen)
         /\ overrun' = (overrun \/
               \E j \in (n + 1)..Len(reqs) :
                   reqs[j].turn > 0 /\ reqs[j].sub = c.sub /\ reqs[j].kind # c.kind)

Check(i) ==
    /\ reqs[i].phase = "answered" /\ ~QueueBusy
    /\ reqs' = [reqs EXCEPT ![i].phase = "turn",
                            ![i].ok = (LoginChecked /\ Open(i)) => Usable(Cmd(i))]
    /\ UNCHANGED <<remote, cards, login, loggedIn, cmds, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Local(i) ==
    /\ reqs[i].phase = "turn"
    /\ LocalHalf(i, reqs[i].ok, reqs[i].calm)
    /\ reqs' = [reqs EXCEPT ![i].phase = "done"]
    /\ UNCHANGED <<remote, login, loggedIn, look, restarts, changes>>

Look ==
    /\ look.req = 0
    /\ \E c \in cmds :
          /\ IsOpen(c) /\ ~Running(c.req) /\ CanLook(c)
          /\ look' = [req |-> c.req, saw |-> Saw(c.sub),
                      calm |-> SendWindow => ~Recent(Opposite(c)),
                      sure |-> SendWindow => ~Recent(Older(c) \cup {c})]
    /\ UNCHANGED <<remote, cards, login, loggedIn, cmds, reqs, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Conclude ==
    /\ look.req # 0 /\ ~QueueBusy
    /\ look' = NoLook
    /\ IF ~Open(look.req) THEN UNCHANGED <<cmds, cards, apart, reqs>> /\ UNCHANGED ghosts ELSE
       LET c == Cmd(look.req) IN
       IF look.saw = c.kind
       THEN LocalHalf(c.req, LoginChecked => Usable(c), look.calm) /\ UNCHANGED reqs
       ELSE IF ~look.sure THEN UNCHANGED <<cmds, cards, apart, reqs>> /\ UNCHANGED ghosts
       ELSE IF Opposite(c) # {}
       THEN \* Mikan may have done the older one last: ask again.
            /\ reqs' = [reqs EXCEPT ![c.req].phase = "asked"]
            /\ cmds' = (cmds \ {c}) \cup {[c EXCEPT !.first = FALSE]}
            /\ UNCHANGED <<cards, apart>> /\ UNCHANGED ghosts
       ELSE \* Mikan never did it, or not for every subgroup.
            /\ cmds' = (cmds \ {c}) \cup Ended(c)
            /\ apart' = [apart EXCEPT ![c.sub] = @ \/ (look.saw = "partly" /\ c.kind = "unsub")]
            /\ UNCHANGED <<cards, reqs>> /\ UNCHANGED ghosts
    /\ UNCHANGED <<remote, login, loggedIn, restarts, changes>>

Age ==
    /\ \E c \in cmds :
          /\ c.sent = "recent" /\ reqs[c.req].post # "flying"
          /\ cmds' = (cmds \ {c}) \cup {[c EXCEPT !.sent = "old"]}
    /\ UNCHANGED <<remote, cards, login, loggedIn, reqs, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Sweep ==
    /\ ~QueueBusy /\ \A c \in cmds : ~IsOpen(c)
    /\ \E c \in cmds : c.sent # "recent"
    /\ cmds' = {c \in cmds : c.sent = "recent"}
    /\ UNCHANGED <<remote, cards, login, loggedIn, reqs, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Dismiss ==
    /\ ~QueueBusy
    /\ \E c \in cmds :
          /\ IsOpen(c) /\ ~Running(c.req) /\ CanDismiss(c)
          /\ cmds' = (cmds \ {c}) \cup Ended(c)
          /\ apart' = [apart EXCEPT ![c.sub] = TRUE]
    /\ UNCHANGED <<remote, cards, login, loggedIn, reqs, look, restarts, changes>>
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
    /\ LoginOrdered => ~QueueBusy
    /\ loggedIn' = FALSE
    /\ UNCHANGED <<remote, cards, login, cmds, reqs, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

Login ==
    /\ login < MaxLogins
    /\ LoginOrdered => ~QueueBusy
    /\ loggedIn' = TRUE /\ login' = login + 1
    /\ UNCHANGED <<remote, cards, cmds, reqs, look, restarts, changes, apart>>
    /\ UNCHANGED ghosts

\* Another tab edits the card (another feed, new torrents).
Edit(s) ==
    /\ changes < MaxChanges /\ ~QueueBusy
    /\ changes' = changes + 1
    /\ cards' = [cards EXCEPT ![s].ver = @ + 1]
    /\ UNCHANGED <<remote, login, loggedIn, cmds, reqs, look, restarts, apart>>
    /\ UNCHANGED ghosts

\* The owner deletes the card, and another one is made in its place. No
\* choice on Mikan made that one, so it says nothing about Mikan until one
\* of its subgroup is finished.
Replace(s) ==
    /\ changes < MaxChanges /\ ~QueueBusy
    /\ changes' = changes + 1
    /\ cards' = [cards EXCEPT ![s] =
          [id |-> IF IdsReused THEN @.id ELSE @.id + Cardinality(Subs), gen |-> @.gen + 1, ver |-> 1, on |-> TRUE]]
    /\ apart' = [apart EXCEPT ![s] = TRUE]
    /\ UNCHANGED <<remote, login, loggedIn, cmds, reqs, look, restarts>>
    /\ UNCHANGED ghosts

Next ==
    \/ \E s \in Subs, kind \in Kinds : Click(s, kind)
    \/ \E i \in Reqs : Ask(i) \/ Send(i) \/ Apply(i) \/ Vanish(i) \/ Answer(i) \/ Lose(i) \/ Check(i) \/ Local(i)
    \/ Look \/ Conclude \/ Age \/ Sweep \/ Dismiss
    \/ Restart \/ Logout \/ Login
    \/ \E s \in Subs : Edit(s) \/ Replace(s)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ remote \in [Subs -> Kinds]
    /\ login \in 1..MaxLogins
    /\ \A i \in Reqs : reqs[i].phase \in Phases /\ reqs[i].kind \in Kinds
    /\ \A c \in cmds : c.sent \in {"no", "recent", "old"} /\ c.state \in {"asked", "there", "force", "over"}
    /\ \A c, d \in cmds : c.req = d.req => c = d
    /\ \A c, d \in cmds : IsOpen(c) /\ IsOpen(d) /\ c.sub = d.sub => c = d

\* Nothing of the subgroup is under way anywhere, and nothing is listed as open.
Quiet(s) ==
    /\ \A i \in Reqs : reqs[i].sub = s => reqs[i].phase = "done" /\ reqs[i].post # "flying"
    /\ \A c \in cmds : IsOpen(c) => c.sub # s

\* Rules.
\* With nothing open, Mikan and the card agree, but for the marked cases.
Agree == \A s \in Subs : Quiet(s) /\ ~apart[s] => cards[s].on = (remote[s] = "sub")
\* A local half commits only under the login the owner asked it with.
NoWrongLogin == ~wrongLogin
\* It changes only the card the owner saw, as they saw it.
NoUnseenCardChanged == ~wrongCard
\* It never runs after a newer opposite choice of the owner.
LastClickHonored == ~overrun
\* No command stays open for ever: once no request works on it, the finisher
\* learns something from Mikan about it, or the owner can end it.
HasAnEnd == \A c \in cmds : IsOpen(c) /\ ~Running(c.req) => CanLook(c) \/ CanDismiss(c)
\* Known not to hold: the marked cases exist (see the header).
NeverApart == \A s \in Subs : Quiet(s) => cards[s].on = (remote[s] = "sub")
=============================================================================
