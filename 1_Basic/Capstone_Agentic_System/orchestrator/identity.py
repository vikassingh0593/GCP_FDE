"""Training identity: who the analyst is, and a signed token that proves it on every API call.

This IDENTIFIES an analyst; it does not authenticate them (the email isn't verified). In production,
sign-in goes through IAP or the company identity provider and the user ID comes from that verified token.

    build_user_id(email) -> "analyst-<12 hex>"    salted hash: the same email -> the same ID, so each
                                                  analyst has their own sessions; logs and traces carry
                                                  this ID, never the name or the email
    issue_token(user_id) -> "<user_id>.<expires>.<signature>"     HMAC-SHA256 with IDENTITY_SALT
    verify_token(token)  -> user_id, or None if forged, malformed or expired

Why a token at all: the analyst ID isn't a secret (it's in logs, traces and escalation rows), so the
API must never trust an ID sent in a request. Every endpoint after sign-in takes the analyst from the
token; knowing someone's ID doesn't open their sessions.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time

from common import config
from common.masking import pseudonymize

TOKEN_TTL_SECONDS = 12 * 3600
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def normalize_email(email: str) -> str:
    normalized = (email or "").strip().lower()
    if not EMAIL.fullmatch(normalized):
        raise ValueError("Enter a valid email address.")
    return normalized


def build_user_id(email: str) -> str:
    return "analyst-" + pseudonymize(normalize_email(email), config.IDENTITY_SALT)


def _sign(payload: str) -> str:
    return hmac.new(config.IDENTITY_SALT.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]


def issue_token(user_id: str, now: float | None = None) -> str:
    expires = int((now or time.time()) + TOKEN_TTL_SECONDS)
    payload = f"{user_id}.{expires}"
    return f"{payload}.{_sign(payload)}"


def verify_token(token: str | None, now: float | None = None) -> str | None:
    """The analyst ID in a valid, unexpired token; None otherwise. compare_digest: constant time."""
    try:
        user_id, expires, signature = (token or "").rsplit(".", 2)
        if hmac.compare_digest(signature, _sign(f"{user_id}.{expires}")) and int(expires) > (now or time.time()):
            return user_id
    except ValueError:
        pass
    return None
