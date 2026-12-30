----------------------------- MODULE LedgerDone -----------------------------
(* When the torrent of one download with several episodes is marked renamed
   (LedgerExecutor._project_torrent, renamed_file_count).

   Each episode's video waits in the inbox, is held by its own PLACE or
   REPLACE (open: running, or stopped for the owner by any cause), is in the
   library, was rejected, or is gone (a rollback whose new video was lost).
   The turn that ends an op may mark the torrent. The owner may download the
   torrent again: the click queues it and takes the mark back, a later turn
   sends it as another attempt, which ends in its own time.

   HOLD: an op that is not finished keeps the torrent undone. Before, only a
   video still in the inbox did, and one in prepared/ or already official
   under an open op did not.
   EVERY_END: a reject and a rollback look at the torrent too, not only the
   commit of an op that placed a video.
   SPEAKS: the end of any op leaves a torrent queued or downloaded again
   alone, whatever became of the later attempt
   (TorrentRepository.row_of_attempt). Before, a commit always marked it, and
   a reject or a rollback did beside a later attempt that had failed.

   Left out: subtitles, a SWITCH, a release taken back from the trash (the
   mark stays), and the marks of the later attempt itself. *)
EXTENDS Naturals, FiniteSets

CONSTANTS Episodes, HOLD, EVERY_END, SPEAKS

VARIABLES at, done, count, again

vars == <<at, done, count, again>>

Init ==
  /\ at = [e \in Episodes |-> "inbox"]
  /\ done = FALSE /\ count = 0
  /\ again = "no"          \* downloaded again: no, queued, live, over

Placed(a) == {e \in Episodes : a[e] = "library"}

Settles(a) ==
  /\ \A e \in Episodes : a[e] # "inbox"
  /\ HOLD => \A e \in Episodes : a[e] # "open"
  /\ Placed(a) # {}
  /\ SPEAKS => again = "no"

Mark(a) == done' = TRUE /\ count' = Cardinality(Placed(a))
Leave == UNCHANGED <<done, count>>

Open(e) ==
  /\ at[e] = "inbox"
  /\ at' = [at EXCEPT ![e] = "open"]
  /\ Leave /\ UNCHANGED again

Commit(e) ==
  /\ at[e] = "open"
  /\ at' = [at EXCEPT ![e] = "library"]
  /\ IF Settles(at') THEN Mark(at') ELSE Leave
  /\ UNCHANGED again

\* The end of an op that placed nothing.
End(e, from, to) ==
  /\ at[e] = from
  /\ at' = [at EXCEPT ![e] = to]
  /\ IF EVERY_END /\ Settles(at') /\ ~done THEN Mark(at') ELSE Leave
  /\ UNCHANGED again

Reject(e) == End(e, "inbox", "rejected")
RollBack(e) == End(e, "open", "inbox")
RollBackLost(e) == End(e, "open", "gone")

DownloadAgain ==
  /\ again = "no"
  /\ again' = "queued" /\ done' = FALSE /\ count' = 0
  /\ UNCHANGED at

SendAgain == again = "queued" /\ again' = "live" /\ UNCHANGED <<at, done, count>>
AgainEnds == again = "live" /\ again' = "over" /\ UNCHANGED <<at, done, count>>

Next ==
  \/ \E e \in Episodes : Open(e) \/ Commit(e) \/ Reject(e) \/ RollBack(e) \/ RollBackLost(e)
  \/ DownloadAgain \/ SendAgain \/ AgainEnds

Ended == \A e \in Episodes : at[e] \notin {"inbox", "open"}

TypeOK ==
  /\ at \in [Episodes -> {"inbox", "open", "library", "rejected", "gone"}]
  /\ done \in BOOLEAN /\ count \in 0..Cardinality(Episodes)
  /\ again \in {"no", "queued", "live", "over"}

\* No episode of the download waits or is being placed under a done torrent.
DoneMeansEnded == done => Ended
\* The count is the videos really in the library.
CountIsPlaced == done => count = Cardinality(Placed(at))
\* Once every episode ended and one is in the library, the torrent is done:
\* nothing later would mark it.
NeverLeftUndone == Ended /\ Placed(at) # {} /\ again = "no" => done
\* A release the owner rejected whole is never done.
RejectedWholeNeverDone == Placed(at) = {} => ~done
\* A torrent the owner downloads again never reads done by an op of the old
\* download.
OldDownloadNeverMarksIt == again # "no" => ~done

NeverDone == ~done
NeverDoneAfterReject == ~(done /\ \E e \in Episodes : at[e] = "rejected")
NeverDoneAfterLost == ~(done /\ \E e \in Episodes : at[e] = "gone")
NeverPlacedAfterDownloadAgain == ~(again = "queued" /\ Ended /\ Placed(at) # {})
=============================================================================
