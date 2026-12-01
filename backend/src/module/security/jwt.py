"""JWT token creation and validation using HS256 algorithm."""

import logging
import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import jwt
from jwt import InvalidTokenError

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _get_secret_key() -> str:
    """Get JWT secret key from environment, file, or generate and persist one."""
    key = os.getenv("JWT_SECRET_KEY")
    if key:
        return key

    key_file = os.path.join("data", ".jwt_secret_key")
    try:
        if os.path.isfile(key_file):
            _make_private(key_file)
            with open(key_file) as f:
                stored = f.read().strip()
                if stored:
                    return stored
    except OSError:
        pass

    import secrets
    generated = secrets.token_urlsafe(32)
    try:
        os.makedirs("data", exist_ok=True)
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(generated)
        _make_private(key_file)
    except OSError:
        logger.warning("[Auth] Could not save the JWT key; logins and the saved Mikan login end at restart")
    return generated


def _make_private(path: str) -> None:
    """The key also derives the Mikan login's encryption key: only the
    owner may read it, whatever the umask."""
    if os.stat(path).st_mode & 0o077:
        os.chmod(path, 0o600)


SECRET_KEY = _get_secret_key()
ALGORITHM = "HS256"


def create_access_token(
    username: str, expires_delta: timedelta | None = None
) -> str:
    """Create a JWT access token for a user.

    Args:
        username: Username to encode in the token's 'sub' claim
        expires_delta: Token expiration duration (default: 24 hours)

    Returns:
        Encoded JWT token string
    """
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(hours=24)

    to_encode = {
        "sub": username,
        "exp": expire,
    }
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


def decode_access_token(token: str) -> dict[str, int | str]:
    """Decode and validate a JWT access token.

    Args:
        token: JWT token string to decode

    Returns:
        Token payload dictionary containing 'sub' (username) and 'exp' (expiration)

    Raises:
        InvalidTokenError: If token is invalid, expired, signed with another
            algorithm, or missing required claims
    """
    return jwt.decode(
        token,
        SECRET_KEY,
        algorithms=[ALGORITHM],
        options={"require": ["exp", "sub"]},
    )


def verify_token(token: str) -> dict[str, int | str] | None:
    """Verify a JWT token (legacy compatibility).

    Args:
        token: JWT token string to verify

    Returns:
        Token payload if valid, None if invalid or expired
    """
    try:
        return decode_access_token(token)
    except InvalidTokenError:
        return None
