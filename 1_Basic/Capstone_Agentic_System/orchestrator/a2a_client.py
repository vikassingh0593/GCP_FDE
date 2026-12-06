"""check_fulfilment: the orchestrator's tool that asks the Fulfilment Specialist over A2A.

The remote agent is wrapped as ONE tool (not a sub-agent the conversation is handed to), so:
- the orchestrator keeps control and combines the reply with its own evidence;
- the harness counts it like any tool (allowlist, budgets, trace);
- a timeout or a dead specialist becomes the standard "unavailable" result, never a guessed stock figure;
- the reply is checked against the contract on the Agent Card before it's used (and must be about
  the order asked for);
- the request carries this run's trusted context as A2A metadata, so the specialist's logs and trace
  carry the same correlation ID.

Uses the public a2a-sdk client. This file never imports the specialist's code: only its card URL.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime
from urllib.parse import urlparse

from common import config, inputs, results
from common.harness.context import from_metadata
from common.harness.logs import log_event

SOURCE = "a2a:fulfilment_specialist"
VERDICTS = {"yes", "no", "unknown", "not_applicable"}
REQUIRED = ("order_id", "verdict", "reason", "evidence_ids", "explanation")
UNAVAILABLE_HINT = ("Fulfilment check unavailable: state no stock number and no stock-based cause, FULFILABLE "
                    "unknown, and put 'run the fulfilment check again' under CHECK NEXT.")


def parse_reply(text: str | None, order_id: str) -> dict | None:
    """The specialist's JSON reply if it meets the contract and is about this order, else None."""
    if not text or not text.strip():
        return None
    try:
        reply = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(reply, dict) or any(k not in reply for k in REQUIRED):
        return None
    if reply["verdict"] not in VERDICTS or str(reply["order_id"]).upper() != order_id:
        return None
    if not isinstance(reply["evidence_ids"], list):
        return None
    return reply


def _snapshot_time(reply: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(reply.get("inventory_snapshot_at")).replace("Z", "+00:00"))
    except ValueError:
        return None


def _texts(response) -> list[str]:
    """Every text part in one A2A stream response (a task's artifacts, an artifact update, or a message)."""
    parts = []
    if response.HasField("task"):
        parts += [p for a in response.task.artifacts for p in a.parts]
    if response.HasField("artifact_update"):
        parts += list(response.artifact_update.artifact.parts)
    if response.HasField("message"):
        parts += list(response.message.parts)
    return [p.text for p in parts if p.text]


async def ask_specialist(payload: dict, metadata: dict, card_url: str, timeout: float) -> str:
    """Send one message to the specialist and return its reply text. Raises on any transport failure."""
    import httpx
    from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
    from a2a.types import Message, Part, Role, SendMessageRequest
    from google.protobuf.struct_pb2 import Struct

    parsed = urlparse(card_url)
    async with httpx.AsyncClient(timeout=timeout) as http:
        card = await A2ACardResolver(http, f"{parsed.scheme}://{parsed.netloc}", parsed.path).get_agent_card()
        client = ClientFactory(ClientConfig(streaming=False, httpx_client=http)).create(card)
        meta = Struct()
        meta.update(metadata)
        request = SendMessageRequest(
            message=Message(message_id=uuid.uuid4().hex, role=Role.ROLE_USER, parts=[Part(text=json.dumps(payload))]),
            metadata=meta)
        texts: list[str] = []
        async for response in client.send_message(request):
            texts += _texts(response)
        return texts[-1] if texts else ""


def summary(reply: dict, result: dict) -> str:
    """One line with every figure the answer must state, so the model copies rather than computes."""
    r = reply
    if r.get("on_hand") is None:
        return f"Verdict {r['verdict']} ({r['reason']}) for {r['order_id']}."
    holders = ", ".join(f"{h['order_id']} holds {h['quantity']}" for h in r.get("reservations") or [])
    elsewhere = ", ".join(f"{a['warehouse_id']} has {a['available']} available" for a in r.get("alternatives") or [])
    return (f"{r['warehouse_id']} / {r['sku']}: {r['on_hand']} on hand, {r['reserved']} reserved"
            f"{f' ({holders})' if holders else ''}, {r['available']} available; {r['ordered']} ordered. "
            f"Inventory snapshot {result.get('age_minutes')} minutes old ({result.get('freshness')}). "
            f"Verdict {r['verdict']} ({r['reason']}).{f' Elsewhere: {elsewhere}.' if elsewhere else ''}")


def make_check_fulfilment(card_url: str | None = None, timeout: float | None = None):
    """The tool, bound to one specialist endpoint (tests and evals point it at a dead one)."""
    card_url = card_url or config.FULFILMENT_AGENT_CARD_URL
    limit = float(timeout or config.FULFILMENT_TIMEOUT_SECONDS)

    async def check_fulfilment(order_id: str, tool_context) -> dict:
        """Ask the Fulfilment Specialist whether the order's ASSIGNED warehouse can fulfil it now.

        Returns verdict (yes / no / unknown / not_applicable), reason (enough_stock, true_shortage,
        reserved_stock, stale_inventory, no_inventory_record, ...), on hand / reserved / available with
        the inventory snapshot time and freshness, the orders holding reserved stock, re-route options
        and evidence IDs. Use it for orders that haven't shipped. If it returns an error, fulfilment
        is UNKNOWN: never guess stock.

        Args:
            order_id: the order ID, like ORD-78421.
        """
        order_id, problem = inputs.check_id("order_id", order_id)
        if problem:
            return results.error(SOURCE, "invalid_argument", problem)
        request = from_metadata(getattr(tool_context.run_config, "custom_metadata", None))
        correlation_id = request.correlation_id if request else None
        started = time.perf_counter()
        try:
            text = await asyncio.wait_for(
                ask_specialist({"task": "fulfilment_check", "order_id": order_id},
                               request.to_metadata() if request else {}, card_url, limit), timeout=limit)
            outcome = "ok"
        except asyncio.TimeoutError:
            text, outcome = None, "timeout"
        except Exception as exc:                        # connection refused, bad card, protocol error...
            text, outcome = None, f"unavailable ({type(exc).__name__})"
        latency_ms = round((time.perf_counter() - started) * 1000)

        reply = parse_reply(text, order_id) if outcome == "ok" else None
        if reply is None:
            outcome = "bad_reply" if outcome == "ok" else outcome
            log_event("orchestrator", "a2a_call", correlation_id=correlation_id, level="WARNING",
                      order_id=order_id, outcome=outcome, latency_ms=latency_ms)
            return results.error(SOURCE, "timeout" if outcome == "timeout" else "unavailable",
                                 f"{UNAVAILABLE_HINT} (reason: {outcome})")

        log_event("orchestrator", "a2a_call", correlation_id=correlation_id, order_id=order_id, outcome="ok",
                  verdict=reply["verdict"], reason=reply["reason"], latency_ms=latency_ms)
        # A stock verdict rests on the inventory snapshot: its freshness is decided here again, from the
        # snapshot time, by the orchestrator's own rule (no time -> stale).
        stock_verdict = reply["verdict"] in ("yes", "no") or reply["reason"] == "stale_inventory"
        out = results.ok("FUL", order_id, SOURCE, reply, feed="inventory" if stock_verdict else None,
                         source_time=_snapshot_time(reply) if stock_verdict else None)
        out["data"] = {**reply, "inventory_age_minutes": out["age_minutes"], "summary": summary(reply, out)}
        return out

    return check_fulfilment
