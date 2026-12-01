"""Password hashing and verification using bcrypt."""

import bcrypt

# A fixed bcrypt hash (cost 12, the cost ``hash_password`` uses) of a random
# string nobody kept. Used by ``dummy_verify_password`` to spend
# bcrypt-equivalent CPU for nonexistent users so login response time does not
# leak whether a username is registered. It is a constant so importing this
# module does not spend a bcrypt round on every start.
_DUMMY_HASH = b"$2b$12$buN8G6wAC89cgfV1h4guoOhVTkV5Coq5O7diWNAOUiQeF7w7siLJG"


def hash_password(password: str) -> str:
    """Hash a plain text password using bcrypt.

    Args:
        password: Plain text password to hash

    Returns:
        Hashed password string in bcrypt format
    """
    salt = bcrypt.gensalt()
    # bcrypt has a 72-byte limit, truncate if necessary
    password_bytes = password.encode("utf-8")[:72]
    hashed_bytes = bcrypt.hashpw(password_bytes, salt)
    return hashed_bytes.decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    """Verify a plain password against a hashed password.

    Args:
        password: Plain text password to verify
        hashed: Hashed password to compare against

    Returns:
        True if password matches, False otherwise
    """
    # bcrypt has a 72-byte limit, truncate if necessary
    password_bytes = password.encode("utf-8")[:72]
    return bcrypt.checkpw(password_bytes, hashed.encode("utf-8"))


def dummy_verify_password() -> None:
    """Spend bcrypt-equivalent CPU on a fixed dummy hash.

    Call this from the login flow when the username is not found so the
    response time is indistinguishable from the "user found, password wrong"
    branch.  Without this, an attacker can probe whether a username exists
    by measuring login latency (real bcrypt verify ~100ms vs early-return ~µs).
    """
    bcrypt.checkpw(b"unused", _DUMMY_HASH)
