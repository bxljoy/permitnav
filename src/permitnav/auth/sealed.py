"""Short-lived signed values, for the cookies a sign-in needs on its way: which address a
link was sent to, and the state of a round trip to Google. Signed, not encrypted: nothing
secret goes in (an address the person just typed, random values), only things the browser
must not be able to change or keep using."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

MIN_SECRET_CHARS = 32


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(secret: str, purpose: str, body: str) -> str:
    # The purpose is part of what is signed: a value sealed for one cookie is no good in another.
    return _b64(hmac.new(secret.encode(), f"{purpose}.{body}".encode(), hashlib.sha256).digest())


def seal(
    secret: str, purpose: str, payload: dict[str, Any], ttl_s: int, now: float | None = None
) -> str:
    expires = int((time.time() if now is None else now) + ttl_s)
    body = _b64(json.dumps({**payload, "exp": expires}, separators=(",", ":")).encode())
    return f"{body}.{_sign(secret, purpose, body)}"


def unseal(
    secret: str, purpose: str, value: str | None, now: float | None = None
) -> dict[str, Any] | None:
    """The payload, or None when the value is missing, altered, for another purpose or past
    its time."""
    if not value or value.count(".") != 1:
        return None
    body, signature = value.split(".")
    # As bytes: comparing text raises on a character outside ASCII, and this text is a client's.
    if not hmac.compare_digest(signature.encode(), _sign(secret, purpose, body).encode()):
        return None
    try:
        payload = json.loads(_unb64(body))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("exp"), int):
        return None
    if payload["exp"] <= (time.time() if now is None else now):
        return None
    return payload
