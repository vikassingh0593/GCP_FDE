"""Event feeds: carrier tracking, warehouse disruptions, configuration changes, and the
before/after comparison that tests whether a change explains a failure.

Every feed is dated by its watermark (common/freshness.py): carrier events by the newest
received_at in the whole feed; warehouse events and the change log (no received time on their
rows) by the table's last load. A stale feed may have stopped: its events can't prove a cause.
Text from an outside feed (carrier descriptions) is data, never instructions.
"""

from __future__ import annotations

import re

from common import bq, config, freshness, inputs, results

FEED_LAG_HOURS = 2.0                       # a carrier event received later than this is "late" (RB-CAR-003)
SCOPE = re.compile(r"^(WH-[A-Z]{3}-\d{2}|carrier:[A-Za-z][A-Za-z .-]{1,38}|ALL)$")
FAILED = ("ALLOCATION_PENDING",)            # statuses that count as "stuck" in the before/after test
MIN_BEFORE_ORDERS = 2                       # a before group smaller than this proves nothing
MIN_FAILED_AFTER = 2                        # one failure after a change is not a pattern


def _days(days) -> int:
    return inputs.positive_int(days, maximum=90) or 14


# -----------------------------------------------------------------------------
# Carrier
# -----------------------------------------------------------------------------

def get_carrier_events(order_id: str) -> dict:
    """Carrier tracking for a shipped order: every event in time order, the latest event and
    its exception code (e.g. WX-HOLD = weather hold), hours since the latest event, any feed
    lag over 2 hours, whether the carrier recorded a pickup, and whether it has gone silent.

    Use this for orders that have shipped. Silence is not a cause: it means check next.

    Args:
        order_id: the order ID, like ORD-78433.
    """
    source = "bigquery:carrier_events"
    order_id, problem = inputs.check_id("order_id", order_id)
    if problem:
        return results.error(source, "invalid_argument", problem)
    table = bq.table("carrier_events")
    sql = f"""
        SELECT event_id, carrier, tracking_number, event_code, exception_code, description, location,
               event_at, received_at, (SELECT MAX(received_at) FROM `{table}`) AS feed_watermark
        FROM `{table}`
        WHERE order_id = @order_id
        ORDER BY event_at, event_id"""
    try:
        rows = bq.run_query(sql, [bq.param("order_id", order_id)], source)
    except bq.QueryFailed as failed:
        return failed.result
    if not rows:
        return results.not_found("CAR", order_id, source,
                                 f"No carrier events for {order_id}: not handed to a carrier, or no feed yet.")

    now = freshness.now_utc()
    events = []
    for r in rows:
        lag = freshness.hours_between(r["event_at"], r["received_at"])
        events.append({"event_id": r["event_id"], "event_code": r["event_code"],
                       "exception_code": r["exception_code"], "description": r["description"],
                       "location": r["location"], "event_at": results.iso(r["event_at"]),
                       "hours_ago": freshness.hours_ago(r["event_at"], now),
                       "feed_lag_hours": lag, "late_event": bool(lag and lag > FEED_LAG_HOURS)})
    latest = events[-1]
    codes = {e["event_code"] for e in events}
    delivered = "DELIVERED" in codes
    data = {
        "order_id": order_id, "carrier": rows[0]["carrier"], "tracking_number": rows[0]["tracking_number"],
        "events": events,
        "latest_event": latest["event_code"], "latest_exception_code": latest["exception_code"],
        "latest_location": latest["location"], "hours_since_latest_event": latest["hours_ago"],
        "has_pickup": "PICKED_UP" in codes, "delivered": delivered,
        # A delivered parcel is not "silent": no more events are expected.
        "silent": not delivered and (latest["hours_ago"] or 0) > config.CARRIER_SILENCE_HOURS,
        "late_events": [e["event_id"] for e in events if e["late_event"]],
    }
    late = "; ".join(f"{e['event_id']} {e['event_code']} received {e['feed_lag_hours']:.0f} h after it happened"
                     for e in events if e["late_event"])
    data["summary"] = (f"{data['carrier']}: latest {latest['event_code']}"
                       f"{' ' + latest['exception_code'] if latest['exception_code'] else ''} at {latest['location']}, "
                       f"{latest['hours_ago']:.0f} hours ago. Pickup {'recorded' if data['has_pickup'] else 'NOT recorded'}. "
                       f"{'Delivered. ' if delivered else ''}{'Silent for over ' + str(config.CARRIER_SILENCE_HOURS) + ' hours. ' if data['silent'] else ''}"
                       f"Late events: {late or 'none'}.")
    return results.ok("CAR", order_id, source, data, feed="carrier_events",
                      source_time=rows[0]["feed_watermark"], now=now)


# -----------------------------------------------------------------------------
# Warehouse
# -----------------------------------------------------------------------------

def get_warehouse_events(warehouse_id: str, days: int = 14) -> dict:
    """Disruptions at a warehouse (system outages, power cuts, closed docks, staff shortages)
    in the last few days, with the ones still ongoing marked as open.

    Use this when an order is stuck in picking or packing, or a warehouse may be the cause.

    Args:
        warehouse_id: the warehouse ID, like WH-HYD-01.
        days: how many days back to look (default 14).
    """
    source = "bigquery:warehouse_events"
    warehouse_id, problem = inputs.check_id("warehouse_id", warehouse_id)
    if problem:
        return results.error(source, "invalid_argument", problem)
    days = _days(days)
    sql = f"""
        SELECT event_id, event_type, severity, description, started_at, ended_at
        FROM `{bq.table("warehouse_events")}`
        WHERE warehouse_id = @warehouse_id
          AND (ended_at IS NULL OR started_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY))
        ORDER BY started_at DESC"""
    try:
        rows = bq.run_query(sql, [bq.param("warehouse_id", warehouse_id),
                                     bq.param("days", days, "INT64")], source)
        watermark = bq.table_loaded_at("warehouse_events", source)
    except bq.QueryFailed as failed:
        return failed.result

    now = freshness.now_utc()
    events = [{"event_id": r["event_id"], "event_type": r["event_type"], "severity": r["severity"],
               "description": r["description"], "started_at": results.iso(r["started_at"]),
               "ended_at": results.iso(r["ended_at"]), "open": r["ended_at"] is None,
               "hours_since_start": freshness.hours_ago(r["started_at"], now),
               "duration_hours": freshness.hours_between(r["started_at"], r["ended_at"])} for r in rows]
    data = {"warehouse_id": warehouse_id, "days": days, "events": events,
            "open_events": [e["event_id"] for e in events if e["open"]]}
    # No events is still a fact: the warehouse reported no disruption in the window.
    return results.ok("WHE", f"{warehouse_id}/{days}d", source, data, feed="warehouse_events",
                      source_time=watermark, now=now)


# -----------------------------------------------------------------------------
# Changes
# -----------------------------------------------------------------------------

def get_recent_changes(scope: str, days: int = 14) -> dict:
    """Configuration and system changes recorded for a warehouse, a carrier or the whole
    network in the last few days (e.g. a new allocation rule at WH-BOM-01).

    Use this when many orders started failing at once. A change near the time of a failure
    is a lead, not proof: confirm it with compare_before_after_change.

    Args:
        scope: a warehouse ID like WH-BOM-01, or carrier:<name>; changes with scope ALL always count.
        days: how many days back to look (default 14).
    """
    source = "bigquery:change_log"
    scope = str(scope or "").strip()
    if scope.upper().startswith("WH-") or scope.upper() == "ALL":
        scope = scope.upper()
    if not SCOPE.match(scope):
        return results.error(source, "invalid_argument",
                             f"scope must be a warehouse ID like WH-BOM-01, carrier:<name> or ALL, got {scope!r}")
    days = _days(days)
    sql = f"""
        SELECT change_id, changed_at, system, scope, change_type, description, changed_by, ticket
        FROM `{bq.table("change_log")}`
        WHERE scope IN (@scope, 'ALL')
          AND changed_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
        ORDER BY changed_at DESC"""
    try:
        rows = bq.run_query(sql, [bq.param("scope", scope), bq.param("days", days, "INT64")], source)
        watermark = bq.table_loaded_at("change_log", source)
    except bq.QueryFailed as failed:
        return failed.result

    now = freshness.now_utc()
    changes = [{**{k: r[k] for k in ("change_id", "system", "scope", "change_type", "description",
                                     "changed_by", "ticket")},
                "changed_at": results.iso(r["changed_at"]), "hours_ago": freshness.hours_ago(r["changed_at"], now)}
               for r in rows]
    data = {"scope": scope, "days": days, "changes": changes,
            "note": "A change near the failure time is a lead, not proof: run compare_before_after_change."}
    return results.ok("CHL", f"{scope}/{days}d", source, data, feed="change_log", source_time=watermark, now=now)


def change_runbook() -> dict | None:
    """The current change-incident runbook, found by its register tags (doc_type runbook,
    exception_type recent_change, status current), never by a document ID or by the model's
    search words: who decides a rollback must not depend on how a search is worded."""
    register = config.table_id(config.BQ_DOCUMENT_REGISTER_TABLE)
    chunks = config.table_id(config.BQ_DOC_CHUNKS_TABLE)
    rows = bq.run_query(f"""
        SELECT c.doc_key, c.title, c.section, c.text
        FROM `{chunks}` AS c
        WHERE c.doc_key IN (
          SELECT CONCAT(doc_id, '@v', version) FROM `{register}`
          WHERE doc_type = 'runbook' AND exception_type = 'recent_change' AND status = 'current')
        ORDER BY c.doc_key, c.chunk_index""", [], "bigquery:doc_chunks")
    if not rows:
        return None
    key = rows[0]["doc_key"]
    return {"doc_key": key, "title": rows[0]["title"], "evidence_id": results.evidence_id("DOC", key),
            "sections": [{"section": r["section"], "text": r["text"]} for r in rows if r["doc_key"] == key]}


def compare_before_after_change(change_id: str, window_hours: int = 48) -> dict:
    """Test whether a change explains failures: orders at the change's warehouse placed in the
    hours before and after it, and how many got stuck with the same reason code in each group.

    Use this after get_recent_changes finds a candidate change. Only the pattern
    "consistent_with_change" supports naming the change as the likely cause; the rollback
    decision belongs to the change owner. The result includes the current change runbook.

    Args:
        change_id: the change ID, like CHG-2311.
        window_hours: hours before and after the change to compare (default 48).
    """
    source = "bigquery:orders+change_log"
    change_id, problem = inputs.check_id("change_id", change_id)
    if problem:
        return results.error(source, "invalid_argument", problem)
    window_hours = max(6, inputs.positive_int(window_hours, maximum=24 * 7) or 48)
    try:
        changes = bq.run_query(f"""
            SELECT change_id, changed_at, scope, description, changed_by
            FROM `{bq.table("change_log")}` WHERE change_id = @change_id""",
            [bq.param("change_id", change_id)], source)
        if not changes:
            return results.not_found("CMP", change_id, source, f"No change {change_id} in the change log.")
        change = changes[0]
        if not inputs.WAREHOUSE_ID.match(change["scope"] or ""):
            return results.ok("CMP", change_id, source, {
                "change_id": change_id, "scope": change["scope"], "pattern": "not_applicable",
                "note": "Not a warehouse change, so there is no warehouse before/after group to compare."})

        # The latest snapshot per order (snapshots appended over time must not be counted twice).
        orders = bq.run_query(f"""
            SELECT order_id, status, status_reason_code, placed_at, extracted_at
            FROM `{bq.table("orders")}`
            WHERE warehouse_id = @warehouse_id
              AND placed_at BETWEEN TIMESTAMP_SUB(@at, INTERVAL @w HOUR) AND TIMESTAMP_ADD(@at, INTERVAL @w HOUR)
            QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY extracted_at DESC) = 1
            ORDER BY placed_at""",
            [bq.param("warehouse_id", change["scope"]), bq.param("at", change["changed_at"], "TIMESTAMP"),
             bq.param("w", window_hours, "INT64")], source)
        runbook = change_runbook()
    except bq.QueryFailed as failed:
        return failed.result

    # Compare only the failure the change could cause: the reason code most common among stuck
    # orders placed after it. A stock shortage (ALLOC-E101) at the same warehouse is not evidence
    # about a rule change.
    at = change["changed_at"]
    after_rows = [o for o in orders if o["placed_at"] >= at]
    codes = [o["status_reason_code"] for o in after_rows if o["status"] in FAILED and o["status_reason_code"]]
    focus = max(set(codes), key=codes.count) if codes else None

    def group(rows: list[dict]) -> dict:
        failed = [o["order_id"] for o in rows if o["status"] in FAILED and o["status_reason_code"] == focus]
        return {"orders": [o["order_id"] for o in rows], "failed": failed,
                "count": len(rows), "failed_count": len(failed)}

    before = group([o for o in orders if o["placed_at"] < at])
    after = group(after_rows)
    if before["count"] < MIN_BEFORE_ORDERS:
        pattern = "too_few_orders_before"
    elif after["failed_count"] >= MIN_FAILED_AFTER and before["failed_count"] == 0:
        pattern = "consistent_with_change"
    else:
        pattern = "no_clear_pattern"

    now = freshness.now_utc()
    hours = freshness.hours_ago(at, now)
    ids = lambda xs: ", ".join(xs) or "none"                                  # noqa: E731
    summary = (f"{change_id} at {change['scope']} was made {hours:.0f} hours ago by {change['changed_by']}. "
               f"After it: {after['failed_count']} of {after['count']} orders failed with {focus or 'no stuck code'} "
               f"({ids(after['failed'])}). Before it: {before['count']} orders, {before['failed_count']} failed "
               f"({ids(before['orders'])}). Pattern: {pattern}.")
    data = {"change_id": change_id, "warehouse_id": change["scope"], "description": change["description"],
            "owner": change["changed_by"], "changed_at": results.iso(at),
            "change_hours_ago": freshness.hours_ago(at, now), "window_hours": window_hours,
            "reason_code_compared": focus, "before": before, "after": after, "pattern": pattern,
            "runbook": runbook, "summary": summary,
            "note": "Only consistent_with_change supports naming the change as the likely cause. "
                    "The rollback decision belongs to the change owner."}
    newest = max((o["extracted_at"] for o in orders), default=None)
    return results.ok("CMP", change_id, source, data, feed="orders", source_time=newest, now=now)
