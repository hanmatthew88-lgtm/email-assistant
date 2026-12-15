"""
Signed, expiring tokens for the preferences page.
The token carries the user's email and an expiry, signed with PREFS_SECRET,
so it can't be forged or edited to point at someone else's preferences.
"""

import os
import hmac
import time
import base64
import hashlib


def _secret() -> bytes:
    secret = os.environ.get("PREFS_SECRET")
    if not secret:
        raise RuntimeError("PREFS_SECRET is not set")
    return secret.encode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _sign(payload_b64: str) -> str:
    return _b64(hmac.new(_secret(), payload_b64.encode(), hashlib.sha256).digest())


def make_token(email: str, ttl_hours: int = 24) -> str:
    expires = int(time.time()) + ttl_hours * 3600
    payload_b64 = _b64(f"{email.lower()}|{expires}".encode())
    return f"{payload_b64}.{_sign(payload_b64)}"


def verify_token(token: str):
    """Return the email if the token is valid and unexpired, else None."""
    try:
        payload_b64, sig = token.split(".", 1)
        if not hmac.compare_digest(sig, _sign(payload_b64)):
            return None
        email, expires = _unb64(payload_b64).decode().rsplit("|", 1)
        if int(expires) < time.time():
            return None
        return email
    except Exception:
        return None