"""The legacy-fill cases over HTTP against ``serve.py`` (``features/
legacy-fill.md``), each checked in FakeDrive and SQLite. Writes one JSON line
per request and check to OUT; prints PASS per case and exits non-zero on the
first failure.

    probe_api.py PORT OUT [--qb PORT]"""

import argparse
import json

import httpx

parser = argparse.ArgumentParser()
parser.add_argument("port", type=int)
parser.add_argument("out")
parser.add_argument("--qb", type=int)
args = parser.parse_args()
LEDGER = "/api/v1/ledger"
SEASON = "/Bangumi-dev/Show/Season 1"
out = open(args.out, "w", buffering=1)


class Server:
    def __init__(self, port: int):
        self.port = port
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=60)

    def reconnect(self):
        """A fresh connection with the same login, after the server dropped one."""
        cookies = self.http.cookies
        self.http.close()
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.port}", trust_env=False, timeout=60,
                                 cookies=cookies)

    def request(self, method, path, *, status=200, **kwargs):
        reply = self.http.request(method, path, **kwargs)
        body = reply.json()
        logged = {"method": method, "path": path, "status": reply.status_code, "sent": kwargs.get("json")}
        if not path.endswith("/login"):
            logged["body"] = body
        out.write(json.dumps(logged, ensure_ascii=False) + "\n")
        assert reply.status_code == status, logged
        return body

    def state(self):
        now = self.request("GET", "/__verify/state")
        assert now["tripwires"] == [] and now["overlaps"] == [], now["tripwires"]
        return now

    def control(self, action, number=0):
        return self.request("POST", f"/__verify/{action}/{number}")

    def login(self):
        self.request("GET", "/api/v1/health")
        self.request("POST", "/api/v1/auth/login", data={"username": "admin", "password": "adminadmin"})
        before = len(self.state()["factory"])
        cards = self.request("GET", "/api/v1/bangumi/get/all")
        assert all(c["deleted"] or isinstance(c["completed_count"], int) for c in cards), cards
        assert self.state()["factory"][before:] == [], "the card list asked the downloader"


def passed(label, snapshot=None):
    out.write(json.dumps({"check": label, "snapshot": snapshot}, ensure_ascii=False) + "\n")
    print(f"PASS {label}", flush=True)


app = Server(args.port)
app.login()
passed("get/all answered the card counts without the downloader")
initial = app.state()
slots = {int(n): e["slot"] for n, e in initial["episodes"].items()}


def view(number):
    for show in app.request("GET", f"{LEDGER}/versions")["shows"]:
        for episode in show["episodes"]:
            if episode["slot_id"] == slots[number]:
                return episode
    raise AssertionError(f"E{number:02d} is not listed")


def audited(number):
    reply = app.request("POST", f"{LEDGER}/episodes/{slots[number]}/legacy-audit")
    assert reply["code"] == "no_file", reply
    return view(number)


def cut(episode, edition):
    return next(m for m in episode["awaiting"] if m["edition_kind"] == edition)


def body(episode, member):
    binding = episode["legacy_binding"]
    return {"member_id": member["member_id"], "shown_active_member_id": binding["member_id"],
            "fingerprint": binding["audit"]["fingerprint"], "shown_slot_version": episode["slot_version"]}


def fill(number, episode, member, status):
    app.control("clear")
    return app.request("POST", f"{LEDGER}/episodes/{slots[number]}/legacy-fill", json=body(episode, member),
                       status=status)


def retry(op_id, status):
    app.control("clear")
    return app.request("POST", f"{LEDGER}/ops/{op_id}/retry", status=status)


def moved(now):
    return {call[0] for name, call in now["writes"] if name in ("move", "rename", "trash", "untrash")}


def kept_old(now, number):
    old = initial["episodes"][str(number)]["old_member"]
    member = next(m for m in now["members"] if m[0] == old)
    assert member[2] is None and member[3] != "rejected", member
    assert str(old) in now["audits"], "the old version's audit row is gone"


def in_inbox(now, file_id):
    assert now["paths"][file_id].startswith("/Bangumi-dev-inbox/a/"), now["paths"][file_id]


def filled(number, picked, other):
    """Item 25: the fill op moves the picked video alone; once it committed,
    the same request shelves the other cut by its own op (``followups``)."""
    episode = audited(number)
    chosen, sibling = cut(episode, picked), cut(episode, other)
    reply = fill(number, episode, chosen, 200)
    assert (reply["result"], reply["action"]) == ("done", "legacy_fill"), reply
    (followup,) = reply["followups"]
    assert (followup["action"], followup["result"], followup["member_id"]) == (
        "shelve", "done", sibling["member_id"]), followup
    now = app.state()
    video, other_video = chosen["file"]["file_id"], sibling["file"]["file_id"]
    assert now["paths"][video] == f"{SEASON}/Show S01E{number:02d}.mkv"
    assert now["paths"][other_video].startswith(f"{SEASON}/.versions/Show S01E{number:02d} - "), now["paths"]
    assert moved(now) == {video, other_video}
    last_move = max(i for i, (name, call) in enumerate(now["calls"]) if name == "move" and call[0] == video)
    assert any(name == "stat" and call[0] == video for name, call in now["calls"][last_move + 1:])
    for path in now["paths"].values():
        assert not path.startswith(f"{SEASON}/Show S01E{number:02d}.") or path.endswith(".mkv"), path
    kept_old(now, number)
    (op,) = [o for o in now["ops"] if o["id"] == reply["op_id"]]
    assert (op["kind"], op["trigger"], op["state"]) == ("place", "owner", "committed"), op
    assert op["scope"] == {"account_key": op["scope"]["account_key"], "season_path": SEASON,
                           "season_folder_id": now["season"], "slot_id": slots[number],
                           "official_name": f"Show S01E{number:02d}.mkv"}, op["scope"]
    (shelved,) = [o for o in now["ops"] if o["id"] == followup["op_id"]]
    assert (shelved["kind"], shelved["trigger"], shelved["state"], shelved["scope"]) == (
        "place", "owner", "committed", None), shelved
    after = view(number)
    assert after["active"]["member_id"] == chosen["member_id"]
    assert after["awaiting"] == [] and [m["member_id"] for m in after["shelf"]] == [sibling["member_id"]]
    again = app.request("POST", f"{LEDGER}/episodes/{slots[number]}/legacy-fill", json=body(episode, sibling),
                        status=422)
    assert again["code"] == "not_legacy", again
    passed(f"E{number:02d} {picked}: the picked video filled, its other cut shelved by a second op; old record kept",
           now)


def refused_then(number, picked="tv"):
    """A fill whose move into the Season folder the drive refused."""
    episode = audited(number)
    chosen = cut(episode, picked)
    app.control("refuse-move", number)
    reply = fill(number, episode, chosen, 202)
    assert (reply["result"], reply["code"]) == ("needs_owner", "write_refused"), reply
    now = app.state()
    assert "/ops/" in now["paths"][chosen["file"]["file_id"]]
    return episode, chosen, reply["op_id"]


filled(1, "tv", "uncensored")
filled(2, "uncensored", "tv")

episode = audited(3)
subtitle = initial["episodes"]["3"]["old_subtitle"]
assert [(r["name"], r["why"]) for r in episode["legacy_binding"]["audit"]["related"]] == [
    ("Show S01E03.eng.srt", "subtitle")]
reply = fill(3, episode, cut(episode, "tv"), 422)
assert reply["code"] == "old_subtitle_present" and "Show S01E03.eng.srt" in reply["detail"], reply
now = app.state()
assert now["writes"] == [] and now["paths"][subtitle] == f"{SEASON}/Show S01E03.eng.srt"
assert subtitle not in now["ledger_files"]
passed("E03: an old subtitle of the official name blocks the fill, named, untouched and untracked", now)

episode, chosen, op_id = refused_then(4)
app.control("swap-seasons")
reply = retry(op_id, 202)
assert (reply["result"], reply["code"]) == ("needs_owner", "fill_season_changed"), reply
now = app.state()
assert now["writes"] == [] and "/ops/" in now["paths"][chosen["file"]["file_id"]]
kept_old(now, 4)
in_inbox(now, cut(episode, "uncensored")["file"]["file_id"])
passed("E04: a retry after the Season folder was renamed (another folder took its path) sends nothing", now)
app.control("swap-seasons")
reply = retry(op_id, 200)
assert reply["result"] == "done", reply
now = app.state()
assert now["paths"][chosen["file"]["file_id"]] == f"{SEASON}/Show S01E04.mkv"
assert moved(now) == {chosen["file"]["file_id"]}
passed("E04: with the folder put back, the same-season retry completes", now)

episode, chosen, op_id = refused_then(5)
dropped = app.control("occupy", 5)["id"]
reply = retry(op_id, 202)
assert (reply["result"], reply["code"]) == ("needs_owner", "name_taken"), reply
now = app.state()
assert now["writes"] == [] and now["paths"][dropped] == f"{SEASON}/Show S01E05.mp4"
passed("E05: a retry with a same-stem video already visible stops, nothing written or touched", now)

episode = audited(7)
app.control("unreadable", 7)
reply = fill(7, episode, cut(episode, "tv"), 202)
assert (reply["result"], reply["code"]) == ("waiting", "listing_incomplete"), reply
assert app.state()["writes"] == []
app.control("readable", 7)
filled(7, "tv", "uncensored")
passed("E07: an unreadable Season folder waits with no write; read again, the fill completes")

episode, chosen, op_id = refused_then(9, "uncensored")
reply = retry(op_id, 200)
assert reply["result"] == "done", reply
now = app.state()
assert now["paths"][chosen["file"]["file_id"]] == f"{SEASON}/Show S01E09.mkv"
assert moved(now) == {chosen["file"]["file_id"]}
in_inbox(now, cut(episode, "tv")["file"]["file_id"])
kept_old(now, 9)
passed("E09: an explicit refusal, then the owner's retry in the same season, completes", now)


def op_of(now, op_id):
    (op,) = [o for o in now["ops"] if o["id"] == op_id]
    return op


def no_op_folder(now, op_id):
    assert not any(name == "ensure_folder" for name, _ in now["calls"]), now["calls"]
    assert not any(f"/ops/{op_id}" in path for path in now["paths"].values())


episode = audited(10)
chosen = cut(episode, "tv")
app.control("refuse-folder", 10)
app.control("clear")
try:
    raw = app.http.post(f"{LEDGER}/episodes/{slots[10]}/legacy-fill", json=body(episode, chosen))
    answered = {"status": raw.status_code, "text": raw.text[:200]}
except httpx.HTTPError as error:
    answered = {"error": repr(error)}
out.write(json.dumps({"method": "POST", "path": "legacy-fill E10, its folder refused", **answered}) + "\n")
app.reconnect()
now = app.state()
(op_id,) = [o["id"] for o in now["ops"] if o["slot"] == slots[10]]
assert (op_of(now, op_id)["state"], op_of(now, op_id)["prepared"]) == ("planned", None), op_of(now, op_id)
assert op_of(now, op_id)["scope"] is not None
in_inbox(now, chosen["file"]["file_id"])
app.control("unreadable", 10)
app.control("clear")
app.control("recover")
now = app.state()
assert now["writes"] == [] and op_of(now, op_id)["state"] == "planned", (now["writes"], op_of(now, op_id))
no_op_folder(now, op_id)
app.control("readable", 10)
passed("E10: a planned fill whose Season folder cannot be listed in full waits; no folder made, nothing written",
       now)
app.control("swap-seasons")
app.control("clear")
app.control("recover")
now = app.state()
op = op_of(now, op_id)
assert (op["state"], op["code"], op["prepared"]) == ("needs_owner", "fill_season_changed", None), op
assert now["writes"] == [], now["writes"]
no_op_folder(now, op_id)
in_inbox(now, chosen["file"]["file_id"])
kept_old(now, 10)
passed("E10: a planned fill reads its Season folder before its first write; renamed, it stops with no folder", now)
app.control("swap-seasons")
reply = retry(op_id, 200)
assert reply["result"] == "done", reply
now = app.state()
assert [call for name, call in now["writes"] if name == "ensure_folder"] == [
    [f"/Bangumi-dev-inbox/ops/{op_id}/prepared"]], now["writes"]
assert now["paths"][chosen["file"]["file_id"]] == f"{SEASON}/Show S01E10.mkv"
assert moved(now) == {chosen["file"]["file_id"]}
in_inbox(now, cut(episode, "uncensored")["file"]["file_id"])
passed("E10: with the folder put back, the retry makes the folder once and completes", now)

episode, chosen, op_id = refused_then(11)
app.control("drop-scope", op_id)
app.control("swap-seasons")
for attempt in (1, 2):
    reply = retry(op_id, 202)
    assert (reply["result"], reply["code"]) == ("needs_owner", "fill_scope_missing"), reply
    now = app.state()
    assert now["writes"] == [], now["writes"]
    assert "/ops/" in now["paths"][chosen["file"]["file_id"]]
    assert op_of(now, op_id)["scope"] is None
kept_old(now, 11)
in_inbox(now, cut(episode, "uncensored")["file"]["file_id"])
app.control("swap-seasons")
passed("E11: a fill with no approved scope (as 9c184671 left it) stops fill_scope_missing on every retry; "
       "nothing written into the renamed folder", now)

url = f"{LEDGER}/episodes/{slots[6]}"
assert app.request("POST", f"{url}/legacy-audit")["code"] == "candidate"
shown = view(6)
reply = fill(6, shown, cut(shown, "tv"), 422)
assert reply["code"] == "not_audited", reply
binding = shown["legacy_binding"]
old_file = initial["episodes"]["6"]["old_file"]
app.request("POST", f"{url}/legacy-bind", json={"member_id": binding["member_id"], "file_id": old_file,
                                                "fingerprint": binding["audit"]["fingerprint"],
                                                "shown_slot_version": shown["slot_version"]})
bound = view(6)
app.control("clear")
reply = app.request("POST", f"{url}/replace", json={"member_id": cut(bound, "uncensored")["member_id"],
                                                    "shown_slot_version": bound["slot_version"]})
assert reply["result"] == "done", reply
now = app.state()
assert now["paths"][old_file].startswith(f"{SEASON}/.versions/")
assert now["paths"][cut(bound, "uncensored")["file"]["file_id"]] == f"{SEASON}/Show S01E06.mkv"
passed("E06: a bound old video is replaced as before (fill refused, bind, Replace)", now)

episode = audited(8)
chosen = cut(episode, "tv")
app.control("late-occupy", 8)
reply = fill(8, episode, chosen, 200)
now = app.state()
names = sorted(p.rsplit("/", 1)[1] for p in now["paths"].values()
               if p.startswith(f"{SEASON}/Show S01E08"))
assert names == ["Show S01E08.mkv", "Show S01E08.mp4"], names
assert not any(name == "trash" for name, _ in now["writes"])
passed("E08 (known limit, not fixed): a video dropped between the last check and the move is neither "
       "overwritten nor deleted; both stay", now)

if args.qb:
    qb = Server(args.qb)
    qb.login()
    reply = qb.request("POST", f"{LEDGER}/episodes/{slots[1]}/legacy-fill",
                       json={"member_id": 1, "shown_active_member_id": 1, "fingerprint": "x",
                             "shown_slot_version": 1}, status=409)
    assert reply["code"] == "ledger_disabled", reply
    now = qb.state()
    assert now["writes"] == [] and now["ops"] == []
    passed("qBittorrent: legacy-fill answers ledger_disabled and writes nothing", now)

print("ALL API CHECKS PASSED", flush=True)
