"""Item 25's cases over HTTP against ``serve.py --item25`` (``features/
legacy-fill.md``): nothing in New or Needs you is a dead end. Each case is
checked in FakeDrive and SQLite. Writes one JSON line per request and check
to OUT; prints PASS per case and exits non-zero on the first failure.

    probe_item25.py PORT OUT"""

import argparse
import json

import httpx

parser = argparse.ArgumentParser()
parser.add_argument("port", type=int)
parser.add_argument("out")
args = parser.parse_args()


LEDGER = "/api/v1/ledger"
SEASON = "/Bangumi-dev/Show/Season 1"
out = open(args.out, "w", buffering=1)
http = httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False, timeout=60)


def request(method, path, *, status=200, **kwargs):
    reply = http.request(method, path, **kwargs)
    body = reply.json()
    out.write(json.dumps({"method": method, "path": path, "status": reply.status_code, "sent": kwargs.get("json"),
                          "body": None if path.endswith("/login") else body}, ensure_ascii=False) + "\n")
    assert reply.status_code == status, (method, path, reply.status_code, body)
    return body


def state():
    now = request("GET", "/__verify/state")
    assert now["tripwires"] == [] and now["overlaps"] == [], now["tripwires"]
    return now


def control(action, number=0):
    return request("POST", f"/__verify/{action}/{number}")


def passed(label, snapshot=None):
    out.write(json.dumps({"check": label, "snapshot": snapshot}, ensure_ascii=False) + "\n")
    print(f"PASS {label}", flush=True)


def moved(now):
    return {call[0] for name, call in now["writes"] if name in ("move", "rename", "trash", "untrash")}


request("POST", "/api/v1/auth/login", data={"username": "admin", "password": "adminadmin"})
initial = state()
slots = {int(n): e["slot"] for n, e in initial["episodes"].items()}


def view(number):
    return request("GET", f"{LEDGER}/versions/{slots[number]}")


def cut(episode, edition):
    return next(m for m in episode["awaiting"] if m["edition_kind"] == edition)


def audited(number):
    assert request("POST", f"{LEDGER}/episodes/{slots[number]}/legacy-audit")["code"] == "no_file"
    return view(number)


def fill_body(episode, member):
    binding = episode["legacy_binding"]
    return {"member_id": member["member_id"], "shown_active_member_id": binding["member_id"],
            "fingerprint": binding["audit"]["fingerprint"], "shown_slot_version": episode["slot_version"]}


def attention():
    return request("GET", f"{LEDGER}/attention")


# 1. Needs you lists the old episodes a new release waits for, and swap #3 only.
found = attention()
listed = {item["slot_id"] for item in found["legacy_bindings"]}
assert {slots[n] for n in (1, 2, 9, 12)} <= listed, listed
assert [s["swap_id"] for s in found["legacy_swaps"]] == [3], found["legacy_swaps"]
assert found["legacy_swaps"][0]["actions"] == ["probe", "restore", "dismiss"]
history = {s["swap_id"]: s for s in request("GET", f"{LEDGER}/legacy-swaps")["swaps"]}
assert (history[1]["leftover"], history[1]["superseded_by"], history[1]["actions"]) == (
    False, "later_swap_done:2", []), history[1]
passed("Needs you lists the waiting old episodes and swap #3; superseded #1 is in History only", found)

# 2. A superseded swap is neither probed nor restored: nothing read or written.
control("clear")
assert request("POST", f"{LEDGER}/legacy-swaps/1/probe")["probe"]["reason"] == "superseded"
assert request("POST", f"{LEDGER}/legacy-swaps/1/restore", status=422)["code"] == "superseded"
now = state()
assert now["writes"] == [] and now["calls"] == [], now["calls"]
passed("swap #1 (superseded) answers superseded with no drive call", now)

# 3. The owner leaves swap #3 as it is: only its row changes.
control("clear")
reply = request("POST", f"{LEDGER}/legacy-swaps/3/dismiss")
assert reply["result"] == "done", reply
now = state()
assert now["writes"] == [] and now["calls"] == [], now["calls"]
retired = initial["episodes"]["6"]["retired"]
assert retired in now["paths"], "the retired file must stay where PikPak keeps it"
assert attention()["legacy_swaps"] == []
assert request("POST", f"{LEDGER}/legacy-swaps/3/dismiss", status=422)["code"] == "nothing_to_dismiss"
passed("dismiss of swap #3 writes only its row; Needs you has no old swap left", now)

# 4. 令和 E01: a fill shelves the other cut of the same download by a second op.
episode = audited(1)
chosen, other = cut(episode, "uncensored"), cut(episode, "tv")
control("clear")
reply = request("POST", f"{LEDGER}/episodes/{slots[1]}/legacy-fill", json=fill_body(episode, chosen))
assert reply["result"] == "done" and [f["result"] for f in reply["followups"]] == ["done"], reply
now = state()
assert now["paths"][chosen["file"]["file_id"]] == f"{SEASON}/Show S01E01.mkv"
assert now["paths"][other["file"]["file_id"]].startswith(f"{SEASON}/.versions/Show S01E01 - ")
assert moved(now) == {chosen["file"]["file_id"], other["file"]["file_id"]}
after = view(1)
assert after["awaiting"] == [] and [m["member_id"] for m in after["shelf"]] == [other["member_id"]]
assert slots[1] not in {i["slot_id"] for i in attention()["legacy_bindings"]}
passed("E01: fill puts the uncensored cut in place and shelves the TV cut; E01 leaves New and Needs you", now)

# 5. Prod's leftover: a fill that committed through the owner's retry left its
#    other cut waiting; it is marked extra_cut and leaves New in one shelve.
episode = audited(9)
chosen, other = cut(episode, "uncensored"), cut(episode, "tv")
control("refuse-move", 9)
control("clear")
stopped = request("POST", f"{LEDGER}/episodes/{slots[9]}/legacy-fill", json=fill_body(episode, chosen), status=202)
assert stopped["code"] == "write_refused", stopped
assert request("POST", f"{LEDGER}/ops/{stopped['op_id']}/retry")["result"] == "done"
waiting = view(9)
(extra,) = waiting["awaiting"]
assert (extra["member_id"], extra["extra_cut"]) == (other["member_id"], True), extra
assert waiting["active"]["member_id"] == chosen["member_id"]
control("clear")
reply = request("POST", f"{LEDGER}/episodes/{slots[9]}/shelve",
                json={"member_id": extra["member_id"], "shown_slot_version": waiting["slot_version"]})
assert (reply["action"], reply["result"]) == ("shelve", "done"), reply
now = state()
assert moved(now) == {other["file"]["file_id"]}, now["writes"]
assert now["paths"][other["file"]["file_id"]].startswith(f"{SEASON}/.versions/Show S01E09 - ")
assert now["paths"][chosen["file"]["file_id"]] == f"{SEASON}/Show S01E09.mkv"
final = view(9)
assert final["awaiting"] == [] and final["active"]["member_id"] == chosen["member_id"]
passed("E09: the extra cut left after a retried fill is marked and leaves New in one shelve", now)

# 6. A stale page's shelve writes nothing.
control("clear")
stale = request("POST", f"{LEDGER}/episodes/{slots[9]}/shelve",
                json={"member_id": extra["member_id"], "shown_slot_version": waiting["slot_version"]}, status=409)
assert stale["code"] == "version_conflict", stale
assert state()["writes"] == []
passed("a shelve from a stale page answers version_conflict with no write")

# 7. Needs you, E12: keep the old record over both cuts; no file moves.
episode = audited(12)
control("clear")
items = [{"slot_id": slots[12], "member_id": m["member_id"], "action": "keep",
          "shown_slot_version": episode["slot_version"]} for m in episode["awaiting"]]
reply = request("POST", f"{LEDGER}/decisions", json={"items": items})
assert [r["result"] for r in reply["results"]] == ["kept", "kept"], reply
now = state()
assert now["writes"] == []
assert slots[12] not in {i["slot_id"] for i in attention()["legacy_bindings"]}
passed("E12: keep current over both cuts leaves Needs you and moves nothing", now)

# 8. Needs you, E02: reject both cuts.
episode = view(2)
items = [{"slot_id": slots[2], "member_id": m["member_id"], "action": "reject",
          "shown_slot_version": episode["slot_version"]} for m in episode["awaiting"]]
reply = request("POST", f"{LEDGER}/decisions", json={"items": items})
assert [r["result"] for r in reply["results"]] == ["done", "done"], reply
assert slots[2] not in {i["slot_id"] for i in attention()["legacy_bindings"]}
passed("E02: reject both cuts from Needs you; it leaves Needs you")

print("ALL ITEM 25 API CHECKS PASSED", flush=True)
