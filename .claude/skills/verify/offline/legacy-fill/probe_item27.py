"""Item 27's cases over HTTP against ``serve.py --item27`` (``features/
legacy-fill.md``): no dead end in New or Needs you, and every answer in one
batch. Each case is checked in FakeDrive and SQLite. Writes one JSON line per
request and check to OUT; prints PASS per case and exits non-zero on the
first failure.

    probe_item27.py PORT OUT"""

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


def passed(label, snapshot=None):
    out.write(json.dumps({"check": label, "snapshot": snapshot}, ensure_ascii=False) + "\n")
    print(f"PASS {label}", flush=True)


def touched(now):
    return {call[0] for name, call in now["writes"] if name in ("move", "rename", "trash", "untrash")}


def answer(items):
    return request("POST", f"{LEDGER}/answers", json={"items": items})["results"]


def decide(items):
    return request("POST", f"{LEDGER}/decisions", json={"items": items})["results"]


def view(number):
    return request("GET", f"{LEDGER}/versions/{episodes[number]['slot']}")


request("POST", "/api/v1/auth/login", data={"username": "admin", "password": "adminadmin"})
initial = state()
episodes = {int(n): e for n, e in initial["episodes"].items()}
ops = {o["slot"]: o for o in initial["ops"] if o["state"] == "needs_owner"}
stopped = {n: ops[episodes[n]["slot"]]["id"] for n in (13, 14, 15)}

attention = request("GET", f"{LEDGER}/attention")
listed = {o["op_id"]: o for o in attention["ops"]}
for number, op_id in stopped.items():
    item = listed[op_id]
    assert item["error_code"] == "name_taken", item
    assert item["actions"] == ["retry", "discard"], item
    assert item["name_taken"] == f"Show S01E{number}.mkv", item
passed("E13-E15 wait under Needs you on name_taken, name the file and offer discard beside retry", attention["ops"])

shown = view(16)
assert shown["active"] is None and len(shown["awaiting"]) == 1, shown
waiting = shown["awaiting"][0]
(refused,) = decide([{"slot_id": shown["slot_id"], "member_id": waiting["member_id"], "action": "replace",
                      "shown_slot_version": shown["slot_version"]}])
assert refused["code"] == "no_official_video", refused
request("POST", "/__verify/clear/0")
(placed,) = decide([{"slot_id": shown["slot_id"], "member_id": waiting["member_id"], "action": "place",
                     "shown_slot_version": shown["slot_version"]}])
assert (placed["action"], placed["result"]) == ("place", "done"), placed
after = view(16)
assert after["active"]["member_id"] and after["awaiting"] == [], after
now = state()
assert f"{SEASON}/Show S01E16.mkv" in now["paths"].values(), now["paths"]
passed("E16 (prod slot 923): Replace answers no_official_video, Place this puts the waiting release in", after)

before = state()
theirs = {n: episodes[n]["theirs"] for n in (13, 14)}
request("POST", "/__verify/clear/0")
results = answer([{"kind": "op", "id": stopped[13], "action": "discard"},
                  {"kind": "op", "id": stopped[14], "action": "discard"}])
assert [(r["action"], r["result"]) for r in results] == [("discard", "done")] * 2, results
now = state()
by_id = {o["id"]: o for o in now["ops"]}
rejects = [o for o in now["ops"] if o["kind"] == "reject" and o["state"] == "committed"]
assert len(rejects) == 2, now["ops"]
assert len([name for name, _ in now["writes"] if name == "trash"]) >= 2, now["writes"]
for number, file_id in theirs.items():
    assert now["paths"][file_id] == f"{SEASON}/Show S01E{number}.mkv", now["paths"].get(file_id)
    assert file_id not in touched(now), (file_id, now["writes"])
    assert by_id[stopped[number]]["state"] == "rolled_back", by_id[stopped[number]]
left = request("GET", f"{LEDGER}/attention")
assert [o["op_id"] for o in left["ops"]] == [stopped[15]], left["ops"]
for number in (13, 14):
    gone = view(number)
    kept = gone["active"]
    assert kept and kept["torrent_id"] is None and kept["file"]["file_id"] == theirs[number], gone
    assert kept["file"]["name"] == f"Show S01E{number}.mkv" and gone["awaiting"] == [], gone
    assert gone["rejected"] and gone["rejected"][0]["can_take_back"], gone
passed("discard E13 and E14 in one request: their files stay under the name, the downloads go to the trash, "
       "the kept files are the episodes' official videos (Item 31) and they leave Needs you", now["writes"])

request("POST", "/__verify/clear/0")
(again,) = answer([{"kind": "op", "id": stopped[15], "action": "retry"}])
assert (again["result"], again["code"]) == ("needs_owner", "name_taken"), again
assert not touched(state())
passed("retry of E15 stops on the same taken name and moves nothing; discard stays offered")

(wrong,) = answer([{"kind": "op", "id": stopped[13], "action": "discard"}])
assert wrong["result"] == "refused", wrong
request("POST", f"{LEDGER}/answers", status=422, json={"items": [{"kind": "attempt", "id": 1, "action": "discard"}]})
passed("a second discard is refused, and an action of another kind is refused by the schema")

items = []
for number in (17, 18):
    shown = view(number)
    binding = shown["legacy_binding"]
    (release,) = shown["awaiting"]
    items.append({"slot_id": shown["slot_id"], "member_id": release["member_id"], "action": "fill",
                  "shown_slot_version": shown["slot_version"], "shown_active_member_id": binding["member_id"],
                  "fingerprint": binding["audit"]["fingerprint"]})
request("POST", f"{LEDGER}/decisions", status=422,
        json={"items": [{k: v for k, v in items[0].items() if k != "fingerprint"}]})
results = decide(items)
assert [(r["action"], r["result"]) for r in results] == [("fill", "done")] * 2, results
now = state()
for number in (17, 18):
    assert f"{SEASON}/Show S01E{number}.mkv" in now["paths"].values()
    assert view(number)["awaiting"] == []
passed("fill of E17 and E18 in one /decisions request: both under their official names", results)

shown = view(19)
assert shown["active"] is None and len(shown["awaiting"]) == 2, shown
cuts = {m["edition_kind"]: m for m in shown["awaiting"]}
tv, uncensored = cuts["tv"], cuts["uncensored"]
(placed,) = decide([{"slot_id": shown["slot_id"], "member_id": tv["member_id"], "action": "place",
                     "shown_slot_version": shown["slot_version"]}])
assert (placed["action"], placed["result"]) == ("place", "done"), placed
after = view(19)
assert after["active"]["file"]["file_id"] == tv["file"]["file_id"], after["active"]
assert [m["file"]["file_id"] for m in after["shelf"]] == [uncensored["file"]["file_id"]], after["shelf"]
now = state()
assert now["paths"][tv["file"]["file_id"]] == f"{SEASON}/Show S01E19.mkv", now["paths"].get(tv["file"]["file_id"])
assert now["paths"][uncensored["file"]["file_id"]].startswith(f"{SEASON}/.versions/")
passed("E19 (two cuts of one download): Place this on the TV cut puts the TV cut under the official name "
       "and the uncensored cut on .versions/", after)

print("ALL ITEM 27 API CHECKS PASSED", flush=True)
