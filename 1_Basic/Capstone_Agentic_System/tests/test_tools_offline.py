"""orchestrator/tools: the logic of each tool, with the queries replaced by fixed rows (no cloud).

The real queries run in the notebook (scripts/full_code.ipynb, Tools section). Here: input
checks, not-found, the allowlist (no customer field can leave), the numbers worked out in code,
the before/after rules, and search results turned into evidence.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from common import masking
from common import bq
from orchestrator.tools import events, knowledge, orders

NOW = datetime.now(timezone.utc)


def ago(hours: float) -> datetime:
    return NOW - timedelta(hours=hours)


@pytest.fixture
def rows(monkeypatch):
    """Replace run_query: each call returns the next list from the queue."""
    queue: list[list[dict]] = []
    monkeypatch.setattr(bq, "run_query", lambda sql, params, source: queue.pop(0))
    monkeypatch.setattr(bq, "table_loaded_at", lambda name, source: ago(0.5))
    return queue


# --- get_order ---------------------------------------------------------------------------------

def order_row(**overrides) -> dict:
    row = {"order_id": "ORD-78421", "order_type": "B2C", "shipping_city": "Bengaluru", "sku": "SKU-74512",
           "quantity": 40, "warehouse_id": "WH-BLR-01", "status": "ALLOCATION_PENDING",
           "status_reason_code": "ALLOC-E101", "carrier": None, "tracking_number": None,
           "placed_at": ago(30), "promised_delivery_at": ago(6), "last_updated_at": ago(20),
           "extracted_at": ago(0.2), "payment_hold": False}
    return {**row, **overrides}


def test_get_order_refuses_a_bad_id_before_any_query(rows):
    r = orders.get_order("78421")
    assert r["status"] == "error" and r["error_type"] == "invalid_argument"
    assert rows == []                                       # nothing was queried (the queue is untouched)


def test_get_order_not_found_is_a_fact(rows):
    rows.append([])
    r = orders.get_order("ORD-99999")
    assert r["status"] == "not_found" and r["evidence_id"].startswith("EV-ORD-ORD-99999-")


def test_get_order_works_out_the_numbers_and_never_returns_customer_fields(rows):
    rows.append([order_row()])
    r = orders.get_order("ord-78421 ")
    d = r["data"]
    assert r["status"] == "ok" and r["freshness"] == "fresh"
    assert d["overdue_hours"] == 6.0 and d["hours_to_promise"] == 0.0 and d["hours_in_status"] == 20.0
    assert d["shipped"] is False and d["payment_hold"] is False
    assert not set(d) & masking.SENSITIVE_KEYS


def test_get_order_stale_snapshot_is_marked_stale(rows):
    rows.append([order_row(extracted_at=ago(48))])
    assert orders.get_order("ORD-78421")["freshness"] == "stale"


def test_query_failure_becomes_the_tools_result(monkeypatch):
    failure = {"status": "error", "error_type": "timeout", "retryable": True, "message": "slow"}

    def fail(sql, params, source):
        raise bq.QueryFailed(failure)

    monkeypatch.setattr(bq, "run_query", fail)
    assert orders.get_order("ORD-78421") is failure


# --- carrier -----------------------------------------------------------------------------------

def carrier_row(code, hours, exception=None, lag=0.1, watermark=0.2):
    return {"event_id": f"CE-{code}", "carrier": "Blue Dart", "tracking_number": "BD1", "event_code": code,
            "exception_code": exception, "description": "x", "location": "Nagpur hub",
            "event_at": ago(hours), "received_at": ago(hours - lag), "feed_watermark": ago(watermark)}


def test_carrier_weather_hold_with_a_late_event(rows):
    rows.append([carrier_row("PICKED_UP", 30), carrier_row("EXCEPTION", 20, "WX-HOLD", lag=6)])
    d = events.get_carrier_events("ORD-78433")["data"]
    assert d["latest_exception_code"] == "WX-HOLD" and d["has_pickup"] is True
    assert d["silent"] is False and d["late_events"] == ["CE-EXCEPTION"]
    assert "latest EXCEPTION WX-HOLD at Nagpur hub" in d["summary"] and "CE-EXCEPTION EXCEPTION received 6 h" in d["summary"]


def test_carrier_silent_after_48_hours_but_never_once_delivered(rows):
    rows.append([carrier_row("PICKED_UP", 120), carrier_row("IN_TRANSIT", 96)])
    assert events.get_carrier_events("ORD-78468")["data"]["silent"] is True
    rows.append([carrier_row("PICKED_UP", 120), carrier_row("DELIVERED", 96)])
    assert events.get_carrier_events("ORD-78401")["data"]["silent"] is False


def test_a_stopped_carrier_feed_is_stale(rows):
    rows.append([carrier_row("PICKED_UP", 30, watermark=24 * 5)])
    assert events.get_carrier_events("ORD-78433")["freshness"] == "stale"


# --- before/after ------------------------------------------------------------------------------

CHANGE = {"change_id": "CHG-2311", "changed_at": ago(20), "scope": "WH-BOM-01",
          "description": "rule v2", "changed_by": "fulfilment-config-team"}


def order(oid, placed_hours, status="SHIPPED", code=None):
    return {"order_id": oid, "status": status, "status_reason_code": code, "placed_at": ago(placed_hours),
            "extracted_at": ago(0.2)}


@pytest.fixture
def no_runbook(monkeypatch):
    monkeypatch.setattr(events, "change_runbook", lambda: {"doc_key": "RB-CHG-006@v1"})


def test_before_after_consistent_with_the_change(rows, no_runbook):
    rows += [[CHANGE], [order("A", 30), order("B", 26),
                        order("C", 18, "ALLOCATION_PENDING", "ALLOC-E107"),
                        order("D", 15, "ALLOCATION_PENDING", "ALLOC-E107")]]
    d = events.compare_before_after_change("CHG-2311")["data"]
    assert d["pattern"] == "consistent_with_change" and d["reason_code_compared"] == "ALLOC-E107"
    assert d["after"]["failed"] == ["C", "D"] and d["runbook"]["doc_key"] == "RB-CHG-006@v1"
    assert "2 of 2 orders failed with ALLOC-E107 (C, D)" in d["summary"] and "Before it: 2 orders, 0 failed (A, B)" in d["summary"]


def test_before_after_failures_before_the_change_mean_no_clear_pattern(rows, no_runbook):
    rows += [[CHANGE], [order("A", 30, "ALLOCATION_PENDING", "ALLOC-E107"), order("B", 26),
                        order("C", 18, "ALLOCATION_PENDING", "ALLOC-E107"),
                        order("D", 15, "ALLOCATION_PENDING", "ALLOC-E107")]]
    assert events.compare_before_after_change("CHG-2311")["data"]["pattern"] == "no_clear_pattern"


def test_before_after_needs_orders_before_the_change(rows, no_runbook):
    rows += [[CHANGE], [order("C", 18, "ALLOCATION_PENDING", "ALLOC-E107"),
                        order("D", 15, "ALLOCATION_PENDING", "ALLOC-E107")]]
    assert events.compare_before_after_change("CHG-2311")["data"]["pattern"] == "too_few_orders_before"


def test_a_network_wide_change_is_not_compared(rows, no_runbook):          # CHG-2307, the red herring
    rows += [[{**CHANGE, "change_id": "CHG-2307", "scope": "ALL"}]]
    assert events.compare_before_after_change("CHG-2307")["data"]["pattern"] == "not_applicable"


def test_recent_changes_checks_the_scope(rows):
    assert events.get_recent_changes("WH-BOM-01; DROP")["error_type"] == "invalid_argument"
    rows.append([])
    assert events.get_recent_changes("carrier:Blue Dart")["status"] == "ok"


# --- search_knowledge --------------------------------------------------------------------------

def test_search_knowledge_turns_documents_into_evidence(monkeypatch):
    from orchestrator.retrieval import search

    doc = {"doc_key": "PM-2025-052@v1", "doc_id": "PM-2025-052", "title": "t", "relevance": 0.4,
           "chunks": [{"section": "Summary", "text": "x"}]}
    monkeypatch.setattr(search, "search", lambda q: {"documents": [doc], "codes": [], "degraded": False,
                                                     "abstained": False})
    d = knowledge.search_knowledge("credit holds")["data"]["documents"][0]
    assert d["evidence_id"].startswith("EV-DOC-PM-2025-052@v1-") and d["use_as"] == "hint, not proof"


def test_search_knowledge_abstains_and_reports_failures(monkeypatch):
    from orchestrator.retrieval import search

    monkeypatch.setattr(search, "search", lambda q: {"documents": [], "codes": [], "degraded": False,
                                                     "abstained": True})
    assert knowledge.search_knowledge("capital of France")["status"] == "no_evidence"

    def broken(q):
        raise TimeoutError

    monkeypatch.setattr(search, "search", broken)
    assert knowledge.search_knowledge("anything")["error_type"] == "unavailable"
    assert knowledge.search_knowledge("   ")["error_type"] == "invalid_argument"
