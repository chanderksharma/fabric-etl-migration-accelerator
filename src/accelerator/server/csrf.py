"""Browser session (CSRF) tokens.

Without ``ACCELERATOR_SESSION_SECRET`` each process keeps one random token for its lifetime,
as it always has. With the secret, tokens are ``v1.<expiry>.<nonce>.<hmac>`` signed with a
key derived from it, so a page served by one API replica can post to any other, and a token
stops working when it expires. The process re-issues its current token well before expiry.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

from starlette.datastructures import State

TOKEN_VERSION = "v1"
TOKEN_TTL_SECONDS = 12 * 60 * 60
# Re-issue once less than this much lifetime remains, so a freshly loaded page always has
# at least this long before its token expires.
REISSUE_BEFORE_SECONDS = TOKEN_TTL_SECONDS // 2


def _key(secret: str) -> bytes:
    return hashlib.sha256(b"accelerator-csrf-v1\x00" + secret.encode()).digest()


def _sign(secret: str, payload: str) -> str:
    mac = hmac.new(_key(secret), payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def issue_session_token(
    secret: str, *, now: float | None = None, ttl: int = TOKEN_TTL_SECONDS
) -> str:
    expiry = int((time.time() if now is None else now) + ttl)
    payload = f"{TOKEN_VERSION}.{expiry}.{secrets.token_urlsafe(12)}"
    return f"{payload}.{_sign(secret, payload)}"


def session_token_expiry(token: str, secret: str, *, now: float | None = None) -> int | None:
    """The expiry of a valid, unexpired token signed with ``secret``; otherwise ``None``."""
    parts = token.split(".")
    if len(parts) != 4 or parts[0] != TOKEN_VERSION or not parts[1].isdigit():
        return None
    payload = ".".join(parts[:3])
    if not hmac.compare_digest(parts[3].encode(), _sign(secret, payload).encode()):
        return None
    expiry = int(parts[1])
    if expiry <= (time.time() if now is None else now):
        return None
    return expiry


def current_session_token(state: State, secret: str | None) -> str:
    """The token pages and ``/api/session`` hand out now, re-issued when near expiry."""
    token: str = state.csrf_token
    if secret is None:
        return token
    now = time.time()
    expiry = session_token_expiry(token, secret, now=now)
    if expiry is None or expiry - now < REISSUE_BEFORE_SECONDS:
        token = issue_session_token(secret, now=now)
        state.csrf_token = token
    return token


def session_token_valid(supplied: str, state: State, secret: str | None) -> bool:
    """Accept this process's token, or with a secret, any unexpired token it signed."""
    if secrets.compare_digest(supplied.encode(), str(state.csrf_token).encode()):
        return True
    return secret is not None and session_token_expiry(supplied, secret) is not None
