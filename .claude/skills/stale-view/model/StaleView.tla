---- MODULE StaleView ----
(***************************************************************************)
(* A destructive change sent from a page (delete a feed with its cards,    *)
(* re-create a feed's cards) against what the page showed.                 *)
(*                                                                         *)
(* The owner opens a confirm dialog: it lists the feed's cards with their  *)
(* versions (`GET /rss/targets`, `services/shown.py` `Shown`). Meanwhile   *)
(* the refresh adds a card to the feed, an edit rebinds or changes one, or *)
(* another request deletes one. Then the owner confirms. A tab opened      *)
(* before the upgrade sends no versions at all.                            *)
(*                                                                         *)
(* `Confirm` is the request's queue turn: with `VersionChecked` it        *)
(* compares the versions sent with what is saved now and refuses on any   *)
(* difference (409 `stale_view`, nothing deleted); without it the server  *)
(* decides the targets from the database now. With `OneTurn` the same     *)
(* turn deletes the rows and writes what has to go outside                *)
(* (`services/download_removal.py`), so nothing can change in between.    *)
(* Before, the files went first and `Delete` took the rows in a later     *)
(* turn: other changes of the cards it held waited (the lane), but the    *)
(* refresh could add a card to the feed, which went with it.              *)
(*                                                                         *)
(* An unsubscribe on Mikan has to wait for Mikan between two turns         *)
(* (`services/subscription.py`): `AskMikan` is the first, which compares   *)
(* the versions and writes them into the `mikan_command`; `MikanLocal` the *)
(* later one that drops the cards. With `LaterTurnChecked` it compares     *)
(* them again (`_as_the_owner_saw`) and else drops the command and nothing *)
(* more; without it, a card changed or added while Mikan answered went.    *)
(*                                                                         *)
(* With qBittorrent such an edit is one queue turn with the same checks    *)
(* (`services/show_edit.py`) and no move that holds the card.              *)
(* With the file ledger a card edit of title, season, year or offset moves *)
(* the show's files (a RELOCATE op, Wave 2): `OpenEdit` is the edit popup  *)
(* reading card 1 and its version, `EditLocation` its Apply. A request may *)
(* send no version at all (a tab from before, a script): `OpenEdit(FALSE)`.*)
(* With `VersionRequired` such an edit answers 409 `stale_view`; without  *)
(* it there is nothing to compare. With `LocationChecked` the queue turn   *)
(* opens the op only while the card is at the version the popup showed     *)
(* (else 409 `version_conflict`), its show too, whichever of the two the   *)
(* edit writes (`BothChecked`), and no move of it runs (else 409           *)
(* `relocating`); `CommitMove` is the op's commit,                         *)
(* which moves the card's version. Both take the downloader lane, so they *)
(* wait while a request holds the card. A request whose cards include one *)
(* that is moving is refused in its queue turn (409 `relocating`,          *)
(* `bangumi-lifecycle`), and no other request deletes it; any other        *)
(* unfinished ledger op that holds files of a card refuses the same way    *)
(* (409 `op_in_flight`).                                                   *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    VersionChecked,  \* `shown_check.require` in the request's queue turn
    OneTurn,         \* the turn that checks the cards also deletes them
    LocationChecked, \* a location edit checks the version and the running move in its queue turn
    BothChecked,     \* ... the card's version and the show's, not only that of the row it writes
    VersionRequired, \* a location edit that sends no version answers 409 stale_view
    MikanAsked,      \* the page may be an unsubscribe on Mikan; no edit popup then (model size)
    LaterTurnChecked, \* the local half of such an unsubscribe checks the cards again
    MaxIds,          \* ids ever made (never reused: migration 0017)
    MaxVer           \* versions a card may reach

Ids == 1..MaxIds
States == {"none", "on", "off", "gone"}   \* not made yet, on the feed, on another feed, deleted

VARIABLES
    card,      \* [Ids -> [st: States, ver: Nat]]
    nextId,    \* the id the next new card takes
    page,      \* the open dialog: [open, versions, seen]; seen = {<<id, ver>>}
    req,       \* the confirmed request: [phase, targets, seen, versions]
    cmd,       \* the open Mikan command: [open, seen]
    wrong,     \* a card the owner did not see, or saw at another version, was deleted
    oldTabDel, \* a request without versions deleted something
    showMoved, \* the title or season that card 1 shares with other cards changed since the popup read it
    edit,      \* the edit popup: [open, id, ver, sent] (the card's version it read; sent: the request carries
               \* it and the show's)
    move,      \* the card's running RELOCATE: [active, id, from, seen]
    staleMove, \* a move opened from a card state the popup did not show
    twice      \* a second move of a card opened while one ran

vars == <<card, nextId, page, req, cmd, wrong, oldTabDel, showMoved, edit, move, staleMove, twice>>
moves == <<cmd, showMoved, edit, move, staleMove, twice>>

OnFeed == {i \in Ids : card[i].st = "on"}
Shown == {<<i, card[i].ver>> : i \in OnFeed}
Moving == IF move.active THEN {move.id} ELSE {}
Busy == IF req.phase = "checked" THEN req.targets ELSE {}
Idle == [phase |-> "idle", targets |-> {}, seen |-> {}, versions |-> TRUE]

Init ==
    /\ card = [i \in Ids |-> IF i <= 2 THEN [st |-> "on", ver |-> 1]
                                       ELSE [st |-> "none", ver |-> 0]]
    /\ nextId = 3
    /\ page = [open |-> FALSE, versions |-> TRUE, seen |-> {}]
    /\ req = Idle
    /\ cmd = [open |-> FALSE, seen |-> {}]
    /\ wrong = FALSE
    /\ oldTabDel = FALSE
    /\ showMoved = FALSE
    /\ edit = [open |-> FALSE, id |-> 1, ver |-> 0, sent |-> TRUE]
    /\ move = [active |-> FALSE, id |-> 1, from |-> 0, seen |-> 0]
    /\ staleMove = FALSE
    /\ twice = FALSE

(* The owner opens the confirm dialog: a page of this version, or a tab  *)
(* opened before it, which lists the cards but sends no versions.        *)
Open(withVersions) ==
    /\ ~page.open /\ req.phase = "idle"
    /\ page' = [open |-> TRUE, versions |-> withVersions, seen |-> Shown]
    /\ UNCHANGED <<card, nextId, req, wrong, oldTabDel>> /\ UNCHANGED moves

(* The refresh builds a new card on the feed (a new id).                 *)
RefreshAdds ==
    /\ nextId <= MaxIds
    /\ card' = [card EXCEPT ![nextId] = [st |-> "on", ver |-> 1]]
    /\ nextId' = nextId + 1
    /\ UNCHANGED <<page, req, wrong, oldTabDel>> /\ UNCHANGED moves

(* An edit moves a card to or from the feed, or changes a deciding       *)
(* column; either moves its version. Cards a request holds wait.         *)
Edit(i) ==
    /\ card[i].st \in {"on", "off"} /\ i \notin Busy
    /\ card[i].ver < MaxVer
    /\ \E st \in {"on", "off"} :
          card' = [card EXCEPT ![i] = [st |-> st, ver |-> @.ver + 1]]
    /\ UNCHANGED <<nextId, page, req, wrong, oldTabDel>> /\ UNCHANGED moves

(* Another request deletes a card (never one that is moving).            *)
OtherDelete(i) ==
    /\ card[i].st \in {"on", "off"} /\ i \notin Busy \cup Moving
    /\ card' = [card EXCEPT ![i].st = "gone"]
    /\ UNCHANGED <<nextId, page, req, wrong, oldTabDel>> /\ UNCHANGED moves

(* What deleting `gone` leaves, for a page that showed `seen`.            *)
Deletes(gone, seen, versions) ==
    /\ card' = [i \in Ids |-> IF i \in gone THEN [card[i] EXCEPT !.st = "gone"] ELSE card[i]]
    /\ wrong' = (wrong \/ \E i \in gone : <<i, card[i].ver>> \notin seen)
    /\ oldTabDel' = (oldTabDel \/ (gone # {} /\ ~versions))

(* The owner confirms: the request's queue turn.                         *)
Confirm ==
    /\ page.open /\ req.phase = "idle"
    /\ page' = [page EXCEPT !.open = FALSE]
    /\ IF \/ {p[1] : p \in page.seen} \cap Moving # {}            \* 409 relocating
          \/ VersionChecked /\ ~(page.versions /\ page.seen = Shown) \* 409 stale_view
       THEN UNCHANGED <<req, card, wrong, oldTabDel>>
       ELSE IF OneTurn
       THEN Deletes(OnFeed, page.seen, page.versions) /\ UNCHANGED req
       ELSE /\ req' = [phase |-> "checked", targets |-> OnFeed,
                       seen |-> page.seen, versions |-> page.versions]
            /\ UNCHANGED <<card, wrong, oldTabDel>>
    /\ UNCHANGED nextId /\ UNCHANGED moves

(* Before `OneTurn`: the rows, once the files were gone.                 *)
Delete ==
    /\ req.phase = "checked"
    /\ Deletes(OnFeed, req.seen, req.versions)
    /\ req' = Idle
    /\ UNCHANGED <<nextId, page>> /\ UNCHANGED moves

(* The owner confirms an unsubscribe on Mikan: its first turn.           *)
AskMikan ==
    /\ MikanAsked /\ page.open /\ ~cmd.open
    /\ page' = [page EXCEPT !.open = FALSE]
    /\ cmd' = IF VersionChecked /\ ~(page.versions /\ page.seen = Shown)
              THEN cmd                                                \* 409 stale_view
              ELSE [open |-> TRUE, seen |-> page.seen]
    /\ UNCHANGED <<card, nextId, req, wrong, oldTabDel, showMoved, edit, move, staleMove, twice>>

(* Mikan did it: the later turn, which also ends the command.            *)
MikanLocal ==
    /\ cmd.open
    /\ cmd' = [open |-> FALSE, seen |-> {}]
    /\ IF LaterTurnChecked /\ cmd.seen # Shown
       THEN UNCHANGED <<card, wrong, oldTabDel>>                      \* 409 local_changed
       ELSE Deletes(OnFeed, cmd.seen, TRUE)
    /\ UNCHANGED <<nextId, page, req, showMoved, edit, move, staleMove, twice>>

(* The owner opens card 1's edit popup: it reads the card's version, and *)
(* its request sends it back, or not (`withVersion`).                     *)
OpenEdit(withVersion) ==
    /\ ~MikanAsked
    /\ ~edit.open /\ card[1].st \in {"on", "off"}
    /\ edit' = [open |-> TRUE, id |-> 1, ver |-> card[1].ver, sent |-> withVersion]
    /\ showMoved' = FALSE
    /\ UNCHANGED <<card, nextId, page, req, cmd, wrong, oldTabDel, move, staleMove, twice>>

(* Another card's popup changes the title or the season they share.      *)
EditShow ==
    /\ edit.open /\ ~showMoved /\ showMoved' = TRUE
    /\ UNCHANGED <<card, nextId, page, req, cmd, wrong, oldTabDel, edit, move, staleMove, twice>>

(* Apply of a new title, season, year or offset: the queue turn of       *)
(* `update_rule` (`_is_stale`, then `RelocateService.start`). An offset  *)
(* is written to the card, the others to the show.                       *)
EditLocation(what) ==
    /\ edit.open /\ edit.id \notin Busy
    /\ edit' = [edit EXCEPT !.open = FALSE] /\ showMoved' = FALSE
    /\ LET i == edit.id
           opened == [active |-> TRUE, id |-> i, from |-> card[i].ver, seen |-> edit.ver]
           sameCard == card[i].ver = edit.ver
           sameShow == ~showMoved
           passes == IF BothChecked THEN sameCard /\ sameShow
                     ELSE IF what = "offset" THEN sameCard ELSE sameShow IN
       IF card[i].st \notin {"on", "off"}
       THEN UNCHANGED <<move, staleMove, twice>>                       \* 404
       ELSE IF LocationChecked /\ ~edit.sent
       THEN IF VersionRequired \/ i \in Moving
            THEN UNCHANGED <<move, staleMove, twice>>                  \* 409, nothing saved
            ELSE /\ move' = opened                                     \* nothing to compare
                 /\ staleMove' = (staleMove \/ ~(sameCard /\ sameShow))
                 /\ UNCHANGED twice
       ELSE IF LocationChecked
       THEN IF passes /\ i \notin Moving
            THEN /\ move' = opened
                 /\ staleMove' = (staleMove \/ ~(sameCard /\ sameShow))
                 /\ UNCHANGED twice
            ELSE UNCHANGED <<move, staleMove, twice>>                  \* 409, nothing saved
       ELSE /\ move' = opened
            /\ staleMove' = (staleMove \/ ~(sameCard /\ sameShow))
            /\ twice' = (twice \/ i \in Moving)
    /\ UNCHANGED <<card, nextId, page, req, cmd, wrong, oldTabDel>>

(* The op commits: the rule takes its new location, the version moves.  *)
CommitMove ==
    /\ move.active /\ move.id \notin Busy /\ card[move.id].ver < MaxVer
    /\ card' = [card EXCEPT ![move.id].ver = @ + 1]
    /\ move' = [move EXCEPT !.active = FALSE]
    /\ UNCHANGED <<nextId, page, req, cmd, wrong, oldTabDel, showMoved, edit, staleMove, twice>>

Next ==
    \/ Open(TRUE) \/ Open(FALSE)
    \/ OpenEdit(TRUE) \/ OpenEdit(FALSE)
    \/ EditShow \/ EditLocation("offset") \/ EditLocation("title") \/ CommitMove
    \/ RefreshAdds
    \/ \E i \in Ids : Edit(i) \/ OtherDelete(i)
    \/ Confirm
    \/ Delete
    \/ AskMikan \/ MikanLocal

Spec == Init /\ [][Next]_vars

(* Files and rows go only for a card the owner saw, at the version seen. *)
NoUnseenCardDeleted == ~wrong

(* A tab that sends no versions never deletes anything.                  *)
OldTabNeverDeletes == ~oldTabDel

(* A card edit moves the files only from the state of the card and of its *)
(* show that the popup showed.                                            *)
MoveFromWhatWasSeen == ~staleMove

(* A card's files move by one op at a time.                              *)
OneMoveAtATime == ~twice

(* Witness: a location edit opens a move.                                *)
NeverMoving == ~move.active

TypeOK ==
    /\ card \in [Ids -> [st: States, ver: 0..MaxVer]]
    /\ nextId \in 1..(MaxIds + 1)
====
