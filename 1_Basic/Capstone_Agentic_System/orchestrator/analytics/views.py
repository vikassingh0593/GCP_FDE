"""The views the analytics sub-agent may query: the only data its SQL can reach.

    python -m orchestrator.analytics.views     create or replace them (scripts/load_data.py does it too)

Why views and not the tables:
  - no customer data: customer_name, customer_phone, shipping_address and payment_status don't exist
    here (payment status only as payment_hold true/false);
  - no outside free text: carrier and warehouse event descriptions are left out, so text written by
    another company can't reach the model as query results (prompt injection);
  - the rules are already applied: one row per order (its latest snapshot), latest inventory per
    warehouse and SKU, and the computed columns (is_delayed, overdue_hours, open...) so a generated
    query can't get "latest snapshot" or "overdue" wrong.
"""

from __future__ import annotations

from common import config

SHIPPED = "('SHIPPED', 'OUT_FOR_DELIVERY', 'DELIVERED')"

# name -> (what one row is, {column: meaning}, SELECT over the base table)
VIEWS: dict[str, tuple[str, dict[str, str], str]] = {
    "v_orders": (
        "one row per order: its latest snapshot",
        {"order_id": "ORD-xxxxx", "order_type": "B2C or B2B", "shipping_city": "city", "sku": "SKU-xxxxx",
         "quantity": "units ordered", "warehouse_id": "assigned warehouse, WH-XXX-NN",
         "status": "PLACED, ALLOCATION_PENDING, ALLOCATED, PICKING, PACKED, ON_HOLD, SHIPPED, OUT_FOR_DELIVERY, "
                   "DELIVERED, CANCELLED",
         "status_reason_code": "why it is stuck (ALLOC-E101, ALLOC-E107, PAY-H201...) or NULL",
         "carrier": "carrier name or NULL", "placed_at": "TIMESTAMP", "promised_delivery_at": "TIMESTAMP",
         "last_updated_at": "TIMESTAMP of the last status change", "payment_hold": "BOOL: on a credit hold",
         "shipped": "BOOL: handed to the carrier (SHIPPED, OUT_FOR_DELIVERY or DELIVERED)",
         "open": "BOOL: not delivered and not cancelled",
         "is_delayed": "BOOL: open and past its promised delivery time",
         "overdue_hours": "FLOAT: hours past the promise for an open order, else 0",
         "hours_in_status": "FLOAT: hours since the last status change"},
        f"""SELECT order_id, order_type, shipping_city, sku, quantity, warehouse_id, status, status_reason_code,
  carrier, placed_at, promised_delivery_at, last_updated_at,
  payment_status = 'CREDIT_HOLD' AS payment_hold,
  status IN {SHIPPED} AS shipped,
  status NOT IN ('DELIVERED', 'CANCELLED') AS open,
  status NOT IN ('DELIVERED', 'CANCELLED') AND promised_delivery_at < CURRENT_TIMESTAMP() AS is_delayed,
  IF(status NOT IN ('DELIVERED', 'CANCELLED'),
     ROUND(GREATEST(TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), promised_delivery_at, MINUTE), 0) / 60, 1), 0) AS overdue_hours,
  ROUND(TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), last_updated_at, MINUTE) / 60, 1) AS hours_in_status
FROM `{config.table_id(config.OPERATIONAL_TABLES["orders"])}`
QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY extracted_at DESC) = 1"""),
    "v_inventory": (
        "one row per warehouse and SKU: the latest snapshot",
        {"warehouse_id": "WH-XXX-NN", "sku": "SKU-xxxxx", "on_hand": "units in the building",
         "reserved": "units held for other orders", "available": "on_hand - reserved",
         "snapshot_at": "TIMESTAMP of the snapshot",
         "snapshot_age_minutes": "INT: minutes since the snapshot (over 300 = stale)"},
        f"""SELECT warehouse_id, sku, on_hand, reserved, available, snapshot_at,
  TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), snapshot_at, MINUTE) AS snapshot_age_minutes
FROM `{config.table_id(config.OPERATIONAL_TABLES["inventory"])}`
QUALIFY ROW_NUMBER() OVER (PARTITION BY warehouse_id, sku ORDER BY snapshot_at DESC) = 1"""),
    "v_carrier_events": (
        "one row per carrier tracking event",
        {"event_id": "CE-xxxx", "order_id": "ORD-xxxxx", "carrier": "carrier name",
         "event_code": "PICKED_UP, MANIFESTED, IN_TRANSIT, ARRIVED_AT_HUB, EXCEPTION, OUT_FOR_DELIVERY, DELIVERED",
         "exception_code": "WX-HOLD, HUB-CONG, ADDR-INC, NO-PICKUP, RTO-INIT or NULL", "location": "where",
         "event_at": "TIMESTAMP it happened", "received_at": "TIMESTAMP we received it",
         "feed_lag_hours": "FLOAT: hours between happening and arriving (over 2 = late)"},
        f"""SELECT event_id, order_id, carrier, event_code, exception_code, location, event_at, received_at,
  ROUND(TIMESTAMP_DIFF(received_at, event_at, MINUTE) / 60, 1) AS feed_lag_hours
FROM `{config.table_id(config.OPERATIONAL_TABLES["carrier_events"])}`"""),
    "v_warehouse_events": (
        "one row per warehouse disruption",
        {"event_id": "WHE-xxxx", "warehouse_id": "WH-XXX-NN",
         "event_type": "SYSTEM_DOWN, POWER_OUTAGE, DOCK_CLOSED, LABOUR_SHORTAGE", "severity": "LOW, MEDIUM, HIGH",
         "started_at": "TIMESTAMP", "ended_at": "TIMESTAMP or NULL", "is_open": "BOOL: still ongoing"},
        f"""SELECT event_id, warehouse_id, event_type, severity, started_at, ended_at, ended_at IS NULL AS is_open
FROM `{config.table_id(config.OPERATIONAL_TABLES["warehouse_events"])}`"""),
    "v_change_log": (
        "one row per configuration change",
        {"change_id": "CHG-xxxx", "changed_at": "TIMESTAMP", "system": "which system", "scope": "WH-XXX-NN, carrier:Name or ALL",
         "change_type": "kind of change", "description": "what changed", "changed_by": "owning team", "ticket": "ticket ID"},
        f"""SELECT change_id, changed_at, system, scope, change_type, description, changed_by, ticket
FROM `{config.table_id(config.OPERATIONAL_TABLES["change_log"])}`"""),
}


def schema_text() -> str:
    """The views as the sub-agent's instruction shows them: name, what a row is, columns and meanings."""
    blocks = []
    for name, (row, columns, _) in VIEWS.items():
        cols = "\n".join(f"    {c}: {meaning}" for c, meaning in columns.items())
        blocks.append(f"{name} ({row}):\n{cols}")
    return "\n\n".join(blocks)


def ensure_views(client=None) -> list[str]:
    """CREATE OR REPLACE every view; returns their full IDs."""
    from common.clients import bigquery_client

    client = client or bigquery_client()
    created = []
    for name, (row, _, select) in VIEWS.items():
        view = config.table_id(name)
        client.query(f"CREATE OR REPLACE VIEW `{view}` OPTIONS (description = {row!r}) AS\n{select}").result(timeout=60)
        created.append(view)
    return created


if __name__ == "__main__":
    for view in ensure_views():
        print("view ready:", view)
