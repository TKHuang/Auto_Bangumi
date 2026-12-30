"""The Mikan account's saved login, encrypted at rest (design v3 D1).

``data/mikan_session.enc`` holds the username, password and login cookies
of the user's Mikan account, plus what AutoBangumi learned with them. It is
never written to ``config.json`` (``GET /config`` returns that file and the
Jellyfin container mounts ``ab-config``), never to the database, and never
logged.

The Fernet key is derived with HKDF-SHA256 from the JWT secret
(``JWT_SECRET_KEY`` or ``data/.jwt_secret_key``), so a copy of this file
alone, of the logs, of ``config.json`` or of the database reveals nothing.
A copy of the whole ``data`` directory does: the key and the file live
together. A file the current key cannot decrypt reads as no saved login.

``login_id`` names one login the owner made: random, new with every login
from the WebUI, the same after an automatic re-login or a cookie refresh. A
``mikan_command`` keeps the id it was asked under, so it is never finished
under another login, also after a restart. No answer carries it, and the log
masks it (``conf/log.py``), also in the parameters of a failed statement.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

logger = logging.getLogger(__name__)

DEFAULT_SESSION_PATH = Path("data") / "mikan_session.enc"
_HKDF_INFO = b"ab-mikan-session-v1"
_FILE_MODE = 0o600


def new_login_id() -> str:
    return f"mikan-login-{secrets.token_hex(16)}"


@dataclass
class MikanSession:
    username: str
    password: str
    base_url: str
    login_id: str = field(default_factory=new_login_id)
    cookies: dict[str, str] = field(default_factory=dict)
    my_bangumi_rss_url: Optional[str] = None
    last_verified_at: Optional[str] = None
    auth_failed: bool = False
    last_error: Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict) -> "MikanSession":
        cookies = data.get("cookies") or {}
        if isinstance(cookies, list):
            cookies = {
                str(c["name"]): str(c["value"])
                for c in cookies
                if isinstance(c, dict) and "name" in c and "value" in c
            }
        return cls(
            username=str(data["username"]),
            password=str(data["password"]),
            base_url=str(data.get("base_url") or ""),
            login_id=str(data.get("login_id") or "") or new_login_id(),
            cookies={str(k): str(v) for k, v in dict(cookies).items()},
            my_bangumi_rss_url=data.get("my_bangumi_rss_url"),
            last_verified_at=data.get("last_verified_at"),
            auth_failed=bool(data.get("auth_failed", False)),
            last_error=data.get("last_error"),
        )

    def __repr__(self) -> str:
        return (
            f"MikanSession(username={self.username!r}, base_url={self.base_url!r}, "
            f"cookies=<{len(self.cookies)}>, auth_failed={self.auth_failed})"
        )


def derive_fernet_key(secret: str) -> bytes:
    """The Fernet key for ``secret``: HKDF-SHA256, 32 bytes, urlsafe base64."""
    hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO)
    return base64.urlsafe_b64encode(hkdf.derive(secret.encode("utf-8")))


def _jwt_secret() -> str:
    from module.security.jwt import SECRET_KEY

    return SECRET_KEY


class MikanSessionStore:
    """Reads and writes one ``MikanSession`` at ``path``.

    Writes go to a temp file with mode 0600 and replace the target with
    ``os.replace``, so a crash leaves the old file or the new one.
    """

    def __init__(self, path: Path | str = DEFAULT_SESSION_PATH, secret: Optional[str] = None):
        self.path = Path(path)
        self._secret = secret

    def _fernet(self) -> Fernet:
        return Fernet(derive_fernet_key(self._secret if self._secret is not None else _jwt_secret()))

    def load(self) -> Optional[MikanSession]:
        try:
            token = self.path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("[Mikan] Cannot read the saved Mikan login: %s", type(exc).__name__)
            return None
        try:
            data = json.loads(self._fernet().decrypt(token))
            session = MikanSession.from_dict(data)
        except InvalidToken:
            logger.warning("[Mikan] The saved Mikan login cannot be decrypted; treating it as logged out")
            return None
        except (ValueError, KeyError, TypeError):
            logger.warning("[Mikan] The saved Mikan login is malformed; treating it as logged out")
            return None
        if not data.get("login_id"):
            # A file from before the id existed gets one, once.
            self.save(session)
        return session

    def save(self, session: MikanSession) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        token = self._fernet().encrypt(json.dumps(asdict(session)).encode("utf-8"))
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _FILE_MODE)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(token)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, _FILE_MODE)
            os.replace(tmp, self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        os.chmod(self.path, _FILE_MODE)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


_TOKEN_RE = re.compile(r"([?&]token=)([^&#\s]*)", re.IGNORECASE)


def mask_my_bangumi_url(url: Optional[str]) -> Optional[str]:
    """``url`` with every ``token=`` value cut to its last 4 characters
    (``token=••••3f2a``). A token of 4 characters or fewer shows none."""
    if url is None:
        return None

    def _mask(m: re.Match) -> str:
        value = m.group(2)
        tail = value[-4:] if len(value) > 4 else ""
        return f"{m.group(1)}••••{tail}"

    return _TOKEN_RE.sub(_mask, url)


def token_tail(url: Optional[str]) -> Optional[str]:
    """The last 4 characters of the ``token=`` value of ``url``, or None."""
    if not url:
        return None
    m = _TOKEN_RE.search(url)
    if not m or len(m.group(2)) <= 4:
        return None
    return m.group(2)[-4:]
