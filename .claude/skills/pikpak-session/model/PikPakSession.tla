----------------------------- MODULE PikPakSession -----------------------------
(* The PikPak login shared by the PikPakSession instances of one process
   (services/downloader/factory.py makes a new downloader per call), its token
   file /app/config/pikpak_token.json, and PikPak's server, which keeps one
   pikpakapi session per account: each login revokes the one before it.

   Sessions are numbered by login; `live` is the one the server accepts.
   Code (services/downloader/pikpak/session.py):
     EnsureValid     ensure_valid_token: skip while the access token is fresh;
                     else under _ACCOUNT.lock adopt the saved session
                     (_adopt_saved_session), refresh (fails once revoked),
                     else _login_locked
     Call            any decorated API call (pikpak_retry_async)
     Recover         recover_revoked_session: under _ACCOUNT.lock adopt the
                     saved session, else at most one recovery login per
                     RECOVERY_LOGIN_MIN_INTERVAL (600 s), else raise
     LoginEnds       _login_locked: client.login + _save_token; a failed login
                     sets LOGIN_COOLDOWN_SECONDS (120 s), during which it raises
     Tick            those two windows pass
     ExternalLogin   another client logs in with the same account: production
                     and the dev stack, or a second AutoBangumi *)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Instances,
    UseAccountLock,      \* _ACCOUNT.lock around adopt/refresh/login
    RecoverAdoptsSaved,  \* recover_revoked_session calls _adopt_saved_session
    EnsureAdoptsSaved    \* ensure_valid_token calls _adopt_saved_session

VARIABLES live, fileGen, gen, fresh, pc, holder, recoveryWindow, cooldown,
          ourLogins, extLogins, initRevoked
vars == <<live, fileGen, gen, fresh, pc, holder, recoveryWindow, cooldown,
          ourLogins, extLogins, initRevoked>>

NoOne == 0

Init ==
    /\ live \in {0, 1}               \* 1: revoked since the token was saved
    /\ initRevoked = (live = 1)
    /\ fileGen = 0
    /\ gen = [i \in Instances |-> 0]
    /\ fresh \in [Instances -> BOOLEAN]
    /\ pc = [i \in Instances |-> "idle"]
    /\ holder = NoOne
    /\ recoveryWindow = FALSE /\ cooldown = FALSE
    /\ ourLogins = 0 /\ extLogins = 0

Free == ~UseAccountLock \/ holder = NoOne
Take(i) == holder' = IF UseAccountLock THEN i ELSE holder
Drop == holder' = IF UseAccountLock THEN NoOne ELSE holder

Keep == <<live, fileGen, recoveryWindow, cooldown, ourLogins, extLogins, initRevoked>>

StartCall(i) ==
    /\ pc[i] = "idle"
    /\ pc' = [pc EXCEPT ![i] = IF fresh[i] THEN "calling" ELSE "ensuring"]
    /\ UNCHANGED <<gen, fresh, holder>> /\ UNCHANGED Keep

EnsureValid(i) ==
    /\ pc[i] = "ensuring" /\ Free
    /\ IF EnsureAdoptsSaved /\ fileGen # gen[i]
       THEN /\ gen' = [gen EXCEPT ![i] = fileGen]
            /\ fresh' = [fresh EXCEPT ![i] = TRUE]
            /\ pc' = [pc EXCEPT ![i] = "calling"]
            /\ UNCHANGED holder
       ELSE IF gen[i] = live
       THEN /\ fresh' = [fresh EXCEPT ![i] = TRUE]
            /\ pc' = [pc EXCEPT ![i] = "calling"]
            /\ UNCHANGED <<gen, holder>>
       ELSE IF cooldown
       THEN /\ pc' = [pc EXCEPT ![i] = "idle"]
            /\ UNCHANGED <<gen, fresh, holder>>
       ELSE /\ pc' = [pc EXCEPT ![i] = "loginEnsure"]
            /\ Take(i)
            /\ UNCHANGED <<gen, fresh>>
    /\ UNCHANGED Keep

Call(i) ==
    /\ pc[i] = "calling"
    /\ pc' = [pc EXCEPT ![i] = IF gen[i] = live THEN "idle" ELSE "recovering"]
    /\ UNCHANGED <<gen, fresh, holder>> /\ UNCHANGED Keep

Recover(i) ==
    /\ pc[i] = "recovering" /\ Free
    /\ IF RecoverAdoptsSaved /\ fileGen # gen[i]
       THEN /\ gen' = [gen EXCEPT ![i] = fileGen]
            /\ fresh' = [fresh EXCEPT ![i] = TRUE]
            /\ pc' = [pc EXCEPT ![i] = "retrying"]
            /\ UNCHANGED <<holder, recoveryWindow>>
       ELSE IF recoveryWindow \/ cooldown
       THEN /\ pc' = [pc EXCEPT ![i] = "idle"]
            /\ UNCHANGED <<gen, fresh, holder, recoveryWindow>>
       ELSE /\ recoveryWindow' = TRUE
            /\ pc' = [pc EXCEPT ![i] = "loginRecover"]
            /\ Take(i)
            /\ UNCHANGED <<gen, fresh>>
    /\ UNCHANGED <<live, fileGen, cooldown, ourLogins, extLogins, initRevoked>>

LoginEnds(i) ==
    /\ pc[i] \in {"loginEnsure", "loginRecover"}
    /\ \E ok \in BOOLEAN :
         IF ok
         THEN /\ live' = live + 1
              /\ gen' = [gen EXCEPT ![i] = live + 1]
              /\ fileGen' = live + 1
              /\ fresh' = [fresh EXCEPT ![i] = TRUE]
              /\ ourLogins' = ourLogins + 1
              /\ cooldown' = FALSE
              /\ pc' = [pc EXCEPT ![i] = IF @ = "loginEnsure" THEN "calling" ELSE "retrying"]
         ELSE /\ cooldown' = TRUE
              /\ pc' = [pc EXCEPT ![i] = "idle"]
              /\ UNCHANGED <<live, gen, fileGen, fresh, ourLogins>>
    /\ Drop
    /\ UNCHANGED <<recoveryWindow, extLogins, initRevoked>>

Retry(i) ==
    /\ pc[i] = "retrying"
    /\ pc' = [pc EXCEPT ![i] = "idle"]
    /\ UNCHANGED <<gen, fresh, holder>> /\ UNCHANGED Keep

TokenExpires(i) ==
    /\ fresh[i]
    /\ fresh' = [fresh EXCEPT ![i] = FALSE]
    /\ UNCHANGED <<gen, pc, holder>> /\ UNCHANGED Keep

Tick ==
    /\ recoveryWindow \/ cooldown
    /\ recoveryWindow' = FALSE /\ cooldown' = FALSE
    /\ UNCHANGED <<live, fileGen, gen, fresh, pc, holder, ourLogins, extLogins, initRevoked>>

ExternalLogin ==
    /\ live' = live + 1
    /\ extLogins' = extLogins + 1
    /\ UNCHANGED <<fileGen, gen, fresh, pc, holder, recoveryWindow, cooldown,
                   ourLogins, initRevoked>>

Next ==
    \/ \E i \in Instances :
         StartCall(i) \/ EnsureValid(i) \/ Call(i) \/ Recover(i)
         \/ LoginEnds(i) \/ Retry(i) \/ TokenExpires(i)
    \/ Tick \/ ExternalLogin

Bound == live <= 3 /\ extLogins <= 1

TypeOK ==
    /\ pc \in [Instances -> {"idle", "ensuring", "calling", "recovering",
                             "loginEnsure", "loginRecover", "retrying"}]
    /\ holder \in Instances \cup {NoOne}

(* Rules *)

\* At most one login to PikPak is in flight in the process.
OneLoginAtATime ==
    Cardinality({i \in Instances : pc[i] \in {"loginEnsure", "loginRecover"}}) <= 1

\* AutoBangumi logs in only to replace a session PikPak revoked, never to
\* replace a live session one of its own instances saved: each login of ours
\* answers one revocation (another client's login, or one before start-up).
LoginOnlyReplacesRevoked ==
    ourLogins <= extLogins + (IF initRevoked THEN 1 ELSE 0)

=============================================================================
