"""The reply contract, and the code that decides it from the lookups.

The orchestrator treats this reply as checked evidence, so every decision field (verdict, reason,
numbers, snapshot time, evidence IDs) is set here by code from the specialist's own lookups, never
by a model. The orchestrator never imports this file: it checks the same fields in the JSON it gets
(orchestrator/a2a_client.py), and the Agent Card names them.

    verdict   yes | no | unknown | not_applicable      can the ASSIGNED warehouse fulfil it now?
    reason    enough_stock | true_shortage | reserved_stock | stale_inventory | no_inventory_record |
              order_not_found | already_shipped | data_unavailable
"""

from __future__ import annotations

from typing import Any

VERDICTS = ("yes", "no", "unknown", "not_applicable")
REASONS = ("enough_stock", "true_shortage", "reserved_stock", "stale_inventory", "no_inventory_record",
           "order_not_found", "already_shipped", "data_unavailable")


def _ok(result: dict | None) -> bool:
    return isinstance(result, dict) and result.get("status") == "ok"


def build_reply(order_id: str, found: dict[str, dict]) -> tuple[dict, list[str]]:
    """(the reply's decision fields, check_next items) from this request's lookup results.

    If the lookups don't fit together (inventory for another warehouse, SKU or quantity than the
    order line), the verdict is unknown / data_unavailable, never a guess.
    """
    line, inv = found.get("get_order_line"), found.get("check_inventory")
    res, alt = found.get("find_reservations"), found.get("find_stock_elsewhere")
    reply: dict[str, Any] = {"order_id": order_id, "warehouse_id": None, "sku": None, "ordered": None,
                             "on_hand": None, "reserved": None, "available": None, "inventory_freshness": None,
                             "inventory_snapshot_at": None, "reservations": [], "alternatives": [],
                             "evidence_ids": []}
    notes: list[str] = []

    def done(verdict: str, reason: str) -> tuple[dict, list[str]]:
        reply["verdict"], reply["reason"] = verdict, reason
        return reply, notes

    if not isinstance(line, dict) or line.get("status") == "error":
        notes.append("run the fulfilment check again: the order line could not be read")
        return done("unknown", "data_unavailable")
    if line.get("evidence_id"):
        reply["evidence_ids"].append(line["evidence_id"])
    if line["status"] == "not_found":
        return done("unknown", "order_not_found")
    o = line["data"]
    reply.update(warehouse_id=o["warehouse_id"], sku=o["sku"], ordered=o["quantity"])
    if o["already_shipped"]:
        return done("not_applicable", "already_shipped")

    if not isinstance(inv, dict) or inv.get("status") == "error":
        notes.append(f"run the inventory check for {o['warehouse_id']} / {o['sku']} again")
        return done("unknown", "data_unavailable")
    if inv.get("evidence_id"):
        reply["evidence_ids"].append(inv["evidence_id"])
    if inv["status"] == "not_found":
        notes.append(f"ask Inventory Control whether {o['warehouse_id']} stocks {o['sku']} at all")
        return done("unknown", "no_inventory_record")
    d = inv["data"]
    if (d["warehouse_id"], d["sku"], d["required_quantity"]) != (o["warehouse_id"], o["sku"], o["quantity"]):
        notes.append("the inventory check did not match the order line; run the fulfilment check again")
        return done("unknown", "data_unavailable")
    reply.update(on_hand=d["on_hand"], reserved=d["reserved"], available=d["available"],
                 inventory_freshness=inv.get("freshness"), inventory_snapshot_at=inv.get("source_time"))

    if _ok(res) and (res["data"]["warehouse_id"], res["data"]["sku"]) == (o["warehouse_id"], o["sku"]):
        reply["reservations"] = res["data"]["holding_orders"]
        reply["evidence_ids"].append(res["evidence_id"])
    if _ok(alt) and alt["data"]["sku"] == o["sku"] and alt["data"]["required_quantity"] == o["quantity"]:
        reply["alternatives"] = alt["data"]["options"]
        reply["evidence_ids"].append(alt["evidence_id"])

    if inv.get("freshness") != "fresh" or d["can_fulfil"] is None:
        notes.append(f"refresh the {o['warehouse_id']} / {o['sku']} inventory snapshot with Inventory Control")
        return done("unknown", "stale_inventory")
    if d["can_fulfil"]:
        return done("yes", "enough_stock")
    return done("no", d["shortfall_reason"])


def fallback_explanation(reply: dict) -> str:
    """Facts-only text, used when the model call fails or times out (the check itself still stands)."""
    r = reply
    if r["reason"] in ("enough_stock", "true_shortage", "reserved_stock"):
        return (f"{r['warehouse_id']} has {r['on_hand']} on hand, {r['reserved']} reserved and {r['available']} "
                f"available of {r['sku']}; the order needs {r['ordered']}. Verdict {r['verdict']} ({r['reason']}).")
    return f"Verdict {r['verdict']} ({r['reason']})."
