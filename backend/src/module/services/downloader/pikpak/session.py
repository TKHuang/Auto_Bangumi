"""PikPak login session: the API client, its saved token, and API retries."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field

from pikpakapi import PikPakApi

from ....conf import settings
from ....network.proxy import proxy_url

logger = logging.getLogger(__name__)

# Token persistence file path (in /app/config volume)
TOKEN_FILE = "/app/config/pikpak_token.json"

# Errors PikPak returns once it has revoked a session server-side. Refreshing
# cannot fix them; only a new login can.
REVOKED_SESSION_MARKERS = ("invalid refresh token", "unauthenticated", "please re-login")

# A revoked session triggers at most one new login per this many seconds.
RECOVERY_LOGIN_MIN_INTERVAL = 600

LOGIN_COOLDOWN_SECONDS = 120

# A cleanup step that runs after a call already changed the drive retries
# a throttled or revoked-session call itself, this many times, briefly.
CLEANUP_ATTEMPTS = 3
CLEANUP_DELAY = 2.0


@dataclass
class _AccountAuth:
    """Login state shared by every PikPakSession in the process.

    All instances use one account and one token file. Logging in from two
    instances at once makes the second login revoke the first, so logins and
    refreshes are serialized here.
    """

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cooldown_until: float = 0.0
    last_recovery_login_at: float = 0.0


_ACCOUNT = _AccountAuth()


def is_revoked_session(error: Exception) -> bool:
    text = str(error).lower()
    return any(marker in text for marker in REVOKED_SESSION_MARKERS)


def is_rate_limited(error: Exception) -> bool:
    text = str(error).lower()
    return "too frequent" in text or "429" in text


def is_transient(error: Exception) -> bool:
    """A PikPak error worth retrying: rate limiting, a timeout, a dropped connection."""
    text = str(error).lower()
    return is_rate_limited(error) or "timeout" in text or "connection" in text


def pikpak_retry_async(max_retries: int = 3, initial_delay: float = 5.0):
    """Async retry decorator for PikPak API calls with exponential backoff.

    Handles rate limiting (429) and temporary failures by retrying
    with increasing delays between attempts. Decorates methods of an object
    whose ``_session`` is a PikPakSession; a revoked session is recovered
    through it once before the call is retried.

    Args:
        max_retries: Maximum number of retry attempts.
        initial_delay: Initial delay in seconds (doubles each retry).

    Returns:
        Decorated async function with retry logic.
    """

    def decorator(func):
        async def wrapper(*args, **kwargs):
            delay = initial_delay
            last_exception = None
            recovered = False

            for attempt in range(max_retries + 1):
                try:
                    return await func(*args, **kwargs)
                except Exception as e:
                    last_exception = e
                    if is_revoked_session(e) and not recovered and args:
                        recovered = True
                        await args[0]._session.recover_revoked_session(e)
                        try:
                            return await func(*args, **kwargs)
                        except Exception as retry_error:
                            last_exception = e = retry_error
                    if attempt < max_retries and is_transient(e):
                        wait_time = delay * (2 if is_rate_limited(e) else 1)
                        logger.warning(
                            f"PikPak API error: {e}. "
                            f"Retrying in {wait_time:.0f}s (attempt {attempt + 1}/{max_retries})"
                        )
                        await asyncio.sleep(wait_time)
                        delay *= 2  # Exponential backoff
                    else:
                        # Non-retryable error or max retries reached
                        raise

            if last_exception:
                raise last_exception

        return wrapper

    return decorator


async def retry_briefly(session: PikPakSession, call):
    """Await ``call()``; retry a throttled or revoked-session failure up to
    ``CLEANUP_ATTEMPTS`` times, ``CLEANUP_DELAY`` doubling, recovering a
    revoked session once. Then, or on any other error, raise.

    For steps after a call already deleted or moved something: a rerun of
    the whole call would start from a drive it changed itself.
    """
    recovered = False
    delay = CLEANUP_DELAY
    for attempt in range(CLEANUP_ATTEMPTS):
        try:
            return await call()
        except Exception as e:
            last = attempt == CLEANUP_ATTEMPTS - 1
            if last or not (is_transient(e) or is_revoked_session(e)):
                raise
            if is_revoked_session(e):
                if recovered:
                    raise
                recovered = True
                await session.recover_revoked_session(e)
            else:
                logger.warning(f"PikPak API error: {e}. Retrying in {delay:.0f}s")
                await asyncio.sleep(delay)
                delay *= 2


class PikPakSession:
    """The PikPak API client and the login it runs under.

    Loads the saved token on creation. If it is still valid it is used
    directly; an expired one keeps its refresh token for the first API call;
    with no token, the credentials are used on the first API call.
    """

    def __init__(self, username: str, password: str):
        self.username = username
        self.token_expires_at: int = 0

        token_data = self._load_token()
        self.client = PikPakApi(
            username=username,
            password=password,
            httpx_client_args={"timeout": 10, "proxy": proxy_url(settings.proxy)},
        )

        if token_data:
            self._apply_token(token_data)
            if self.token_expires_at:
                logger.info(f"Loaded valid PikPak token for user: {username}")
            else:
                logger.debug(
                    "PikPak access token expired, will refresh using refresh_token"
                )
        else:
            logger.debug("No PikPak token found, will authenticate on first use")

    def _apply_token(self, token_data: dict) -> None:
        """Use a saved session. An expired access token keeps its refresh token."""
        self.client.access_token = token_data.get("access_token")
        self.client.refresh_token = token_data.get("refresh_token")
        self.client.user_id = token_data.get("user_id")
        self.client.encode_token()
        self.token_expires_at = (
            token_data.get("expires_at", 0) if self._is_token_valid(token_data) else 0
        )

    def _adopt_saved_session(self) -> bool:
        """Switch to the session another instance saved, if it is newer than ours."""
        token_data = self._load_token()
        if not token_data:
            return False
        if token_data.get("access_token") == self.client.access_token:
            return False
        self._apply_token(token_data)
        return True

    def _load_token(self) -> dict | None:
        """Load authentication token from persistent storage.

        Returns:
            Token data dict with access_token, refresh_token, user_id, expires_at,
            or None if file doesn't exist or is invalid.
        """
        try:
            if os.path.exists(TOKEN_FILE):
                with open(TOKEN_FILE, encoding="utf-8") as f:
                    data = json.load(f)
                    # Validate expected keys exist
                    if all(
                        k in data
                        for k in ["access_token", "refresh_token", "expires_at"]
                    ):
                        return data
                    logger.warning("PikPak token file missing required fields")
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"Failed to load PikPak token: {e}")
        return None

    def _save_token(self) -> None:
        """Save authentication token to persistent storage.

        Saves access_token, refresh_token, user_id, and expires_at (7200s from now)
        to the token file in JSON format. Also updates the internal expiration tracker.
        """
        expires_at = int(time.time()) + 7200  # Access token expires in 7200s
        self.token_expires_at = expires_at

        token_data = {
            "access_token": self.client.access_token,
            "refresh_token": self.client.refresh_token,
            "user_id": self.client.user_id,
            "expires_at": expires_at,
        }
        try:
            # Ensure directory exists
            os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
            with open(TOKEN_FILE, "w", encoding="utf-8") as f:
                json.dump(token_data, f, indent=2)
            logger.debug("PikPak token saved successfully")
        except OSError as e:
            logger.error(f"Failed to save PikPak token: {e}")

    def _is_token_valid(self, token_data: dict) -> bool:
        """Check if the token is still valid (not expired).

        Args:
            token_data: Token data dict with expires_at timestamp.

        Returns:
            True if token has not expired, False otherwise.
        """
        expires_at = token_data.get("expires_at", 0)
        # Consider token invalid if it expires within 5 minutes
        valid = expires_at > (int(time.time()) + 300)
        return valid

    async def ensure_valid_token(self) -> None:
        """Make sure the access token is usable before an API call.

        Refreshes a token that expires within 5 minutes and logs in when the
        refresh fails. Runs under the process-wide auth lock and first adopts
        a session another instance already saved, so concurrent callers share
        one refresh or login.

        Raises:
            Exception: If both refresh and login fail, or login is on cooldown.
        """
        if self.token_expires_at > int(time.time()) + 300:
            return

        async with _ACCOUNT.lock:
            self._adopt_saved_session()
            if self.token_expires_at > int(time.time()) + 300:
                return

            if self.client.refresh_token:
                try:
                    logger.info("PikPak token expiring soon, refreshing...")
                    await self.client.refresh_access_token()
                    await asyncio.to_thread(self._save_token)
                    logger.info("PikPak token refreshed successfully")
                    return
                except Exception as e:
                    logger.warning(f"Token refresh failed: {e}")

            await self._login_locked()

    async def recover_revoked_session(self, error: Exception) -> None:
        """Log in again after PikPak revoked the session server-side.

        Token refresh cannot recover a revoked session. Another instance may
        already have logged in, so its saved session is adopted first. New
        recovery logins are limited to one per RECOVERY_LOGIN_MIN_INTERVAL.
        """
        async with _ACCOUNT.lock:
            if self._adopt_saved_session():
                logger.info("PikPak session was renewed by another task, reusing it")
                return
            since_last = time.time() - _ACCOUNT.last_recovery_login_at
            if since_last < RECOVERY_LOGIN_MIN_INTERVAL:
                raise RuntimeError(
                    f"PikPak rejected the session ({error}) {int(since_last)}s after "
                    "the last recovery login; not logging in again yet."
                )
            logger.warning(f"PikPak rejected the session ({error}), logging in again")
            _ACCOUNT.last_recovery_login_at = time.time()
            await self._login_locked()

    async def _login_locked(self) -> None:
        """Full login. The caller holds _ACCOUNT.lock."""
        now = time.time()
        if now < _ACCOUNT.cooldown_until:
            remaining = int(_ACCOUNT.cooldown_until - now)
            raise RuntimeError(
                f"PikPak login on cooldown ({remaining}s remaining). "
                "Previous login failed — waiting to avoid rate limit."
            )
        try:
            logger.info("Performing full PikPak authentication")
            await self.client.login()
            await asyncio.to_thread(self._save_token)
            _ACCOUNT.cooldown_until = 0
        except Exception as e:
            _ACCOUNT.cooldown_until = now + LOGIN_COOLDOWN_SECONDS
            logger.error(
                f"PikPak login failed: {e}. "
                f"Cooling down for {LOGIN_COOLDOWN_SECONDS}s."
            )
            raise
