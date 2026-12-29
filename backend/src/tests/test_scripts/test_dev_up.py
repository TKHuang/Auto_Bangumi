"""``dev-up.sh`` (``make dev``) shares production's PikPak account: it starts no
container after a failed login, outside the dev folders or beside a running
production, and the login guard is watching before the first container starts. Runs a copy with a fake docker."""

import json
import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[4]
SCRIPTS = Path(".claude/skills/verify/scripts")
FAKE_DOCKER = """#!/usr/bin/env bash
case "$1" in
  compose)
    if kill -0 "$(cat "$AB_VERIFY_EVIDENCE_ROOT/.guard.pid")" 2>/dev/null; then
      echo guarded >> "$STARTED"
    else
      echo unguarded >> "$STARTED"
    fi ;;
  inspect) [ "${!#}" = ab ] && [ -n "$PRODUCTION" ] && echo true || exit 1 ;;
esac
"""


@pytest.fixture
def launch(tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(REPO / SCRIPTS, repo / SCRIPTS)
    shutil.copy(REPO / "dev-up.sh", repo)
    (repo / "backend/src/module").mkdir(parents=True)
    (repo / "dev-config/backend").mkdir(parents=True)
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, body in {"docker": FAKE_DOCKER, "lsof": "#!/bin/sh\nexit 1\n"}.items():
        (tools / name).write_text(body)
        (tools / name).chmod(0o755)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    started = tmp_path / "started"

    def run(path="Bangumi-dev", inbox=None, marker=False, production="") -> tuple[int, str]:
        (repo / "dev-config/backend/config_dev.json").write_text(
            json.dumps({"downloader": {"type": "pikpak", "path": path, "inbox_path": inbox}})
        )
        if marker:
            (evidence / "PIKPAK_LOGIN_FAILED").write_text("log: PikPak login failed")
        done = subprocess.run(
            ["bash", "dev-up.sh"],
            cwd=repo,
            env=dict(
                os.environ,
                PATH=f"{tools}:{os.environ['PATH']}",
                AB_VERIFY_EVIDENCE_ROOT=str(evidence),
                STARTED=str(started),
                PRODUCTION=production,
            ),
            capture_output=True,
            text=True,
            timeout=30,
        )
        return done.returncode, started.read_text() if started.exists() else ""

    yield run
    pid = evidence / ".guard.pid"
    if pid.exists():
        os.kill(int(pid.read_text()), signal.SIGTERM)


def test_the_login_guard_watches_before_the_first_container_starts(launch):
    assert launch() == (0, "guarded\n")


def test_nothing_starts_after_a_failed_login(launch):
    assert launch(marker=True) == (3, "")


@pytest.mark.parametrize("folders", [{"path": "Bangumi"}, {"inbox": "Bangumi-inbox"}])
def test_nothing_starts_outside_the_dev_folders(launch, folders):
    assert launch(**folders) == (2, "")


def test_nothing_starts_beside_a_running_production(launch):
    assert launch(production="running") == (2, "")
