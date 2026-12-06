"""The Fulfilment Specialist: answers one question over A2A: can the order's ASSIGNED warehouse fulfil it now?

Design decision (review finding, step 6: "is it still an agent?"). In the first build the
specialist's model chose among 4 lookups that always run in the same order, then code overwrote
every field it wrote. That cost 4-7 model calls (p50 9.6 s, about 10k tokens) for nothing the model
decided. Here:
    - code runs the lookups (order line -> inventory -> reservations -> stock elsewhere);
    - code decides every field of the reply (reply.build_reply);
    - ONE model call writes the two-sentence explanation from the decided reply. That wording is the
      only thing the model owns. If it fails or times out, a facts-only sentence is used instead:
      the check itself never depends on the model.
It is still an ADK agent behind A2A: a custom BaseAgent, served by ADK's A2A server with its own
harness on the Runner (trusted context from the A2A metadata, a trace row per check, masked logs).

Reply: one JSON object (see reply.py). Read-only: nothing here reserves, releases or moves stock.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, AsyncGenerator

from google.adk.agents import BaseAgent
from google.adk.apps import App
from google.adk.events import Event
from google.genai import types

from common import config
from common.harness.logs import log_event
from common.harness.plugin import HarnessPlugin
from common.harness.trace import InvocationTrace
from common.results import collect_evidence_ids
from fulfilment_specialist.fulfilment_agent.reply import build_reply, fallback_explanation
from fulfilment_specialist.tools import lookups

SERVICE = "fulfilment_specialist"
DESCRIPTION = ("Fulfilment Specialist: can an order's ASSIGNED warehouse fulfil it now? Send "
               '{"task": "fulfilment_check", "order_id": "ORD-78421"}. Replies with one JSON object: order_id, '
               "verdict (yes | no | unknown | not_applicable), reason, warehouse_id, sku, ordered, on_hand, reserved, "
               "available, inventory_freshness, inventory_snapshot_at, reservations, alternatives, evidence_ids, "
               "explanation, check_next. Read-only.")
ORDER_ID = re.compile(r"\bORD-\d{5}\b", re.I)
EXPLAIN_TIMEOUT_SECONDS = 15
EXPLAIN_PROMPT = """Write two sentences for a retail operations analyst explaining this fulfilment check.
Use only the facts in the JSON. No advice to move, release or reserve stock. No IDs. No numbers that
are not in the JSON. If inventory_freshness is stale, say the numbers are not current.

{reply}"""


def _order_id(ctx) -> str:
    """The order ID from the A2A request: {"task": "fulfilment_check", "order_id": ...}, or plain text."""
    text = " ".join(p.text for p in (ctx.user_content.parts if ctx.user_content else []) or []
                    if getattr(p, "text", None))
    try:
        value = str(json.loads(text).get("order_id") or "")
    except (ValueError, AttributeError):
        value = text
    match = ORDER_ID.search(value)
    return match.group(0).upper() if match else value.strip()[:40]


def _record(trace: InvocationTrace | None, name: str, args: dict, result: dict) -> None:
    """Put a lookup into the harness trace, as the plugin does for an ADK tool call."""
    if trace is None:
        return
    trace.tool_calls += 1
    ids = collect_evidence_ids(result)
    trace.evidence_ids.extend(i for i in ids if i not in trace.evidence_ids)
    trace.tools.append({"tool": name, "args": args, "outcome": result.get("status"), "evidence_ids": ids,
                        "freshness": result.get("freshness")})
    trace.add_event("TOOL_COMPLETED", tool=name, status=result.get("status"))
    if result.get("status") == "error":
        trace.record_failure(name, result.get("error_type") or "unknown")


async def run_lookups(order_id: str, trace: InvocationTrace | None) -> dict[str, dict]:
    """The fixed lookup sequence. Each BigQuery call runs in a worker thread, so one slow query never
    blocks the A2A server's event loop (and with it every other request and the Agent Card)."""
    found: dict[str, dict] = {}

    async def call(name: str, fn, **args):
        result = await asyncio.to_thread(fn, **args)
        found[name] = result
        _record(trace, name, args, result)
        return result

    line = await call("get_order_line", lookups.get_order_line, order_id=order_id)
    if line.get("status") != "ok" or line["data"]["already_shipped"]:
        return found
    o = line["data"]
    inv = await call("check_inventory", lookups.check_inventory, warehouse_id=o["warehouse_id"], sku=o["sku"],
                     required_quantity=o["quantity"])
    if inv.get("status") != "ok":
        return found
    if inv["data"]["can_fulfil"] is False:
        # Why it falls short and where else it could come from: two reads, run together.
        await asyncio.gather(
            call("find_reservations", lookups.find_reservations, warehouse_id=o["warehouse_id"], sku=o["sku"],
                 exclude_order_id=order_id),
            call("find_stock_elsewhere", lookups.find_stock_elsewhere, sku=o["sku"],
                 required_quantity=o["quantity"], exclude_warehouse_id=o["warehouse_id"]))
    return found


async def explain(reply: dict, trace: InvocationTrace | None) -> str:
    """The one model call: wording only. Counted in the trace by hand (it isn't an ADK model call)."""
    from common.clients import genai_client

    try:
        response = await asyncio.wait_for(genai_client(config.VERTEX_LOCATION).aio.models.generate_content(
            model=config.SPECIALIST_MODEL,
            contents=EXPLAIN_PROMPT.format(reply=json.dumps(reply, default=str)),
            config=types.GenerateContentConfig(
                temperature=0, max_output_tokens=200,
                http_options=types.HttpOptions(timeout=EXPLAIN_TIMEOUT_SECONDS * 1000))),
            timeout=EXPLAIN_TIMEOUT_SECONDS + 2)
        text = (response.text or "").strip()
        if trace is not None:
            trace.model_calls += 1
            usage = response.usage_metadata
            trace.add_tokens(getattr(usage, "prompt_token_count", None), getattr(usage, "candidates_token_count", None))
            trace.add_event("EXPLANATION_WRITTEN")
        return text or fallback_explanation(reply)
    except Exception as exc:                    # the check stands without the wording
        if trace is not None:
            trace.add_event("EXPLANATION_FALLBACK", error_type=type(exc).__name__)
        return fallback_explanation(reply)


class FulfilmentAgent(BaseAgent):
    """Custom ADK agent: lookups and decision in code, one model call for the wording."""

    harness: Any = None

    async def _run_async_impl(self, ctx) -> AsyncGenerator[Event, None]:
        trace = self.harness.trace_for(ctx.invocation_id) if self.harness else None
        order_id = _order_id(ctx)
        found = await run_lookups(order_id, trace)
        reply, notes = build_reply(order_id, found)
        reply["explanation"] = await explain(reply, trace)
        reply["check_next"] = notes
        log_event(SERVICE, "fulfilment_check", correlation_id=trace.request.correlation_id if trace else None,
                  order_id=order_id, verdict=reply["verdict"], reason=reply["reason"])
        yield Event(invocation_id=ctx.invocation_id, author=self.name, branch=ctx.branch,
                    content=types.Content(role="model", parts=[types.Part(text=json.dumps(reply, default=str))]))


def build_app() -> tuple[App, HarnessPlugin]:
    # No ADK tools (the lookups are code), so the allowlist is empty: any tool call would be refused.
    harness = HarnessPlugin(SERVICE, allowed_tools=set(), track_session_evidence=False,
                            build={"app_version": config.APP_VERSION, "model": config.SPECIALIST_MODEL})
    agent = FulfilmentAgent(name=SERVICE, description=DESCRIPTION, harness=harness)
    return App(name=SERVICE, root_agent=agent, plugins=[harness]), harness


def agent_card():
    """The Agent Card, built by hand with the public a2a-sdk types: ONE business skill.

    ADK's automatic card would list internals; and the first build's card used ADK's private
    _compat module (review finding). Visible: name, description (the reply fields), endpoint, the one
    skill. Not visible: lookups, data sources, model.
    """
    from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill

    url = f"http://{config.FULFILMENT_AGENT_HOST}:{config.FULFILMENT_AGENT_PORT}/"
    return AgentCard(
        name=SERVICE, description=DESCRIPTION, version=config.APP_VERSION,
        supported_interfaces=[AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")],
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text/plain"], default_output_modes=["application/json"],
        skills=[AgentSkill(id="fulfilment_check", name="Fulfilment check",
                           description="Can the order's assigned warehouse fulfil it now? Read-only.",
                           tags=["fulfilment", "inventory", "read-only"],
                           examples=['{"task": "fulfilment_check", "order_id": "ORD-78421"}'])])


def build_a2a_app():
    """The Starlette app served by fulfilment_specialist/server.py: ADK's A2A server around our Runner
    (so the harness plugin runs on every request)."""
    from google.adk.a2a.utils.agent_to_a2a import to_a2a
    from google.adk.artifacts import InMemoryArtifactService
    from google.adk.memory import InMemoryMemoryService
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService

    app, _ = build_app()
    runner = Runner(app=app, session_service=InMemorySessionService(), artifact_service=InMemoryArtifactService(),
                    memory_service=InMemoryMemoryService())
    return to_a2a(app.root_agent, host=config.FULFILMENT_AGENT_HOST, port=config.FULFILMENT_AGENT_PORT,
                  agent_card=agent_card(), runner=runner)
