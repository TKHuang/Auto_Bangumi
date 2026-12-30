---------------------------- MODULE SharedTorrent -----------------------------
(* One torrent, two cards that may both have a row of it, and every add of it
   that is under way. The main model (model/) gives each torrent one row and
   one add at a time; here an earlier add can land after a later one, and a
   card can go while the other one only waits to send the torrent.

   Four facts, each in one place:
     there    qBittorrent holds the torrent
     coming   the downloader_add row: an add may still bring it
              (repositories/downloader_removal.py DownloaderAddRepository)
     row[c]   what the row of card c says: none, waits to be sent, sending
              (state DOWNLOADING), has (downloaded)
     owed     the downloader_removal row: it has to go

   flying counts the adds qBittorrent was given and has neither fetched nor
   given up. It is what nobody can read; coming is what the code goes by.

     Finds     services/download_submit.py _send: the torrent is there and not
               owed, the row that waits has it (mark_held)
     Marks     _send: mark_sending, committed before the add. The same turn
               writes down the add (DownloaderAddRepository.asked). The add of
               one row is over before the next one begins (the lane)
     Adds      the add: taken, or its answer lost; or refused, and then it
               brings nothing (over) and the row waits again
     Stops     a crash between the two, or an answer that never came: the row
               is on its way and nobody asks further
     Lands / Fails  qBittorrent fetched the link, or gave up
     Lapses    FETCH_GRACE after the newest add no earlier one brings it
               either: what fetches is given up long before
     Confirms  confirm_sent: a row on its way has the torrent once it is
               there, nothing is owed then, and the only add of it is over
               (TorrentRepository._arrived). One nothing can bring any more
               waits again
     Removes   services/download_removal.py removing, card c is deleted or
               disabled with its files (_decide_downloader). A torrent the
               other card has, or waits to send, stays, and that card has it
               from this turn on (TorrentRepository.hand_over); any other is
               owed, sent or not
     LeavesOut the owner leaves the release out of card c, or the card goes
               and its files stay (files=False): a download on its way goes
               as in Removes, one that is there stays, as asked (kept)
     Redownloads  remove_to_download_again: the old one is owed and the row
               waits. Of a torrent one card has (the other case is refused or
               the same as Removes)
     Deletes   finish_downloader_removals: what is owed, unless a row is on
               its way (owed_hashes), is deleted; seen there it ends its only
               add. It can stop after that
     Drops     the row of the removal goes once the torrent reads gone and no
               add can bring it (Came.ARRIVING until then)
     Enables   the card is on again; its row waits

   Not here: folders and files (model/, version-swap), the owner's own torrent
   (TakesOnlyOurs in model/), a merge of the two rows and its undo
   (test_whose_torrent.py), a row of no card (test_submit_ends.py). *)
EXTENDS Naturals

CONSTANTS
    MaxAdds,        \* adds in one run
    CountsAdds,     \* that one of several adds arrived ends none of them.
                    \* FALSE: the code before, one that is there ends the wait
    HandsOver       \* a torrent kept for another card is that card's in the
                    \* same turn. FALSE: the code before

Cards == {1, 2}
Other(c) == 3 - c

VARIABLES there, flying, coming, several, row, on, owed, adding, adds, kept
vars == <<there, flying, coming, several, row, on, owed, adding, adds, kept>>

Init ==
    /\ there = FALSE /\ flying = 0
    /\ coming = FALSE /\ several = FALSE
    /\ row = [c \in Cards |-> "waits"]
    /\ on = [c \in Cards |-> TRUE]
    /\ owed = FALSE
    /\ adding = 0           \* the card whose add is marked and not asked yet
    /\ adds = 0
    /\ kept = FALSE         \* the owner chose to keep the torrent for no card

LaneFree == adding = 0
Sending == \E c \in Cards : row[c] = "sending"
\* The next send takes the row (waiting_rows, to_send).
Waits(c) == on[c] /\ row[c] = "waits"
\* get_hashes_owned_elsewhere
HasIt(c) == row[c] \in {"sending", "has"} \/ Waits(c)

\* The torrent was seen there, or its add was refused.
AddOver ==
    IF CountsAdds /\ several
    THEN UNCHANGED <<coming, several>>
    ELSE coming' = FALSE /\ several' = FALSE

Finds(c) ==
    /\ LaneFree /\ Waits(c) /\ there /\ ~owed
    /\ row' = [row EXCEPT ![c] = "has"]
    /\ AddOver
    /\ kept' = FALSE
    /\ UNCHANGED <<there, flying, on, owed, adding, adds>>

Marks(c) ==
    /\ LaneFree /\ Waits(c) /\ ~there /\ adds < MaxAdds
    /\ row' = [row EXCEPT ![c] = "sending"]
    /\ coming' = TRUE /\ several' = coming
    /\ adding' = c /\ adds' = adds + 1
    /\ UNCHANGED <<there, flying, on, owed, kept>>

Adds ==
    /\ ~LaneFree
    /\ adding' = 0
    /\ \/ flying' = flying + 1 /\ UNCHANGED <<row, coming, several>>
       \/ /\ ~there
          /\ row' = [row EXCEPT ![adding] = "waits"]
          /\ AddOver
          /\ UNCHANGED flying
    /\ UNCHANGED <<there, on, owed, adds, kept>>

Stops ==
    /\ ~LaneFree
    /\ adding' = 0
    /\ UNCHANGED <<there, flying, coming, several, row, on, owed, adds, kept>>

Lands ==
    /\ flying > 0
    /\ flying' = flying - 1 /\ there' = TRUE
    /\ UNCHANGED <<coming, several, row, on, owed, adding, adds, kept>>

Fails ==
    /\ flying > 0
    /\ flying' = flying - 1
    /\ UNCHANGED <<there, coming, several, row, on, owed, adding, adds, kept>>

Lapses ==
    /\ coming /\ flying = 0 /\ LaneFree
    /\ coming' = FALSE /\ several' = FALSE
    /\ UNCHANGED <<there, flying, row, on, owed, adding, adds, kept>>

Confirms(c) ==
    /\ LaneFree /\ row[c] = "sending"
    /\ IF there
       THEN /\ row' = [row EXCEPT ![c] = "has"]
            /\ owed' = FALSE /\ kept' = FALSE
            /\ AddOver
       ELSE /\ ~coming
            /\ row' = [row EXCEPT ![c] = "waits"]
            /\ UNCHANGED <<owed, kept, coming, several>>
    /\ UNCHANGED <<there, flying, on, adding, adds>>

\* The download of c goes, or is the other card's.
GivesUp(c, then) ==
    IF HasIt(Other(c))
    THEN /\ row' = [row EXCEPT ![c] = then,
                    ![Other(c)] = IF HandsOver /\ row[c] \in {"sending", "has"} /\ @ # "has"
                                  THEN row[c] ELSE @]
         /\ UNCHANGED owed
    ELSE /\ row' = [row EXCEPT ![c] = then]
         /\ owed' = TRUE

Removes(c) ==
    /\ LaneFree /\ row[c] # "none" /\ on[c]
    /\ on' = [on EXCEPT ![c] = FALSE]
    /\ \E then \in {"none", "waits"} : GivesUp(c, then)
    /\ kept' = FALSE
    /\ UNCHANGED <<there, flying, coming, several, adding, adds>>

LeavesOut(c) ==
    /\ LaneFree /\ row[c] # "none"
    /\ IF row[c] = "sending"
       THEN GivesUp(c, "none") /\ UNCHANGED kept
       ELSE /\ row' = [row EXCEPT ![c] = "none"]
            /\ kept' = (kept \/ row[c] = "has")
            /\ UNCHANGED owed
    /\ UNCHANGED <<there, flying, coming, several, on, adding, adds>>

Redownloads(c) ==
    /\ LaneFree /\ on[c] /\ row[c] \in {"sending", "has"} /\ ~HasIt(Other(c))
    /\ row' = [row EXCEPT ![c] = "waits"]
    /\ owed' = TRUE
    /\ UNCHANGED <<there, flying, coming, several, on, adding, adds, kept>>

Deletes ==
    /\ LaneFree /\ owed /\ ~Sending /\ there
    /\ there' = FALSE
    /\ AddOver
    /\ UNCHANGED <<flying, row, on, owed, adding, adds, kept>>

Drops ==
    /\ LaneFree /\ owed /\ ~Sending /\ ~there /\ ~coming
    /\ owed' = FALSE
    /\ UNCHANGED <<there, flying, coming, several, row, on, adding, adds, kept>>

Enables(c) ==
    /\ LaneFree /\ ~on[c] /\ row[c] = "waits"
    /\ on' = [on EXCEPT ![c] = TRUE]
    /\ UNCHANGED <<there, flying, coming, several, row, owed, adding, adds, kept>>

Next ==
    \/ Adds \/ Stops \/ Lands \/ Fails \/ Lapses \/ Deletes \/ Drops
    \/ \E c \in Cards :
         \/ Finds(c) \/ Marks(c) \/ Confirms(c) \/ Removes(c)
         \/ LeavesOut(c) \/ Redownloads(c) \/ Enables(c)

-------------------------------------------------------------------------------
TypeOK ==
    /\ there \in BOOLEAN /\ flying \in 0..MaxAdds
    /\ coming \in BOOLEAN /\ several \in BOOLEAN
    /\ row \in [Cards -> {"none", "waits", "sending", "has"}]
    /\ on \in [Cards -> BOOLEAN] /\ owed \in BOOLEAN
    /\ adding \in {0} \cup Cards /\ adds \in 0..MaxAdds /\ kept \in BOOLEAN

\* An add that can still bring the torrent is written down.
EveryAddIsKnown == flying > 0 => coming

\* A torrent that is there, or that an add may still bring, is some card's, or
\* it has to go, or the owner kept it.
NobodysTorrent ==
    (there \/ flying > 0) => owed \/ kept \/ \E c \in Cards : HasIt(c)

\* A card that goes keeps nothing for a card that would lose it with nobody
\* told: a row that says downloaded has its torrent.
DownloadedIsThere == \A c \in Cards : row[c] = "has" => there

\* No removal takes a torrent a card has.
OwedIsNobodys == owed => \A c \in Cards : row[c] # "has"

\* Reached, or the rules above say little: two adds under way at once, and a
\* removal that waits for one of them.
NeverTwoUnderWay == flying < 2
NeverOwedAndComing == ~(owed /\ coming /\ ~there /\ ~Sending)
================================================================================
