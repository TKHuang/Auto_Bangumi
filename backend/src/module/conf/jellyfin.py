"""Separate from config.json, which is returned by the general settings API."""

import base64
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import BaseModel, Field

from module.security.jwt import SECRET_KEY

STORE = Path("data/jellyfin.enc")


class Options(BaseModel):
    url: str = ""
    library_id: str = ""
    enabled: bool = False
    after_download: bool = True
    periodic: bool = True
    interval_hours: int = Field(default=6, ge=1, le=168)
    traditional: bool = True


class Settings(Options):
    api_key: str = Field(default="", repr=False)
    downloads_since: float = 0
    next_scan: float = 0
    retry_at: float = 0
    attempts: int = 0

    def public(self) -> dict:
        return {
            **self.model_dump(include=set(Options.model_fields)),
            "has_key": bool(self.api_key),
        }

    def save(self) -> None:
        with NamedTemporaryFile(dir=STORE.parent, delete=False) as f:
            tmp = Path(f.name)
            try:
                f.write(_cipher().encrypt(self.model_dump_json().encode()))
                f.flush()
                os.replace(tmp, STORE)
            finally:
                tmp.unlink(missing_ok=True)


def _cipher() -> Fernet:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"ab-jellyfin-v1")
    return Fernet(base64.urlsafe_b64encode(key.derive(SECRET_KEY.encode())))


def load() -> Settings:
    try:
        return Settings.model_validate_json(_cipher().decrypt(STORE.read_bytes()))
    except FileNotFoundError, InvalidToken:
        return Settings()
