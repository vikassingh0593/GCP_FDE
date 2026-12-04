"""One result contract for every tool, in both services.

Every tool returns a dict with the same keys, so the agent, the harness, the answer guard and
the evaluation read every result the same way, and a tool never raises a raw exception into
the model:

    status        "ok" | "not_found" | "no_evidence" | "error"
    evidence_id   a stable ID the answer must cite, e.g. "EV-ORD-ORD-78421-3f9a1c"
    source        where the fact came from, e.g. "bigquery:orders"
    feed          which freshness rule applies ("orders", "carrier_events", ...) or None
    source_time   when the source says the fact was true (UTC text) or None
    read_at       when the tool read it (UTC text)
    freshness     "fresh" | "stale" | "n/a"   (decided by code, never by the model)
    age_minutes   the source's age at read time, or None
    data          the allowlisted fields only
    message       a short explanation (not_found, no_evidence, error)
    error_type, retryable   only when status is "error"

"not_found" is evidence too ("there is no such order" is a fact), so it gets an evidence ID.
"no_evidence" means a search ran and found nothing relevant enough: the caller must abstain.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

from common import freshness as fresh

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# error_type -> can trying again help?
ERROR_TYPES = {
    "invalid_argument": False,   # bad input from the model: fix the call, don't repeat it
    "timeout": True,
    "unavailable": True,         # a dependency is down (BigQuery, the specialist, the ranker)
    "budget": False,             # stopped by the harness
    "policy": False,             # refused by the harness or the tool's own rules
    "internal": False,
}


def iso(value: datetime | None) -> str | None:
    """A datetime as UTC text ('2026-12-04T06:54:13Z'), or None."""
    if value is None:
        return None
    return fresh.utc(value).astimezone(timezone.utc).strftime(TIME_FORMAT)


def evidence_id(kind: str, key: str, source_time: datetime | None = None) -> str:
    """The same fact at the same source time -> the same ID, so citations can be checked and repeated.

    kind is a short type code (ORD, INV, CAR, WHE, CHG, DOC); key identifies the fact. Whitespace
    in the key becomes "_": an ID must be one unbroken token, or the citation check can't find it.
    """
    key = re.sub(r"\s+", "_", str(key).strip())
    digest = hashlib.sha256(f"{kind}|{key}|{iso(source_time)}".encode("utf-8")).hexdigest()[:6]
    return f"EV-{kind}-{key}-{digest}"


def _base(status: str, source: str, *, evidence: str | None, feed: str | None = None,
          source_time: datetime | None = None, now: datetime | None = None, data: Any = None) -> dict:
    now = now or fresh.now_utc()
    return {
        "status": status,
        "evidence_id": evidence,
        "source": source,
        "feed": feed,
        "source_time": iso(source_time),
        "read_at": iso(now),
        "freshness": fresh.freshness(feed, source_time, now) if feed else "n/a",
        "age_minutes": fresh.age_minutes(source_time, now),
        "data": data,
    }


def ok(kind: str, key: str, source: str, data: Any, *, feed: str | None = None,
       source_time: datetime | None = None, now: datetime | None = None) -> dict:
    """A fact was found. With a feed, its freshness is decided here from that feed's allowed age."""
    return _base("ok", source, evidence=evidence_id(kind, key, source_time), feed=feed,
                 source_time=source_time, now=now, data=data)


def not_found(kind: str, key: str, source: str, message: str, *, now: datetime | None = None) -> dict:
    """The thing asked about doesn't exist (e.g. no such order): a fact, with an evidence ID."""
    return {**_base("not_found", source, evidence=evidence_id(kind, key), now=now), "message": message}


def no_evidence(source: str, message: str, data: Any = None) -> dict:
    """A search ran and found nothing relevant enough: the caller must say so, not guess."""
    return {**_base("no_evidence", source, evidence=None, data=data), "message": message}


def error(source: str, error_type: str, message: str) -> dict:
    """Something went wrong; the model learns what kind and whether retrying can help."""
    if error_type not in ERROR_TYPES:
        error_type = "internal"
    return {**_base("error", source, evidence=None), "message": message,
            "error_type": error_type, "retryable": ERROR_TYPES[error_type]}


def collect_evidence_ids(value: Any) -> list[str]:
    """Every evidence ID inside a result, nested ones included, each once, in order."""
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "evidence_id" and isinstance(item, str):
                found.append(item)
            elif key == "evidence_ids" and isinstance(item, list):
                found.extend(i for i in item if isinstance(i, str))
            else:
                found.extend(collect_evidence_ids(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(collect_evidence_ids(item))
    return list(dict.fromkeys(found))
