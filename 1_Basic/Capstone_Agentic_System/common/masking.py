"""Mask personal data before anything is logged, traced or shown in a session view.

Masking happens before the write, never after: a log line can't be recalled. The orders table
is the only place customer details exist, and the tools don't return them to the model; this
is the second line of defence for anything that reaches a log, a trace or a browser.

Masking must never change an identifier (review finding SE-16): in the first build the phone
pattern matched an evidence ID whose hash was all digits, so the trace showed "EV-...-[phone]"
while the answer cited the real ID, and the audit link broke without any alert. The phone
pattern therefore can't start inside a token (after a letter, digit, underscore or hyphen).
"""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Any

# Keys that are sensitive wherever they appear (tool arguments, results, session state).
SENSITIVE_KEYS = {"customer_name", "customer_phone", "shipping_address", "payment_status",
                  "email", "phone", "address", "full_name", "analyst_name", "password", "token",
                  "user:email", "user:full_name"}

# A phone number: +91 98000 78401, 98000-78401, 9800078401. Not after a word character or a
# hyphen, so ORD-78401, SKU-74512 and EV-FUL-ORD-78470-975050 are never touched.
_PHONE = re.compile(r"(?<![\w-])\+?\d[\d\s-]{8,}\d(?![\w])")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
MAX_TEXT = 300          # longer text is cut in logs
MAX_ITEMS = 50          # longer lists are cut in logs


MIN_PHONE_DIGITS = 10   # a date like 2026-02-15 has 8 digits and matches the shape: it must stay a date


def _phone(match: re.Match) -> str:
    return "[phone]" if sum(ch.isdigit() for ch in match.group()) >= MIN_PHONE_DIGITS else match.group()


def mask_text(text: str) -> str:
    """Emails -> [email], phone numbers -> [phone]; everything else (IDs, dates) unchanged."""
    return _PHONE.sub(_phone, _EMAIL.sub("[email]", text))


def mask(value: Any, *, max_text: int = MAX_TEXT) -> Any:
    """A copy of value that is safe to log: sensitive keys hidden, phones and emails redacted, long text cut."""
    if isinstance(value, dict):
        return {key: ("[masked]" if str(key).lower() in SENSITIVE_KEYS else mask(item, max_text=max_text))
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask(item, max_text=max_text) for item in list(value)[:MAX_ITEMS]]
    if isinstance(value, str):
        text = mask_text(value)
        return text if len(text) <= max_text else text[:max_text] + "…"
    return value


def pseudonymize(value: str, salt: str) -> str:
    """A stable, non-reversible ID for a person: logs and traces carry this, never the name or email."""
    return hmac.new(salt.encode("utf-8"), value.strip().lower().encode("utf-8"), hashlib.sha256).hexdigest()[:12]
