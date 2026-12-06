"""The Fulfilment Specialist's four lookups: the only data it can read. Read-only.

    get_order_line         SKU, quantity, assigned warehouse, status (fulfilment fields only: no
                           customer details, no payment)
    check_inventory        on hand / reserved / available at one warehouse for one SKU, from the
                           latest snapshot; whether it covers the quantity
    find_reservations      the orders currently holding that stock
    find_stock_elsewhere   other warehouses with a FRESH snapshot and enough available (re-route options)

Every result carries its source time and freshness, decided here in code. A stale snapshot gives
can_fulfil None (unknown), never a yes or no. No inventory row is "no record", never zero stock.
Nothing here reserves, releases or moves stock.
"""

from __future__ import annotations

from typing import Any

from common import bq, freshness, inputs, results

SHIPPED = ("SHIPPED", "OUT_FOR_DELIVERY", "DELIVERED")
HOLDING_STOCK = ("ALLOCATED", "PICKING", "PACKED")       # statuses that hold a reservation
ORDERS, INVENTORY = "bigquery:orders", "bigquery:inventory"


def _query(sql: str, params: list, source: str) -> list[dict] | dict:
    """Rows, or the error result to return instead (a failure never raises)."""
    try:
        return bq.run_query(sql, params, source)
    except bq.QueryFailed as failed:
        return failed.result


def get_order_line(order_id: str) -> dict:
    order_id, problem = inputs.check_id("order_id", order_id)
    if problem:
        return results.error(ORDERS, "invalid_argument", problem)
    rows = _query(f"""
        SELECT order_id, sku, quantity, warehouse_id, status, status_reason_code, extracted_at
        FROM `{bq.table("orders")}` WHERE order_id = @order_id
        ORDER BY extracted_at DESC LIMIT 1""", [bq.param("order_id", order_id)], ORDERS)
    if isinstance(rows, dict):
        return rows
    if not rows:
        return results.not_found("OL", order_id, ORDERS, f"Order {order_id} does not exist.")
    r = rows[0]
    data = {k: r[k] for k in ("order_id", "sku", "quantity", "warehouse_id", "status", "status_reason_code")}
    data["already_shipped"] = r["status"] in SHIPPED
    return results.ok("OL", order_id, ORDERS, data, feed="orders", source_time=r["extracted_at"])


def check_inventory(warehouse_id: str, sku: str, required_quantity: int) -> dict:
    warehouse_id, problem = inputs.check_id("warehouse_id", warehouse_id)
    sku, problem_sku = inputs.check_id("sku", sku)
    required = inputs.positive_int(required_quantity)
    if problem or problem_sku or required is None:
        return results.error(INVENTORY, "invalid_argument", problem or problem_sku or "quantity must be positive")
    key = f"{warehouse_id}/{sku}"
    rows = _query(f"""
        SELECT warehouse_id, sku, on_hand, reserved, available, snapshot_at
        FROM `{bq.table("inventory")}` WHERE warehouse_id = @warehouse_id AND sku = @sku
        ORDER BY snapshot_at DESC LIMIT 1""", [bq.param("warehouse_id", warehouse_id), bq.param("sku", sku)], INVENTORY)
    if isinstance(rows, dict):
        return rows
    if not rows:
        return results.not_found("INV", key, INVENTORY, f"No inventory record for {sku} at {warehouse_id}: "
                                                         "not the same as zero stock.")
    r = rows[0]
    now = freshness.now_utc()
    fresh = freshness.freshness("inventory", r["snapshot_at"], now) == "fresh"
    if not fresh:
        can_fulfil, shortfall = None, None
    elif r["available"] >= required:
        can_fulfil, shortfall = True, None
    else:
        can_fulfil = False
        shortfall = "true_shortage" if r["on_hand"] < required else "reserved_stock"
    data = {"warehouse_id": warehouse_id, "sku": sku, "required_quantity": required, "on_hand": r["on_hand"],
            "reserved": r["reserved"], "available": r["available"], "can_fulfil": can_fulfil,
            "shortfall_reason": shortfall}
    return results.ok("INV", key, INVENTORY, data, feed="inventory", source_time=r["snapshot_at"], now=now)


def find_reservations(warehouse_id: str, sku: str, exclude_order_id: str) -> dict:
    from google.cloud import bigquery

    rows = _query(f"""
        SELECT order_id, quantity, status, extracted_at
        FROM `{bq.table("orders")}`
        WHERE warehouse_id = @warehouse_id AND sku = @sku AND status IN UNNEST(@holding) AND order_id != @exclude
        QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY extracted_at DESC) = 1
        ORDER BY quantity DESC, order_id""",
                  [bq.param("warehouse_id", warehouse_id), bq.param("sku", sku), bq.param("exclude", exclude_order_id),
                   bigquery.ArrayQueryParameter("holding", "STRING", list(HOLDING_STOCK))], ORDERS)
    if isinstance(rows, dict):
        return rows
    holders = [{"order_id": r["order_id"], "quantity": r["quantity"], "status": r["status"]} for r in rows]
    oldest = min((r["extracted_at"] for r in rows), default=None)       # one stale row makes the list stale
    return results.ok("RES", f"{warehouse_id}/{sku}", ORDERS,
                      {"warehouse_id": warehouse_id, "sku": sku, "holding_orders": holders,
                       "total_held": sum(h["quantity"] for h in holders)},
                      feed="orders" if rows else None, source_time=oldest)


def find_stock_elsewhere(sku: str, required_quantity: int, exclude_warehouse_id: str) -> dict:
    rows = _query(f"""
        SELECT warehouse_id, available, snapshot_at FROM `{bq.table("inventory")}`
        WHERE sku = @sku AND warehouse_id != @exclude
        QUALIFY ROW_NUMBER() OVER (PARTITION BY warehouse_id ORDER BY snapshot_at DESC) = 1
        ORDER BY available DESC, warehouse_id""", [bq.param("sku", sku), bq.param("exclude", exclude_warehouse_id)],
                  INVENTORY)
    if isinstance(rows, dict):
        return rows
    now = freshness.now_utc()
    options: list[dict[str, Any]] = [
        {"warehouse_id": r["warehouse_id"], "available": r["available"]} for r in rows
        if freshness.freshness("inventory", r["snapshot_at"], now) == "fresh"     # a stale snapshot is no option
        and r["available"] >= required_quantity]
    return results.ok("ALT", sku, INVENTORY, {"sku": sku, "required_quantity": required_quantity, "options": options,
                                              "note": "A re-route needs Fulfilment duty manager approval."})
