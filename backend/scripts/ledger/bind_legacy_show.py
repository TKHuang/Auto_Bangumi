"""Bind every old video of one show to the file ledger, through the app's
own API: the same audit and confirm the version center's "Old videos" runs,
one episode after another. It never talks to PikPak, the database or Mikan
itself, and the API it calls writes nothing to the cloud.

Usage (from backend/, with the app running):

  AB_URL=http://127.0.0.1:7892 AB_USERNAME=admin AB_PASSWORD=... \\
      uv run python -m scripts.ledger.bind_legacy_show --bangumi-id 63 --dry-run
  ... --bangumi-id 63 --confirm

``--dry-run`` audits each episode whose official video needs binding (it
reads the Season folder and keeps what it saw) and prints what it found.
``--confirm`` audits them the same way and binds only when every one of them
has exactly one unblocked candidate; otherwise it binds nothing and prints
the episodes the owner settles in the version center first. Episodes already
bound are skipped, so a second run binds nothing more. Any answer it does not
expect (a 5xx, a refusal, a folder it could not read) or no answer at all (a
timeout, a lost connection) stops it at once, naming what it bound so far.

Exit codes: 0 done, 1 stopped on an answer, 2 an episode needs the owner.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

LEDGER = "/api/v1/ledger"


class Stopped(Exception):
    """An answer the script does not go on from."""


@dataclass
class Episode:
    slot_id: int
    key: str
    member_id: int
    slot_version: int
    code: str
    fingerprint: Optional[str] = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    subtitles: list[str] = field(default_factory=list)
    bound: bool = False

    @property
    def bindable(self) -> bool:
        return (self.code == "candidate" and len(self.candidates) == 1
                and not self.candidates[0].get("blocked") and self.fingerprint is not None)

    def line(self) -> str:
        found = ", ".join(f"{c['name']} ({c['size']} B{', ' + c['blocked'] if c.get('blocked') else ''})"
                          for c in self.candidates) or "-"
        subs = f"  subtitles: {', '.join(self.subtitles)}" if self.subtitles else ""
        done = "  -> bound" if self.bound else ""
        return f"{self.key:<8} slot {self.slot_id:<6} {self.code:<24} {found}{subs}{done}"


async def _call(client: httpx.AsyncClient, method: str, path: str, *, ok: tuple[int, ...] = (200,),
                **kwargs: Any) -> dict[str, Any]:
    try:
        reply = await client.request(method, path, **kwargs)
    except httpx.RequestError as e:
        raise Stopped(f"{method} {path} got no answer ({type(e).__name__}: {e}); it may still have "
                      "reached the app, so run --dry-run again to see what is bound") from e
    try:
        body = reply.json()
    except ValueError:
        body = {"text": reply.text[:200]}
    if reply.status_code not in ok:
        raise Stopped(f"{method} {path} answered {reply.status_code}: {body}")
    return body


async def _unbound(client: httpx.AsyncClient, bangumi_id: int) -> list[dict[str, Any]]:
    view = await _call(client, "GET", f"{LEDGER}/versions", params={"bangumi_id": bangumi_id})
    if not view.get("shows"):
        raise Stopped(f"bangumi {bangumi_id} has no episodes in the version center")
    return [e for show in view["shows"] for e in show["episodes"] if e.get("legacy_binding") is not None]


async def _audit(client: httpx.AsyncClient, shown: dict[str, Any]) -> Episode:
    slot_id = shown["slot_id"]
    if shown.get("op_id") is not None:
        raise Stopped(f"{shown['episode_key']}: op {shown['op_id']} is changing this episode")
    decision = await _call(client, "POST", f"{LEDGER}/episodes/{slot_id}/legacy-audit")
    if decision.get("result") != "done":
        raise Stopped(f"{shown['episode_key']}: the audit answered {decision}")
    now = await _call(client, "GET", f"{LEDGER}/versions/{slot_id}")
    binding = now.get("legacy_binding") or {}
    audit = binding.get("audit") or {}
    return Episode(
        slot_id=slot_id, key=now["episode_key"], member_id=binding.get("member_id", 0),
        slot_version=now["slot_version"], code=audit.get("reason", decision.get("code") or "unknown"),
        fingerprint=audit.get("fingerprint"), candidates=list(audit.get("candidates") or []),
        subtitles=[r["name"] for r in audit.get("related") or [] if r.get("why") == "subtitle"],
    )


async def _bind(client: httpx.AsyncClient, episode: Episode) -> None:
    body = {"member_id": episode.member_id, "file_id": episode.candidates[0]["file_id"],
            "fingerprint": episode.fingerprint, "shown_slot_version": episode.slot_version}
    decision = await _call(client, "POST", f"{LEDGER}/episodes/{episode.slot_id}/legacy-bind", json=body)
    if decision.get("result") != "done":
        raise Stopped(f"{episode.key}: the bind answered {decision}")
    episode.bound = True


async def run(client: httpx.AsyncClient, bangumi_id: int, *, confirm: bool, out=print) -> int:
    """Audit, then (``confirm``) bind every old video of the show's season."""
    episodes: list[Episode] = []
    try:
        for shown in await _unbound(client, bangumi_id):
            episodes.append(await _audit(client, shown))
        for episode in episodes:
            out(episode.line())
        if not episodes:
            out(f"bangumi {bangumi_id}: every episode is bound already")
            return 0
        waiting = [e for e in episodes if not e.bindable]
        if waiting:
            out(f"{len(waiting)} episode(s) need the owner in the version center first: "
                + ", ".join(f"{e.key} ({e.code})" for e in waiting))
            if confirm:
                out("nothing was bound")
            return 2
        if not confirm:
            out(f"dry run: {len(episodes)} episode(s) would be bound; run again with --confirm")
            return 0
        for episode in episodes:
            await _bind(client, episode)
            out(episode.line())
        out(f"bound {len(episodes)} episode(s)")
        return 0
    except Stopped as stop:
        bound = [e.key for e in episodes if e.bound]
        out(f"stopped: {stop}")
        out(f"bound before the stop: {', '.join(bound) or 'none'}")
        return 1


async def _main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--bangumi-id", type=int, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--confirm", action="store_true")
    parser.add_argument("--url", default=os.environ.get("AB_URL", "http://127.0.0.1:7892"))
    args = parser.parse_args(argv)
    username, password = os.environ.get("AB_USERNAME"), os.environ.get("AB_PASSWORD")
    if not username or not password:
        parser.error("set AB_USERNAME and AB_PASSWORD")
    async with httpx.AsyncClient(base_url=args.url, trust_env=False, timeout=120) as client:
        try:
            await _call(client, "POST", "/api/v1/auth/login",
                        data={"username": username, "password": password})
        except Stopped as stop:
            print(f"stopped: {stop}")
            return 1
        return await run(client, args.bangumi_id, confirm=args.confirm)


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
