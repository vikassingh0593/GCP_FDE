"""Step 6 offline: the specialist's reply decided by code, the orchestrator's contract check, and a real
A2A round-trip (card, request, reply, correlation ID) against a local server with stand-in lookups.
No cloud: lookups and the explanation call are replaced."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from common import config, results
from common.harness.context import RequestContext
from fulfilment_specialist.fulfilment_agent import agent as specialist
from fulfilment_specialist.fulfilment_agent.reply import build_reply
from orchestrator import a2a_client

LINE = results.ok("OL", "ORD-78421", "t", {"order_id": "ORD-78421", "sku": "SKU-74512", "quantity": 40,
                                            "warehouse_id": "WH-BLR-01", "status": "ALLOCATION_PENDING",
                                            "status_reason_code": "ALLOC-E101", "already_shipped": False})


def inventory(on_hand, reserved, fresh=True, **over):
    available = on_hand - reserved
    can = None if not fresh else available >= 40
    short = None if can in (True, None) else ("true_shortage" if on_hand < 40 else "reserved_stock")
    snapshot = datetime.now(timezone.utc) - timedelta(minutes=10)
    res = results.ok("INV", "WH-BLR-01/SKU-74512", "t", {
        "warehouse_id": "WH-BLR-01", "sku": "SKU-74512", "required_quantity": 40, "on_hand": on_hand,
        "reserved": reserved, "available": available, "can_fulfil": can, "shortfall_reason": short, **over}, feed="inventory", source_time=snapshot)
    res["freshness"] = "fresh" if fresh else "stale"
    return res


# --- the reply is decided by code -----------------------------------------------------------------

def test_true_shortage():
    reply, _ = build_reply("ORD-78421", {"get_order_line": LINE, "check_inventory": inventory(7, 0)})
    assert (reply["verdict"], reply["reason"], reply["available"]) == ("no", "true_shortage", 7)
    assert reply["evidence_ids"] == [LINE["evidence_id"], inventory(7, 0)["evidence_id"]]


def test_reserved_stock_and_enough_stock():
    assert build_reply("ORD-78421", {"get_order_line": LINE, "check_inventory": inventory(50, 45)})[0]["reason"] \
        == "reserved_stock"
    assert build_reply("ORD-78421", {"get_order_line": LINE, "check_inventory": inventory(60, 10)})[0]["verdict"] \
        == "yes"


def test_a_stale_snapshot_is_never_a_yes_or_no():
    reply, notes = build_reply("ORD-78421", {"get_order_line": LINE, "check_inventory": inventory(60, 0, fresh=False)})
    assert (reply["verdict"], reply["reason"]) == ("unknown", "stale_inventory") and notes


def test_inventory_for_another_warehouse_is_not_used():
    reply, _ = build_reply("ORD-78421", {"get_order_line": LINE,
                                         "check_inventory": inventory(60, 0, warehouse_id="WH-DEL-01")})
    assert (reply["verdict"], reply["reason"]) == ("unknown", "data_unavailable")


def test_no_record_is_not_zero_and_shipped_is_not_applicable():
    missing = results.not_found("INV", "x", "t", "no record")
    assert build_reply("ORD-78421", {"get_order_line": LINE, "check_inventory": missing})[0]["reason"] \
        == "no_inventory_record"
    shipped = {**LINE, "data": {**LINE["data"], "already_shipped": True}}
    assert build_reply("ORD-78421", {"get_order_line": shipped})[0]["verdict"] == "not_applicable"


# --- the orchestrator checks the contract -----------------------------------------------------------

GOOD = {"order_id": "ORD-78421", "verdict": "no", "reason": "true_shortage", "evidence_ids": [], "explanation": "x"}


@pytest.mark.parametrize("text, ok", [
    (json.dumps(GOOD), True),
    (json.dumps({**GOOD, "order_id": "ORD-11111"}), False),          # a reply about another order
    (json.dumps({**GOOD, "verdict": "probably"}), False),
    (json.dumps({k: v for k, v in GOOD.items() if k != "evidence_ids"}), False),
    ("not json", False), ("", False), (None, False),
])
def test_parse_reply_enforces_the_contract(text, ok):
    assert (a2a_client.parse_reply(text, "ORD-78421") is not None) is ok


def test_an_unreachable_specialist_is_unavailable_never_a_guess():
    tool = a2a_client.make_check_fulfilment(card_url="http://127.0.0.1:9/.well-known/agent-card.json", timeout=3)
    ctx = SimpleNamespace(run_config=SimpleNamespace(custom_metadata=RequestContext.create("u").to_metadata()))
    r = asyncio.run(tool("ORD-78421", ctx))
    assert r["status"] == "error" and r["error_type"] == "unavailable" and r["data"] is None


# --- a real A2A round-trip ---------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(monkeypatch, tmp_path):
    import uvicorn

    port = free_port()
    monkeypatch.setattr(config, "FULFILMENT_AGENT_PORT", port)
    monkeypatch.setattr(config, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "TRACES_DIR", tmp_path / "traces")
    monkeypatch.setattr(specialist.lookups, "get_order_line", lambda order_id: LINE)
    monkeypatch.setattr(specialist.lookups, "check_inventory", lambda **k: inventory(7, 0))
    monkeypatch.setattr(specialist.lookups, "find_reservations",
                        lambda **k: results.ok("RES", "k", "t", {"warehouse_id": "WH-BLR-01", "sku": "SKU-74512",
                                                                 "holding_orders": [], "total_held": 0}))
    monkeypatch.setattr(specialist.lookups, "find_stock_elsewhere",
                        lambda **k: results.ok("ALT", "k", "t", {"sku": "SKU-74512", "required_quantity": 40,
                                                                 "options": [{"warehouse_id": "WH-DEL-01",
                                                                              "available": 55}]}))

    async def no_model(reply, trace):
        return "stand-in explanation"

    monkeypatch.setattr(specialist, "explain", no_model)
    srv = uvicorn.Server(uvicorn.Config(specialist.build_a2a_app(), host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/.well-known/agent-card.json", tmp_path
    srv.should_exit = True
    thread.join(timeout=5)


def test_round_trip_over_a2a_carries_the_correlation_id(server):
    card_url, tmp = server
    tool = a2a_client.make_check_fulfilment(card_url=card_url, timeout=10)
    request = RequestContext.create("analyst-test")
    ctx = SimpleNamespace(run_config=SimpleNamespace(custom_metadata=request.to_metadata()))
    r = asyncio.run(tool("ORD-78421", ctx))
    assert r["status"] == "ok" and r["data"]["verdict"] == "no" and r["data"]["reason"] == "true_shortage"
    assert r["data"]["alternatives"] == [{"warehouse_id": "WH-DEL-01", "available": 55}]
    assert "7 on hand, 0 reserved, 7 available; 40 ordered" in r["data"]["summary"]
    assert "WH-DEL-01 has 55 available" in r["data"]["summary"] and "snapshot 10 minutes old (fresh)" in r["data"]["summary"]
    row = json.loads((tmp / "traces" / "fulfilment_specialist.jsonl").read_text().splitlines()[-1])
    assert row["correlation_id"] == request.correlation_id                     # same ID on both sides
    assert row["tool_calls"] == 4 and row["termination"] == "NORMAL"


def test_a_request_without_context_is_refused_by_the_specialist(server):
    card_url, _ = server
    text = asyncio.run(a2a_client.ask_specialist({"task": "fulfilment_check", "order_id": "ORD-78421"}, {},
                                                 card_url, 10))
    assert "HARNESS_STOP" in text and a2a_client.parse_reply(text, "ORD-78421") is None
