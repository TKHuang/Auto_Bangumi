----------------------------- MODULE TorrentRename -----------------------------
(* One downloaded torrent's file name and its rename_status / renamed_at, while
   the rename job runs and the user edits the rule, retries a conflict, or
   re-renames by hand.

   Rename job: scheduler/jobs/rename.py rename_job -> RenamerService.rename_all
     JobStarts   try_acquire_rename_lock(), skip when held; read the rows
                 _unrenamed_base_stmt returns (renamed_at NULL, not CONFLICT)
                 and their bangumi's title/season/offset
     JobRenames  downloader.torrents_rename_file -> RenameOutcome OK/CONFLICT/ERROR
     JobCommits  services/renamer.py _rename: OK -> DONE + renamed_at;
                 CONFLICT -> CONFLICT; ERROR -> ERROR + rename_error (a row
                 with renamed_at set is never renamed, so never marked)
   Edit rule: services/bangumi_rules.py _update_rule
     EditSaves   rename_lock_guard() (409 when held), update_if_unchanged; when
                 title or season changed: clear_rename_status (PENDING,
                 renamed_at NULL) + commit, then rename_bangumi right away.
                 An offset change is saved the same way, nothing is cleared.
     then UserReads / UserRenames / UserCommits = RenamerService.rename_bangumi
   Re-rename: services/bangumi_rules.py retrigger_rename (rename lock, clears
     and renames) and api/v1/series.py title change (same, under the lock).
   Retry conflict or error: api/v1/bangumi.py retry_rename_conflict ->
     clear_rename_conflict (PENDING)

   The title stands for title and season: both name the file the same way. *)
EXTENDS Naturals

CONSTANTS
    Titles, Offsets,
    EditTakesRenameLock,   \* bangumi_rules._update_rule rename_lock_guard
    OffsetEditClears       \* rename_fields_changed includes the offset

Raw == <<0, 0>>
Names == {Raw} \cup (Titles \X Offsets)

VARIABLES title, offset, file, status, renamedAt, lock,
          job, jobIncl, jobRule, jobOut, user, userRule, userOut
vars == <<title, offset, file, status, renamedAt, lock,
          job, jobIncl, jobRule, jobOut, user, userRule, userOut>>

Init ==
    /\ title \in Titles /\ offset \in Offsets
    /\ file = Raw /\ status = "pending" /\ renamedAt = FALSE
    /\ lock = "free"
    /\ job = "idle" /\ jobIncl = FALSE /\ jobRule = Raw /\ jobOut = "none"
    /\ user = "idle" /\ userRule = Raw /\ userOut = "none"

Outcomes == {"ok", "conflict", "error"}

Written(out, rule) ==
    CASE out = "ok" -> /\ status' = "done" /\ renamedAt' = TRUE
      [] out = "conflict" -> /\ status' = "conflict" /\ UNCHANGED renamedAt
      [] OTHER -> /\ status' = IF renamedAt THEN status ELSE "error"
                  /\ UNCHANGED renamedAt

JobStarts ==
    /\ job = "idle" /\ lock = "free"
    /\ lock' = "job"
    /\ job' = "read"
    /\ jobIncl' = (~renamedAt /\ status # "conflict")
    /\ jobRule' = <<title, offset>>
    /\ UNCHANGED <<title, offset, file, status, renamedAt, jobOut, user, userRule, userOut>>

JobRenames ==
    /\ job = "read" /\ jobIncl
    /\ \E out \in Outcomes :
         /\ jobOut' = out
         /\ file' = IF out = "ok" THEN jobRule ELSE file
    /\ job' = "renamed"
    /\ UNCHANGED <<title, offset, status, renamedAt, lock, jobIncl, jobRule, user, userRule, userOut>>

JobCommits ==
    /\ \/ job = "renamed"
       \/ job = "read" /\ ~jobIncl
    /\ IF job = "renamed" THEN Written(jobOut, jobRule) ELSE UNCHANGED <<status, renamedAt>>
    /\ lock' = IF lock = "job" THEN "free" ELSE lock
    /\ job' = "idle" /\ jobIncl' = FALSE /\ jobRule' = Raw /\ jobOut' = "none"
    /\ UNCHANGED <<title, offset, file, user, userRule, userOut>>

UserLock == /\ EditTakesRenameLock => lock = "free"
            /\ lock' = IF EditTakesRenameLock THEN "user" ELSE lock

Clear == status' = "pending" /\ renamedAt' = FALSE

EditSaves(t, o) ==
    /\ user = "idle"
    /\ <<t, o>> # <<title, offset>>
    /\ UserLock
    /\ title' = t /\ offset' = o
    /\ IF t # title \/ (o # offset /\ OffsetEditClears)
       THEN Clear /\ user' = "saved"
       ELSE UNCHANGED <<status, renamedAt>> /\ user' = "done"
    /\ UNCHANGED <<file, job, jobIncl, jobRule, jobOut, userRule, userOut>>

Retrigger ==
    /\ user = "idle"
    /\ UserLock
    /\ Clear
    /\ user' = "saved"
    /\ UNCHANGED <<title, offset, file, job, jobIncl, jobRule, jobOut, userRule, userOut>>

UserReads ==
    /\ user = "saved"
    /\ userRule' = <<title, offset>>
    /\ user' = "read"
    /\ UNCHANGED <<title, offset, file, status, renamedAt, lock, job, jobIncl, jobRule, jobOut, userOut>>

UserRenames ==
    /\ user = "read"
    /\ \E out \in Outcomes :
         /\ userOut' = out
         /\ file' = IF out = "ok" THEN userRule ELSE file
    /\ user' = "renamed"
    /\ UNCHANGED <<title, offset, status, renamedAt, lock, job, jobIncl, jobRule, jobOut, userRule>>

UserCommits ==
    /\ user = "renamed"
    /\ Written(userOut, userRule)
    /\ user' = "done"
    /\ UNCHANGED <<title, offset, file, lock, job, jobIncl, jobRule, jobOut, userRule, userOut>>

UserReleases ==
    /\ user = "done"
    /\ lock' = IF lock = "user" THEN "free" ELSE lock
    /\ user' = "idle" /\ userRule' = Raw /\ userOut' = "none"
    /\ UNCHANGED <<title, offset, file, status, renamedAt, job, jobIncl, jobRule, jobOut>>

RetryConflict ==
    /\ status \in {"conflict", "error"}
    /\ status' = "pending"
    /\ UNCHANGED <<title, offset, file, renamedAt, lock, job, jobIncl, jobRule, jobOut,
                   user, userRule, userOut>>

Next ==
    \/ JobStarts \/ JobRenames \/ JobCommits
    \/ \E t \in Titles, o \in Offsets : EditSaves(t, o)
    \/ Retrigger \/ UserReads \/ UserRenames \/ UserCommits \/ UserReleases
    \/ RetryConflict

TypeOK ==
    /\ file \in Names
    /\ status \in {"pending", "done", "conflict", "error"}
    /\ lock \in {"free", "job", "user"}

Idle == job = "idle" /\ user = "idle"

(* Rules *)

\* A torrent marked renamed has its file named for the current title and season.
DoneNamedForTitle ==
    (Idle /\ status = "done") => (file # Raw /\ file[1] = title)

\* A torrent marked renamed has its file named with the current episode offset.
DoneNamedForEpisode ==
    (Idle /\ status = "done") => (file # Raw /\ file[2] = offset)

=============================================================================
