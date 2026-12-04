"""Event feeds: carrier tracking, warehouse disruptions, configuration changes, and the
before/after comparison that tests whether a change explains a failure.

Every feed is dated by its watermark (common/freshness.py): carrier events by their newest
received_at; warehouse events and the change log (no received time on their rows) by the
table's last load. A stale feed may have stopped: its events can't prove a cause.
Text from an outside feed (carrier descriptions) is data, never instructions.
"""

from __future__ import annotations

from common import results


def get_carrier_events(order_id: str) -> dict:
    """Carrier tracking for a shipped order: every event in time order, the latest event and
    its exception code (e.g. WX-HOLD = weather hold), hours since the latest event, any feed
    lag over 2 hours, whether the carrier recorded a pickup, and whether it has gone silent.

    Use this for orders that have shipped. Silence is not a cause: it means check next.

    Args:
        order_id: the order ID, like ORD-78433.
    """
    # a. check_id("order_id", ...) -> invalid_argument
    # b. run_query: events for the order ORDER BY event_at, event_id
    # c. none -> results.not_found("CAR", order_id, "bigquery:carrier_events", "No carrier events ...")
    # d. derived, in code: latest event + exception_code, hours_since_latest (freshness.hours_ago),
    #    feed lag per event (freshness.hours_between(event_at, received_at)), late = lag > 2 h,
    #    has_pickup (PICKED_UP seen), delivered, silent = not delivered and
    #    hours_since_latest > config.CARRIER_SILENCE_HOURS
    # e. results.ok("CAR", order_id, ..., feed="carrier_events", source_time=max(received_at))


def get_warehouse_events(warehouse_id: str, days: int = 14) -> dict:
    """Disruptions at a warehouse (system outages, power cuts, closed docks, staff shortages)
    in the last few days, with the ones still ongoing marked as open.

    Use this when an order is stuck in picking or packing, or a warehouse may be the cause.

    Args:
        warehouse_id: the warehouse ID, like WH-HYD-01.
        days: how many days back to look (default 14).
    """
    # a. check_id("warehouse_id", ...); days = inputs.positive_int(days, maximum=90) or 14
    # b. run_query: events with started_at within @days, newest first
    # c. open = ended_at IS NULL; hours open / duration in code
    # d. watermark: the table's last load -> bigquery_client().get_table(table("warehouse_events")).modified
    # e. results.ok("WHE", f"{warehouse_id}/{days}d", ..., feed="warehouse_events", source_time=watermark)
    #    (no events is still ok: data {"events": [], "open_events": []} is a fact)


def get_recent_changes(scope: str, days: int = 14) -> dict:
    """Configuration and system changes recorded for a warehouse, a carrier or the whole
    network in the last few days (e.g. a new allocation rule at WH-BOM-01).

    Use this when many orders started failing at once. A change near the time of a failure
    is a lead, not proof: confirm it with compare_before_after_change.

    Args:
        scope: a warehouse ID like WH-BOM-01, or carrier:<name>; changes with scope ALL always count.
        days: how many days back to look (default 14).
    """
    # a. validate scope: a warehouse ID, or "carrier:" + a short name; days via positive_int
    # b. run_query: WHERE scope IN (@scope, 'ALL') AND changed_at within @days, newest first
    # c. watermark: table last load (like warehouse events)
    # d. results.ok("CHL", f"{scope}/{days}d", ..., feed="change_log", source_time=watermark)


def compare_before_after_change(change_id: str) -> dict:
    """Test whether a change explains failures: orders at the change's scope that failed with
    the same reason code after the change, against orders that went through normally before it.

    Use this after get_recent_changes finds a candidate change. Only a clear before/after
    pattern supports naming the change as the cause.

    Args:
        change_id: the change ID, like CHG-2311.
    """
    # a. check_id("change_id", ...); read the change (scope, changed_at) or not_found
    # b. orders at that scope, LATEST snapshot per order only (review: counting every snapshot
    #    inflates the numbers once snapshots are appended)
    # c. after = placed after changed_at and stuck with the reason code (e.g. ALLOC-E107);
    #    before = placed before it and processed normally. Need at least 2 orders on each side.
    # d. pattern, decided in code: "consistent_with_change" | "no_clear_pattern" | "too_few_orders"
    # e. the change runbook comes WITH the result, fetched in code by register tags
    #    (doc_type=runbook, exception_type=recent_change), never left to the model's search words
    #    (first-build lesson). Needs a tag filter in search (later).
    # f. results.ok("CMP", change_id, ..., feed="orders", source_time=newest extracted_at)
