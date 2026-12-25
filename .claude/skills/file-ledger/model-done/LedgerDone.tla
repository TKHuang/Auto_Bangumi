----------------------------- MODULE LedgerDone -----------------------------
(* When the torrent of one download with several episodes is marked renamed
   (LedgerExecutor._project_torrent, renamed_file_count).

   Each episode's video waits in the inbox, is held by its own PLACE or
   REPLACE (open: running, or stopped for the owner by any cause), is in the
   library, was rejected, or is gone (a rollback whose new video was lost).
   The turn that ends an op may mark the torrent. The owner may download the
   torrent again (another attempt), which takes the mark back.

   HOLD: an op that is not finished keeps the torrent undone. Before, only a
   video still in the inbox did, and one in prepared/ or already official
   under an open op did not.
   EVERY_END: a reject and a rollback look at the torrent too, not only the
   commit of an op that placed a video.
   NEWEST: those two leave a torrent that is downloaded again alone.

   Left out: subtitles, a SWITCH, a release taken back from the trash (the
   mark stays), and what a commit does to a torrent downloaded again (it
   marks it, as before this model). *)
EXTENDS Naturals, FiniteSets

CONSTANTS Episodes, HOLD, EVERY_END, NEWEST

VARIABLES at, done, count, again, resetBy, overAgain

vars == <<at, done, count, again, resetBy, overAgain>>

Init ==
  /\ at = [e \in Episodes |-> "inbox"]
  /\ done = FALSE /\ count = 0
  /\ again = "no"          \* the later attempt: no, live, dead
  /\ resetBy = FALSE       \* a download again took the mark back
  /\ overAgain = FALSE     \* a reject or a rollback marked over a live one

Placed(a) == {e \in Episodes : a[e] = "library"}

Settles(a) ==
  /\ \A e \in Episodes : a[e] # "inbox"
  /\ HOLD => \A e \in Episodes : a[e] # "open"
  /\ Placed(a) # {}

Mark(a) == done' = TRUE /\ count' = Cardinality(Placed(a))
Leave == UNCHANGED <<done, count>>

Open(e) ==
  /\ at[e] = "inbox"
  /\ at' = [at EXCEPT ![e] = "open"]
  /\ Leave /\ UNCHANGED <<again, resetBy, overAgain>>

Commit(e) ==
  /\ at[e] = "open"
  /\ at' = [at EXCEPT ![e] = "library"]
  /\ IF Settles(at') THEN Mark(at') ELSE Leave
  /\ UNCHANGED <<again, resetBy, overAgain>>

\* The end of an op that placed nothing.
End(e, from, to) ==
  /\ at[e] = from
  /\ at' = [at EXCEPT ![e] = to]
  /\ LET marks == EVERY_END /\ Settles(at') /\ ~done /\ (NEWEST => again # "live")
     IN /\ IF marks THEN Mark(at') ELSE Leave
        /\ overAgain' = (overAgain \/ (marks /\ again = "live"))
  /\ UNCHANGED <<again, resetBy>>

Reject(e) == End(e, "inbox", "rejected")
RollBack(e) == End(e, "open", "inbox")
RollBackLost(e) == End(e, "open", "gone")

DownloadAgain ==
  /\ again = "no"
  /\ again' = "live" /\ done' = FALSE /\ count' = 0 /\ resetBy' = TRUE
  /\ UNCHANGED <<at, overAgain>>

AgainEnds ==
  /\ again = "live" /\ again' = "dead"
  /\ UNCHANGED <<at, done, count, resetBy, overAgain>>

Next ==
  \/ \E e \in Episodes : Open(e) \/ Commit(e) \/ Reject(e) \/ RollBack(e) \/ RollBackLost(e)
  \/ DownloadAgain \/ AgainEnds

Ended == \A e \in Episodes : at[e] \notin {"inbox", "open"}

TypeOK ==
  /\ at \in [Episodes -> {"inbox", "open", "library", "rejected", "gone"}]
  /\ done \in BOOLEAN /\ count \in 0..Cardinality(Episodes)
  /\ again \in {"no", "live", "dead"} /\ resetBy \in BOOLEAN /\ overAgain \in BOOLEAN

\* No episode of the download waits or is being placed under a done torrent.
DoneMeansEnded == done => Ended
\* The count is the videos really in the library.
CountIsPlaced == done => count = Cardinality(Placed(at))
\* Once every episode ended and one is in the library, the torrent is done:
\* nothing later would mark it.
NeverLeftUndone == Ended /\ Placed(at) # {} /\ ~resetBy => done
\* A release the owner rejected whole is never done.
RejectedWholeNeverDone == Placed(at) = {} => ~done
\* A reject or a rollback never marks a torrent that downloads again.
NoMarkOverDownloadAgain == ~overAgain

NeverDone == ~done
NeverDoneAfterReject == ~(done /\ \E e \in Episodes : at[e] = "rejected")
NeverDoneAfterLost == ~(done /\ \E e \in Episodes : at[e] = "gone")
=============================================================================
