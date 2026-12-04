"""get_order: the order's current state, from the latest order snapshot."""

from __future__ import annotations

from common import results


def get_order(order_id: str) -> dict:
    """Look up one order: its status, reason code, quantity, assigned warehouse, carrier,
    promised delivery time and how overdue it is.

    Use this first for any question about a specific order (e.g. ORD-78421). The result says
    whether the order data is fresh or stale; stale order data must not be used to name a cause.

    Args:
        order_id: the order ID, like ORD-78421.
    """
    # a. order_id, problem = inputs.check_id("order_id", order_id)
    #    problem -> return results.error("bigquery:orders", "invalid_argument", problem)
    # b. run_query: the LATEST snapshot only (ORDER BY extracted_at DESC LIMIT 1), parameterised
    #    (@order_id), selecting allowlisted columns ONLY: no customer_name, customer_phone or
    #    shipping_address. A field the model never receives can't leak.
    #    QueryFailed as failure -> return failure.result
    # c. no row -> return results.not_found("ORD", order_id, "bigquery:orders", "No order ...")
    # d. derived facts, worked out in code (the model never does the arithmetic):
    #    - overdue_hours  (now - promised_delivery_at, if positive) / hours_to_promise otherwise
    #    - shipped        (status in SHIPPED, IN_TRANSIT, DELIVERED ...)
    #    - payment_hold   True/False + status_reason_code (PAY-H...), instead of the raw
    #                     payment_status (review: payment status leaked into answers)
    # e. return results.ok("ORD", order_id, "bigquery:orders", data,
    #                      feed="orders", source_time=row["extracted_at"])
