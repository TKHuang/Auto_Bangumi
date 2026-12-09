"""Item 31's cases over HTTP against ``serve.py --item31`` (``features/
legacy-fill.md``): prod series 105 as an earlier build left it (E22 placed,
E23–E31 discarded on a taken name, their kept files unknown to the ledger,
the card 1/10). One ledger pass takes every kept file that a read proves
still there; the card counts 10/10 (9/10 with one kept file deleted first);
a second pass reads none of them again and moves nothing. Each case is
checked in FakeDrive and SQLite. Writes one JSON line per request and check
to OUT; prints PASS per case and exits non-zero on the first failure.

    probe_item31.py PORT OUT [--gone N]"""

import argparse
import json

import httpx

parser = argparse.ArgumentParser()
parser.add_argument("port", type=int)
parser.add_argument("out")
parser.add_argument("--gone", type=int, help="delete this episode's kept file before the pass")
args = parser.parse_args()

LEDGER = "/api/v1/ledger"
SEASON = "/Bangumi-dev/Show/Season 1"
KEPT = range(23, 32)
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


def passed(label, snapshot=None):
    out.write(json.dumps({"check": label, "snapshot": snapshot}, ensure_ascii=False) + "\n")
    print(f"PASS {label}", flush=True)


def view(number):
    return request("GET", f"{LEDGER}/versions/{episodes[number]['slot']}")


def card():
    """(completed, episodes) of the series 105 card, as the home page reads it."""
    listed = {b["id"]: b for b in request("GET", "/api/v1/bangumi/get/all")}
    done = request("GET", "/api/v1/bangumi/completion-status")
    return done.get(str(bangumi)), listed[bangumi]["episode_count"]


def stats_of(now, file_ids):
    return [call for name, call in now["calls"] if name == "stat" and call[0] in file_ids]


request("POST", "/api/v1/auth/login", data={"username": "admin", "password": "adminadmin"})
initial = state()
episodes = {int(n): e for n, e in initial["episodes"].items()}
bangumi = episodes[22]["bangumi"]
theirs = {n: episodes[n]["theirs"] for n in KEPT}

assert card() == (1, 10), card()
for number in KEPT:
    shown = view(number)
    assert shown["active"] is None and shown["awaiting"] == [], shown
    assert [m["can_take_back"] for m in shown["rejected"]] == [True], shown["rejected"]
    assert initial["paths"][theirs[number]] == f"{SEASON}/Show S01E{number}.mkv"
assert view(22)["active"]["torrent_id"] is not None
assert request("GET", f"{LEDGER}/attention")["ops"] == []
passed("series 105 as prod left it: E22 plays, E23-E31 have no official video though their files hold the "
       "names, nothing waits under Needs you, and the card reads 1/10", initial["ops"])

gone = args.gone
if gone is not None:
    request("POST", f"/__verify/kept-gone/{gone}")
request("POST", "/__verify/clear/0")
request("POST", "/__verify/recover/0")
now = state()
taken = [n for n in KEPT if n != gone]
for number in taken:
    shown = view(number)
    active = shown["active"]
    assert active and active["torrent_id"] is None and active["torrent_name"] == "", shown
    assert active["file"]["file_id"] == theirs[number] and active["file"]["placement"] == "official", active
    assert active["file"]["name"] == f"Show S01E{number}.mkv" and active["is_active"], active
    assert shown["awaiting"] == [] and [m["can_take_back"] for m in shown["rejected"]] == [True], shown
    assert now["paths"][theirs[number]] == f"{SEASON}/Show S01E{number}.mkv"
assert not {call[0] for _, call in now["writes"]} & set(theirs.values()), now["writes"]
assert len(stats_of(now, set(theirs.values()))) == len(KEPT), stats_of(now, set(theirs.values()))
expected = (9, 10) if gone is not None else (10, 10)
assert card() == expected, card()
if gone is not None:
    shown = view(gone)
    assert shown["active"] is None, shown
    assert theirs[gone] not in now["paths"]
passed(f"one ledger pass reads each kept file once, takes {len(taken)} as official videos with no torrent and "
       f"no write, and the card reads {expected[0]}/{expected[1]}", now["calls"])

request("POST", "/__verify/clear/0")
request("POST", "/__verify/recover/0")
request("POST", "/__verify/recover/0")
again = state()
assert stats_of(again, set(theirs.values())) == [], stats_of(again, set(theirs.values()))
assert not {call[0] for _, call in again["writes"]} & set(theirs.values()), again["writes"]
assert card() == expected, card()
passed("two more passes read none of the kept files again and change nothing", again["calls"])

(item,) = [m for m in view(23)["rejected"]]
(back,) = request("POST", f"{LEDGER}/decisions", json={"items": [{
    "slot_id": episodes[23]["slot"], "member_id": item["member_id"], "action": "take_back",
    "shown_slot_version": view(23)["slot_version"]}]})["results"]
assert (back["action"], back["result"]) == ("take_back", "done"), back
shown = view(23)
assert shown["active"]["file"]["file_id"] == theirs[23], shown["active"]
assert [m["member_id"] for m in shown["awaiting"]] == [item["member_id"]], shown["awaiting"]
assert card() == expected, card()
passed("E23's discarded download taken back waits beside the kept file, which keeps playing", shown)

print("ALL ITEM 31 API CHECKS PASSED", flush=True)
