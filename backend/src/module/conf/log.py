import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import settings

LOG_ROOT = Path("data")
LOG_PATH = LOG_ROOT / "log.txt"
# A full log.txt becomes log.txt.1, and so on up to log.txt.19; the oldest is
# deleted. Together at most about 200 MB.
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 19


def rotated_logs(path: Path) -> list[Path]:
    """Where the full logs of ``path`` go, the newest first."""
    return [path.with_name(f"{path.name}.{n}") for n in range(1, LOG_BACKUPS + 1)]

# Secrets that must never reach a log line: a MyBangumi token, a password
# (a form field, or a JSON or Python dict value, quoted values may hold
# spaces), an ASP.NET login or anti-forgery cookie or token.
_SECRET_PATTERNS = [
    (re.compile(r"([?&]token=)[^&\s\"'<>]+", re.IGNORECASE), r"\1***"),
    (re.compile(
        r"""((?:^|[&\s"'{,(])["']?(?:Password|__RequestVerificationToken)["']?\s*[=:]\s*)(["'])(?:\\.|(?!\2).)*\2""",
        re.IGNORECASE,
    ), r"\1\2***\2"),
    (re.compile(
        r"""((?:^|[&\s"'{,(])["']?(?:Password|__RequestVerificationToken)["']?\s*[=:]\s*)(?!["'])[^&\s"',})]+""",
        re.IGNORECASE,
    ), r"\1***"),
    (re.compile(r"(\.AspNetCore\.[A-Za-z0-9_.\-]+=)[^;\s\"']+"), r"\1***"),
    (re.compile(r"(mikan-login-)[0-9a-f]+"), r"\1***"),
]


def mask_secrets(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class SecretMaskFormatter(logging.Formatter):
    """Masks secrets in the whole formatted record: the message, and the
    traceback and stack the base formatter appends after any filter ran."""

    def format(self, record: logging.LogRecord) -> str:
        return mask_secrets(super().format(record))


def secret_formatter(fmt: str, datefmt: str | None = None) -> SecretMaskFormatter:
    return SecretMaskFormatter(fmt, datefmt)


class SecretMaskFilter(logging.Filter):
    """Masks secrets in every record before a handler formats it."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        masked = mask_secrets(message)
        if masked != message:
            record.msg = masked
            record.args = None
        return True


def setup_logger(level: int = logging.INFO):
    level = logging.DEBUG if settings.log.debug_enable else level
    LOG_ROOT.mkdir(exist_ok=True)

    logging.addLevelName(logging.DEBUG, "DEBUG:")
    logging.addLevelName(logging.INFO, "INFO:")
    logging.addLevelName(logging.WARNING, "WARNING:")
    LOGGING_FORMAT = "[%(asctime)s] %(levelname)-8s  %(message)s"
    TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
    handlers: list[logging.Handler] = [
        RotatingFileHandler(LOG_PATH, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"),
        logging.StreamHandler(),
    ]
    for handler in handlers:
        handler.addFilter(SecretMaskFilter())
        handler.setFormatter(secret_formatter(LOGGING_FORMAT, TIME_FORMAT))
    logging.basicConfig(
        level=level,
        encoding="utf-8",
        handlers=handlers,
    )
    
    # Suppress noisy third-party debug logs
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("hpack").setLevel(logging.WARNING)
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("multipart").setLevel(logging.WARNING)
    logging.getLogger("python_multipart").setLevel(logging.WARNING)
