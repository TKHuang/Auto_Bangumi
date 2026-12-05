"""Puts ``serve.py --item25`` in prod's Item 25 state before the UI probe:
E09 and E10 each filled with their uncensored cut through a refused move and
the owner's retry, so each TV cut still waits in the inbox beside the video
that plays (``extra_cut``), as 令和 E01/E02/E04/E05 did on ab1e9695; E01
and E12 looked at, their old video gone (``no_file``), as 令和 E08 was.

    item25_state.py PORT"""

import argparse

import httpx

parser = argparse.ArgumentParser()
parser.add_argument("port", type=int)
args = parser.parse_args()
LEDGER = "/api/v1/ledger"
http = httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False, timeout=60)
http.post("/api/v1/auth/login", data={"username": "admin", "password": "adminadmin"}).raise_for_status()
slots = {int(n): e["slot"] for n, e in http.get("/__verify/state").json()["episodes"].items()}
for number in (9, 10):
    slot = slots[number]
    assert http.post(f"{LEDGER}/episodes/{slot}/legacy-audit").json()["code"] == "no_file"
    episode = http.get(f"{LEDGER}/versions/{slot}").json()
    chosen = next(m for m in episode["awaiting"] if m["edition_kind"] == "uncensored")
    binding = episode["legacy_binding"]
    http.post(f"/__verify/refuse-move/{number}").raise_for_status()
    stopped = http.post(f"{LEDGER}/episodes/{slot}/legacy-fill", json={
        "member_id": chosen["member_id"], "shown_active_member_id": binding["member_id"],
        "fingerprint": binding["audit"]["fingerprint"], "shown_slot_version": episode["slot_version"]}).json()
    assert stopped["code"] == "write_refused", stopped
    assert http.post(f"{LEDGER}/ops/{stopped['op_id']}/retry").json()["result"] == "done"
    (extra,) = http.get(f"{LEDGER}/versions/{slot}").json()["awaiting"]
    assert extra["extra_cut"] is True, extra
for number in (1, 12):
    assert http.post(f"{LEDGER}/episodes/{slots[number]}/legacy-audit").json()["code"] == "no_file"
print("item25 state ready", flush=True)
