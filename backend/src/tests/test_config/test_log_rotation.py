"""data/log.txt: kept over a restart, and never larger than its cap."""

import logging

import pytest

from module.conf import log as conf_log

MAX_BYTES = 2000
BACKUPS = 3


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Starts the app's logging on an empty root logger, as a new process does."""
    monkeypatch.setattr(conf_log, "LOG_ROOT", tmp_path)
    monkeypatch.setattr(conf_log, "LOG_PATH", tmp_path / "log.txt")
    monkeypatch.setattr(conf_log, "LOG_MAX_BYTES", MAX_BYTES)
    monkeypatch.setattr(conf_log, "LOG_BACKUPS", BACKUPS)
    root = logging.getLogger()
    saved, level = root.handlers[:], root.level
    ours: list[logging.Handler] = []

    def _start():
        for handler in ours:
            handler.close()
        root.handlers = []
        conf_log.setup_logger()
        ours[:] = root.handlers

    yield _start
    for handler in ours:
        handler.close()
    root.handlers = saved
    root.setLevel(level)


def logs(folder):
    return sorted(p.name for p in folder.iterdir())


def test_a_restart_keeps_the_log(start, tmp_path):
    start()
    logging.getLogger("t").info("before the restart")
    start()
    logging.getLogger("t").info("after the restart")

    text = (tmp_path / "log.txt").read_text(encoding="utf-8")
    assert text.index("before the restart") < text.index("after the restart")


def test_the_log_stays_under_its_cap_and_drops_the_oldest(start, tmp_path):
    start()
    for number in range(500):
        logging.getLogger("t").info("line %03d", number)

    assert logs(tmp_path) == ["log.txt", "log.txt.1", "log.txt.2", "log.txt.3"]
    assert all(p.stat().st_size <= MAX_BYTES for p in tmp_path.iterdir())
    kept = "".join(p.read_text(encoding="utf-8") for p in tmp_path.iterdir())
    assert "line 499" in kept and "line 000" not in kept


def test_a_log_over_the_cap_from_an_older_version_is_rotated_away(start, tmp_path):
    (tmp_path / "log.txt").write_text("x" * MAX_BYTES * 5)
    start()
    logging.getLogger("t").info("first line")

    assert logs(tmp_path) == ["log.txt", "log.txt.1"]
    assert "first line" in (tmp_path / "log.txt").read_text(encoding="utf-8")


def test_logging_goes_on_after_the_page_cleared_the_log(start, tmp_path, monkeypatch):
    from module.api.v1 import log as api_log

    monkeypatch.setattr(api_log, "LOG_PATH", tmp_path / "log.txt")
    start()
    for number in range(100):
        logging.getLogger("t").info("line %03d", number)
    api_log._clear()
    logging.getLogger("t").info("after the clear")

    # No hole of NUL bytes where the cleared text was.
    text = (tmp_path / "log.txt").read_text(encoding="utf-8")
    assert text.startswith("[") and text.endswith("after the clear\n")
    assert "line" not in text
    assert "line 099" not in api_log._read_last_100_lines()
