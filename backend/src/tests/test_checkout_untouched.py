"""The tests run in a folder they own (tests/conftest.py TEST_HOME), so the
database and config of the checkout or the dev container they run in stay as
they were."""

import subprocess
import sys
from pathlib import Path

from module.conf.config import CONFIG_PATH
from module.database.engine import DB_PATH
from module.mikan.session_store import DEFAULT_SESSION_PATH
from tests.conftest import TEST_HOME

SRC = Path(__file__).resolve().parents[1]
SMOKE = SRC / "tests" / "test_e2e" / "test_smoke.py"


def test_the_app_paths_resolve_inside_the_test_home():
    for path in (DB_PATH, CONFIG_PATH, DEFAULT_SESSION_PATH):
        assert path.resolve().is_relative_to(TEST_HOME), path.resolve()


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_the_smoke_test_alone_leaves_the_working_directory_as_it_was(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "bangumi.db").write_bytes(b"the owner's database")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config_dev.json").write_text('{"owner": true}')
    before = _snapshot(tmp_path)

    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(SMOKE)],
        cwd=tmp_path, capture_output=True, text=True, timeout=300,
    )

    assert run.returncode == 0, run.stdout + run.stderr
    assert "1 passed" in run.stdout
    assert _snapshot(tmp_path) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config", "data"]
