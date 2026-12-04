"""get_order: the order's current state, from the latest order snapshot."""

from __future__ import annotations

from common import freshness, inputs, results
from orchestrator.tools import query

SOURCE = "bigquery:orders"

# Only these columns may leave the table. Never customer_name, customer_phone, shipping_address
# or payment_status: a field the model never receives can't leak (payment status reaches the
# model only as payment_hold true/false, worked out inside BigQuery).
ORDER_COLUMNS = ("order_id", "order_type", "shipping_city", "sku", "quantity", "warehouse_id", "status",
                 "status_reason_code", "carrier", "tracking_number", "placed_at",
                 "promised_delivery_at", "last_updated_at", "extracted_at")
SHIPPED = ("SHIPPED", "DELIVERED")


def get_order(order_id: str) -> dict:
    """Look up one order: its status, reason code, quantity, assigned warehouse, carrier,
    promised delivery time and how overdue it is.

    Use this first for any question about a specific order (e.g. ORD-78421). The result says
    whether the order data is fresh or stale; stale order data must not be used to name a cause.

    Args:
        order_id: the order ID, like ORD-78421.
    """
    order_id, problem = inputs.check_id("order_id", order_id)
    if problem:
        return results.error(SOURCE, "invalid_argument", problem)

    # The latest snapshot only: an order system appends snapshots over time.
    sql = f"""
        SELECT {", ".join(ORDER_COLUMNS)}, payment_status = 'CREDIT_HOLD' AS payment_hold
        FROM `{query.table("orders")}`
        WHERE order_id = @order_id
        ORDER BY extracted_at DESC
        LIMIT 1"""
    try:
        rows = query.run_query(sql, [query.param("order_id", order_id)], SOURCE)
    except query.QueryFailed as failed:
        return failed.result
    if not rows:
        return results.not_found("ORD", order_id, SOURCE, f"No order {order_id} in the order system.")
    row = rows[0]

    # The numbers, worked out here: the model never does the arithmetic.
    now = freshness.now_utc()
    late = freshness.hours_ago(row["promised_delivery_at"], now) or 0.0     # positive = past the promise
    data = {
        **{name: row[name] for name in ORDER_COLUMNS if not name.endswith("_at")},
        "placed_at": results.iso(row["placed_at"]),
        "promised_delivery_at": results.iso(row["promised_delivery_at"]),
        "last_updated_at": results.iso(row["last_updated_at"]),
        "overdue_hours": late if late > 0 else 0.0,
        "hours_to_promise": -late if late < 0 else 0.0,
        "hours_in_status": freshness.hours_ago(row["last_updated_at"], now),
        "shipped": row["status"] in SHIPPED,
        "payment_hold": bool(row["payment_hold"]),
    }
    return results.ok("ORD", order_id, SOURCE, data, feed="orders", source_time=row["extracted_at"], now=now)
