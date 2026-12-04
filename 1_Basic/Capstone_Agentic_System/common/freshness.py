"""Freshness, decided by code, for every feed (Gate 1, review finding 2).

Every fact has a source time: when the source says it was true (an order's extraction time,
a stock snapshot time) or, for an event feed, the feed's watermark (the latest time the feed
delivered anything: its latest received_at, or the table's last load when rows carry none).
Older than the feed's allowed age = "stale": shown as stale, never used as current evidence.
The first build checked this for orders and stock only, so a five-day-old WX-HOLD from a feed
that had stopped still "proved" a cause. Here every feed has a limit.

No source time = freshness can't be proven = stale. A source time in the future (clock skew,
a bad load) can't be trusted either = stale.

The model never does this arithmetic: tools return ages and hour counts worked out here, so
"the snapshot is 2 days old" is a fact, not a guess.
"""

from __future__ import annotations

from datetime import datetime, timezone

from common import config

# Allowed age per feed, in minutes (all from config / lab.env).
FEED_MAX_AGE_MINUTES = {
    "orders": config.ORDER_MAX_AGE_MINUTES,
    "inventory": config.INVENTORY_MAX_AGE_MINUTES,
    "carrier_events": config.CARRIER_FEED_MAX_AGE_MINUTES,
    "warehouse_events": config.WAREHOUSE_FEED_MAX_AGE_MINUTES,
    "change_log": config.CHANGE_LOG_MAX_AGE_MINUTES,
}
FUTURE_TOLERANCE_MINUTES = 1     # a source time this far ahead is clock noise; more is untrustworthy


def utc(value: datetime) -> datetime:
    """A naive datetime is treated as UTC (BigQuery returns aware times; CSV parsing may not)."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def age_minutes(source_time: datetime | None, now: datetime | None = None) -> int | None:
    """Whole minutes since source_time (negative if it lies in the future); None without a time."""
    if source_time is None:
        return None
    return int((utc(now or now_utc()) - utc(source_time)).total_seconds() // 60)


def max_age_minutes(feed: str) -> int:
    """The allowed age for a feed; an unknown feed name is a bug, not a default."""
    if feed not in FEED_MAX_AGE_MINUTES:
        raise ValueError(f"unknown feed {feed!r}; known: {sorted(FEED_MAX_AGE_MINUTES)}")
    return FEED_MAX_AGE_MINUTES[feed]


def freshness(feed: str, source_time: datetime | None, now: datetime | None = None) -> str:
    """'fresh' or 'stale' for a fact (or a feed watermark) from this feed."""
    age = age_minutes(source_time, now)
    if age is None or age < -FUTURE_TOLERANCE_MINUTES or age > max_age_minutes(feed):
        return "stale"
    return "fresh"


def hours_between(earlier: datetime | None, later: datetime | None) -> float | None:
    """Hours from earlier to later, one decimal (e.g. a carrier event's feed lag)."""
    if earlier is None or later is None:
        return None
    return round((utc(later) - utc(earlier)).total_seconds() / 3600, 1)


def hours_ago(when: datetime | None, now: datetime | None = None) -> float | None:
    """Positive for the past, negative for the future (e.g. a promise time still ahead)."""
    return hours_between(when, now or now_utc())
