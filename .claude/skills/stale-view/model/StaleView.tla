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
(* `Check` is the request's queue turn: with `VersionChecked` it compares  *)
(* the versions sent with what is saved now and refuses on any difference  *)
(* (409 `stale_view`, no downloader call); without it the server decides  *)
(* the targets from the database now. `Delete` is the rest of the change  *)
(* (the downloader lane, then the rows): other changes of the cards it     *)
(* holds wait (the lane), but the refresh may add a new card to the feed.  *)
(* With `ScopeLocked` it deletes only the cards it checked (`only=`);      *)
(* without it, the cards the feed holds when it deletes.                   *)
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
(* (else 409 `version_conflict`) and no move of it runs (else 409          *)
(* `relocating`); `CommitMove` is the op's commit,                         *)
(* which moves the card's version. Both take the downloader lane, so they *)
(* wait while a request holds the card. A request whose cards include one *)
(* that is moving is refused in its queue turn (409 `relocating`,          *)
(* `bangumi-lifecycle`), and no other request deletes it.                  *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    VersionChecked,  \* `shown_check.require` in the request's queue turn
    ScopeLocked,     \* the delete acts on the checked cards only (`only=`)
    LocationChecked, \* a location edit checks the version and the running move in its queue turn
    VersionRequired, \* a location edit that sends no version answers 409 stale_view
    MaxIds,          \* ids ever made (never reused: migration 0017)
    MaxVer           \* versions a card may reach

Ids == 1..MaxIds
States == {"none", "on", "off", "gone"}   \* not made yet, on the feed, on another feed, deleted

VARIABLES
    card,      \* [Ids -> [st: States, ver: Nat]]
    nextId,    \* the id the next new card takes
    page,      \* the open dialog: [open, versions, seen]; seen = {<<id, ver>>}
    req,       \* the confirmed request: [phase, targets, seen, versions]
    wrong,     \* a card the owner did not see, or saw at another version, was deleted
    oldTabDel, \* a request without versions deleted something
    edit,      \* the edit popup: [open, id, ver, sent] (the card's version it read; sent: the request carries it)
    move,      \* the card's running RELOCATE: [active, id, from, seen]
    staleMove, \* a move opened from a card state the popup did not show
    twice      \* a second move of a card opened while one ran

vars == <<card, nextId, page, req, wrong, oldTabDel, edit, move, staleMove, twice>>
moves == <<edit, move, staleMove, twice>>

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
    /\ wrong = FALSE
    /\ oldTabDel = FALSE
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

(* The owner confirms: the request's queue turn.                         *)
Check ==
    /\ page.open /\ req.phase = "idle"
    /\ page' = [page EXCEPT !.open = FALSE]
    /\ IF {p[1] : p \in page.seen} \cap Moving # {}
       THEN UNCHANGED req                   \* 409 relocating, nothing called
       ELSE IF VersionChecked
         THEN IF page.versions /\ page.seen = Shown
                THEN req' = [phase |-> "checked", targets |-> {p[1] : p \in page.seen},
                             seen |-> page.seen, versions |-> TRUE]
                ELSE UNCHANGED req          \* 409 stale_view, nothing called
         ELSE req' = [phase |-> "checked", targets |-> OnFeed,
                      seen |-> page.seen, versions |-> page.versions]
    /\ UNCHANGED <<card, nextId, wrong, oldTabDel>> /\ UNCHANGED moves

(* The downloader lane and the row delete.                               *)
Delete ==
    /\ req.phase = "checked"
    /\ LET gone == IF ScopeLocked THEN req.targets \cap OnFeed ELSE OnFeed
       IN /\ card' = [i \in Ids |-> IF i \in gone THEN [card[i] EXCEPT !.st = "gone"]
                                                  ELSE card[i]]
          /\ wrong' = (wrong \/ \E i \in gone : <<i, card[i].ver>> \notin req.seen)
          /\ oldTabDel' = (oldTabDel \/ (gone # {} /\ ~req.versions))
    /\ req' = Idle
    /\ UNCHANGED <<nextId, page>> /\ UNCHANGED moves

(* The owner opens card 1's edit popup: it reads the card's version, and *)
(* its request sends it back, or not (`withVersion`).                     *)
OpenEdit(withVersion) ==
    /\ ~edit.open /\ card[1].st \in {"on", "off"}
    /\ edit' = [open |-> TRUE, id |-> 1, ver |-> card[1].ver, sent |-> withVersion]
    /\ UNCHANGED <<card, nextId, page, req, wrong, oldTabDel, move, staleMove, twice>>

(* Apply of a new title, season, year or offset: the queue turn of       *)
(* `update_rule` (`_is_stale`, then `RelocateService.start`).            *)
EditLocation ==
    /\ edit.open /\ edit.id \notin Busy
    /\ edit' = [edit EXCEPT !.open = FALSE]
    /\ LET i == edit.id
           opened == [active |-> TRUE, id |-> i, from |-> card[i].ver, seen |-> edit.ver] IN
       IF card[i].st \notin {"on", "off"}
       THEN UNCHANGED <<move, staleMove, twice>>                       \* 404
       ELSE IF LocationChecked /\ ~edit.sent
       THEN IF VersionRequired \/ i \in Moving
            THEN UNCHANGED <<move, staleMove, twice>>                  \* 409, nothing saved
            ELSE /\ move' = opened                                     \* nothing to compare
                 /\ staleMove' = (staleMove \/ card[i].ver # edit.ver)
                 /\ UNCHANGED twice
       ELSE IF LocationChecked
       THEN IF card[i].ver = edit.ver /\ i \notin Moving
            THEN move' = opened /\ UNCHANGED <<staleMove, twice>>
            ELSE UNCHANGED <<move, staleMove, twice>>                  \* 409, nothing saved
       ELSE /\ move' = opened
            /\ staleMove' = (staleMove \/ card[i].ver # edit.ver)
            /\ twice' = (twice \/ i \in Moving)
    /\ UNCHANGED <<card, nextId, page, req, wrong, oldTabDel>>

(* The op commits: the rule takes its new location, the version moves.  *)
CommitMove ==
    /\ move.active /\ move.id \notin Busy /\ card[move.id].ver < MaxVer
    /\ card' = [card EXCEPT ![move.id].ver = @ + 1]
    /\ move' = [move EXCEPT !.active = FALSE]
    /\ UNCHANGED <<nextId, page, req, wrong, oldTabDel, edit, staleMove, twice>>

Next ==
    \/ Open(TRUE) \/ Open(FALSE)
    \/ OpenEdit(TRUE) \/ OpenEdit(FALSE)
    \/ EditLocation \/ CommitMove
    \/ RefreshAdds
    \/ \E i \in Ids : Edit(i) \/ OtherDelete(i)
    \/ Check
    \/ Delete

Spec == Init /\ [][Next]_vars

(* Files and rows go only for a card the owner saw, at the version seen. *)
NoUnseenCardDeleted == ~wrong

(* A tab that sends no versions never deletes anything.                  *)
OldTabNeverDeletes == ~oldTabDel

(* A card edit moves the files only from the card state the popup showed. *)
MoveFromWhatWasSeen == ~staleMove

(* A card's files move by one op at a time.                              *)
OneMoveAtATime == ~twice

(* Witness: a location edit opens a move.                                *)
NeverMoving == ~move.active

TypeOK ==
    /\ card \in [Ids -> [st: States, ver: 0..MaxVer]]
    /\ nextId \in 1..(MaxIds + 1)
====
