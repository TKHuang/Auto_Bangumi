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
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    VersionChecked,  \* `shown_check.require` in the request's queue turn
    ScopeLocked,     \* the delete acts on the checked cards only (`only=`)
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
    oldTabDel  \* a request without versions deleted something

vars == <<card, nextId, page, req, wrong, oldTabDel>>

OnFeed == {i \in Ids : card[i].st = "on"}
Shown == {<<i, card[i].ver>> : i \in OnFeed}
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

(* The owner opens the confirm dialog: a page of this version, or a tab  *)
(* opened before it, which lists the cards but sends no versions.        *)
Open(withVersions) ==
    /\ ~page.open /\ req.phase = "idle"
    /\ page' = [open |-> TRUE, versions |-> withVersions, seen |-> Shown]
    /\ UNCHANGED <<card, nextId, req, wrong, oldTabDel>>

(* The refresh builds a new card on the feed (a new id).                 *)
RefreshAdds ==
    /\ nextId <= MaxIds
    /\ card' = [card EXCEPT ![nextId] = [st |-> "on", ver |-> 1]]
    /\ nextId' = nextId + 1
    /\ UNCHANGED <<page, req, wrong, oldTabDel>>

(* An edit moves a card to or from the feed, or changes a deciding       *)
(* column; either moves its version. Cards a request holds wait.         *)
Edit(i) ==
    /\ card[i].st \in {"on", "off"} /\ i \notin Busy
    /\ card[i].ver < MaxVer
    /\ \E st \in {"on", "off"} :
          card' = [card EXCEPT ![i] = [st |-> st, ver |-> @.ver + 1]]
    /\ UNCHANGED <<nextId, page, req, wrong, oldTabDel>>

(* Another request deletes a card.                                       *)
OtherDelete(i) ==
    /\ card[i].st \in {"on", "off"} /\ i \notin Busy
    /\ card' = [card EXCEPT ![i].st = "gone"]
    /\ UNCHANGED <<nextId, page, req, wrong, oldTabDel>>

(* The owner confirms: the request's queue turn.                         *)
Check ==
    /\ page.open /\ req.phase = "idle"
    /\ page' = [page EXCEPT !.open = FALSE]
    /\ IF VersionChecked
         THEN IF page.versions /\ page.seen = Shown
                THEN req' = [phase |-> "checked", targets |-> {p[1] : p \in page.seen},
                             seen |-> page.seen, versions |-> TRUE]
                ELSE UNCHANGED req          \* 409 stale_view, nothing called
         ELSE req' = [phase |-> "checked", targets |-> OnFeed,
                      seen |-> page.seen, versions |-> page.versions]
    /\ UNCHANGED <<card, nextId, wrong, oldTabDel>>

(* The downloader lane and the row delete.                               *)
Delete ==
    /\ req.phase = "checked"
    /\ LET gone == IF ScopeLocked THEN req.targets \cap OnFeed ELSE OnFeed
       IN /\ card' = [i \in Ids |-> IF i \in gone THEN [card[i] EXCEPT !.st = "gone"]
                                                  ELSE card[i]]
          /\ wrong' = (wrong \/ \E i \in gone : <<i, card[i].ver>> \notin req.seen)
          /\ oldTabDel' = (oldTabDel \/ (gone # {} /\ ~req.versions))
    /\ req' = Idle
    /\ UNCHANGED <<nextId, page>>

Next ==
    \/ Open(TRUE) \/ Open(FALSE)
    \/ RefreshAdds
    \/ \E i \in Ids : Edit(i) \/ OtherDelete(i)
    \/ Check
    \/ Delete

Spec == Init /\ [][Next]_vars

(* Files and rows go only for a card the owner saw, at the version seen. *)
NoUnseenCardDeleted == ~wrong

(* A tab that sends no versions never deletes anything.                  *)
OldTabNeverDeletes == ~oldTabDel

TypeOK ==
    /\ card \in [Ids -> [st: States, ver: 0..MaxVer]]
    /\ nextId \in 1..(MaxIds + 1)
====
