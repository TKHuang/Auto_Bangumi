"""The homepage card's X/Y over HTTP against ``serve.py --card-status``
(``features/home-card-status.md``): the card exists to show PikPak errors at
a glance, the moment the page opens, and to show a re-download at once. One
card of three placed episodes (3/3). In order: the startup scan warmed the
snapshot; a hung scan never holds up ``/get/all``; a scan that sees E02
broken takes it away; a failed scan keeps that; the card disabled with its
files, a scan, and enabled again still shows E02 broken at once; a
re-download of E03 counts it out with no scan in between, a scan while it
downloads again does not read it (not done), so its old task's error is
never published, and the new download completing counts it again.
Writes one JSON line per request and check to OUT; prints PASS per case and
exits non-zero on the first failure.

    probe_card_status.py PORT OUT"""

import argparse
import json
import time

import httpx

parser = argparse.ArgumentParser()
parser.add_argument("port", type=int)
parser.add_argument("out")
args = parser.parse_args()

out = open(args.out, "w", buffering=1)
http = httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False, timeout=60)


def request(method, path, *, status=200, **kwargs):
    reply = http.request(method, path, **kwargs)
    body = reply.json()
    out.write(json.dumps({"method": method, "path": path, "status": reply.status_code,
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


def card():
    """(completed, episodes) of the card, as the home page reads it, and how
    long the read took."""
    started = time.monotonic()
    listed = {b["id"]: b for b in request("GET", "/api/v1/bangumi/get/all")}
    took = time.monotonic() - started
    return (listed[bangumi]["completed_count"], listed[bangumi]["episode_count"]), took


def cloud(action):
    return request("POST", f"/__verify/cloud/{action}")


def asked_downloader(since):
    """Every downloader call since ``since``: a scan, a status list, a factory."""
    return state()["factory"][since:]


request("POST", "/api/v1/auth/login", data={"username": "admin", "password": "adminadmin"})
episodes = {int(n): e for n, e in state()["episodes"].items()}
bangumi = episodes[1]["bangumi"]

deadline = time.monotonic() + 10
while request("GET", "/__verify/cloud")["scans"] < 1:
    assert time.monotonic() < deadline, "the startup scan never ran"
    time.sleep(0.05)
warm = request("GET", "/__verify/cloud")
assert warm["published"] == {e["hash"]: "completed" for e in episodes.values()}, warm
shown, _ = card()
assert shown == (3, 3), shown
passed("the cloud_status schedule ran at startup and published every done hash; the card reads 3/3", warm)

cloud("hang")
hung = cloud("scan")
assert hung["scans"] == warm["scans"], hung
factory = len(state()["factory"])
shown, took = card()
assert shown == (3, 3) and took < 0.3, (shown, took)
assert asked_downloader(factory) == [], "the card list asked the downloader"
passed(f"while a scan hangs, /get/all answers 3/3 in {took * 1000:.0f} ms without the downloader")
released = cloud("release")
deadline = time.monotonic() + 10
while request("GET", "/__verify/cloud")["scans"] == hung["scans"]:
    assert time.monotonic() < deadline, "the released scan never finished"
    time.sleep(0.05)

request("POST", "/__verify/cloud/state/2/error")
broken = cloud("scan")
assert broken["published"][episodes[2]["hash"]] == "error", broken
shown, _ = card()
assert shown == (2, 3), shown
passed("a scan that sees E02's task in error takes it away: 2/3", broken)

cloud("fail")
failed = cloud("scan")
assert failed["last_error"] and "PikPak unreachable" in failed["last_error"], failed
assert failed["seen_at"] == broken["seen_at"] and failed["published"] == broken["published"], failed
shown, _ = card()
assert shown == (2, 3), shown
passed("a scan that fails keeps the last one: still 2/3, the error logged", failed)
cloud("answer")

shown_card = {"cards": {str(bangumi): request("GET", f"/api/v1/bangumi/get/{bangumi}")["version"]}}
request("DELETE", f"/api/v1/bangumi/disable/{bangumi}", params={"file": "false"}, json={"shown": shown_card})
factory = len(state()["factory"])
idle = cloud("scan")
assert idle["scans"] == failed["scans"] + 1 and asked_downloader(factory) == [], idle
assert idle["seen_at"] == broken["seen_at"] and idle["published"] == broken["published"], idle
request("PATCH", f"/api/v1/bangumi/enable/{bangumi}")
shown, _ = card()
assert shown == (2, 3), shown
assert asked_downloader(factory) == [], "enable or the card list asked the downloader"
passed("disabled with its files, a scan that asks nothing, enabled: E02's known error is on the card "
       "at once, 2/3, with no downloader", idle)

before = request("GET", "/__verify/cloud")
e03 = episodes[3]["hash"]
answer = request("POST", "/api/v1/bangumi/torrent/download", params={"torrent_id": episodes[3]["torrent"]})
shown, _ = card()
assert shown == (1, 3), shown
assert request("GET", "/__verify/cloud")["scans"] == before["scans"], "a scan ran in between"
passed("Download on E03 counts it out at once, with no scan in between: 1/3", answer)

deadline = time.monotonic() + 10
while not any(name == "submit" for name, _ in state()["writes"]):
    assert time.monotonic() < deadline, "the re-download was never sent"
    time.sleep(0.05)
request("POST", "/__verify/cloud/state/3/error")
unread = cloud("scan")
assert unread["published"][e03] == "completed" and unread["seen_at"][e03] == before["seen_at"][e03], unread
shown, _ = card()
assert shown == (1, 3), shown
request("POST", "/__verify/cloud/finish/3")
request("POST", "/__verify/recover/0")
shown, _ = card()
assert shown == (2, 3), shown
passed("a scan while E03 downloads again does not read it, so its old task's error is never published; "
       "its new download completes: 2/3", unread)

print("ALL CARD STATUS API CHECKS PASSED", flush=True)
