"""
Small HMAC-signed bearer tokens for the REST API (stdlib only).

Set API_SECRET_KEY in the environment for stable tokens across restarts.
If it is not set, a random key is made for the current process, so tokens
stop working after a restart.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time

TOKEN_TTL_SECONDS = 24 * 60 * 60
_FALLBACK_SECRET = secrets.token_hex(32)


def _secret() -> bytes:
    return (os.environ.get("API_SECRET_KEY") or _FALLBACK_SECRET).encode("utf-8")


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def create_token(user_id: int, email: str, ttl: int = TOKEN_TTL_SECONDS) -> str:
    """Return a signed token for the user."""
    payload = {
        "sub": int(user_id),
        "email": email,
        "jti": secrets.token_hex(16),
        "exp": int(time.time()) + int(ttl),
    }
    body = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64encode(signature)}"


def verify_token(token: str) -> dict | None:
    """Return the token payload, or None if the token is invalid or expired."""
    try:
        body, signature = token.split(".", 1)
        expected = hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64decode(signature), expected):
            return None
        payload = json.loads(_b64decode(body).decode("utf-8"))
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("exp", 0) < time.time():
        return None
    return payload
