"""common/harness: the plugin inside a real ADK Runner, with a scripted stand-in model (no cloud).

The stand-in model replays a fixed list of responses (a tool call, or the answer text), so each
test drives the real ADK loop and checks what the harness counted, blocked and wrote.
"""

from __future__ import annotations

import asyncio
import json
from typing import AsyncGenerator

import pytest
from google.adk.agents import LlmAgent
from google.adk.agents.run_config import RunConfig
from google.adk.apps import App
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from common import config, results
from common.harness import logs
from common.harness.context import RequestContext
from common.harness.plugin import STOP_PREFIX, HarnessPlugin, cited_evidence_ids
from common.harness.policy import ExecutionPolicy
from common.harness.trace import InvocationTrace


# --- the stand-in model and tools ---------------------------------------------------------------

class ScriptedLlm(BaseLlm):
    """Replays the script: a dict is a tool call {"name", "args"}, a str is the final answer."""

    script: list = []
    calls: int = 0

    async def generate_content_async(self, llm_request, stream: bool = False) -> AsyncGenerator[LlmResponse, None]:
        step = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if isinstance(step, dict):
            part = types.Part(function_call=types.FunctionCall(name=step["name"], args=step.get("args", {})))
        else:
            part = types.Part(text=step)
        yield LlmResponse(content=types.Content(role="model", parts=[part]),
                          usage_metadata=types.GenerateContentResponseUsageMetadata(
                              prompt_token_count=100, candidates_token_count=10))


def get_order(order_id: str) -> dict:
    """Look up one order."""
    return results.ok("ORD", order_id, "test", {"order_id": order_id, "status": "ALLOCATION_PENDING"})


def broken_tool(order_id: str) -> dict:
    """Always fails."""
    return results.error("test", "unavailable", "down")


def crashing_tool(order_id: str) -> dict:
    """Raises instead of returning a result."""
    raise TimeoutError("slow")


def secret_tool(order_id: str) -> dict:
    """Registered on the agent, but not on the harness allowlist."""
    return {"status": "ok", "data": "should never run"}


TOOLS = [get_order, broken_tool, crashing_tool, secret_tool]
ALLOWED = {"get_order", "broken_tool", "crashing_tool"}


def policy(**overrides) -> ExecutionPolicy:
    values = dict(max_model_calls=8, max_tool_calls=10, max_same_tool_calls=3, max_failures=2,
                  max_elapsed_seconds=90.0)
    return ExecutionPolicy(**{**values, **overrides})


@pytest.fixture(autouse=True)
def output_in_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "TRACES_DIR", tmp_path / "traces")
    return tmp_path


def run(script: list, *, pol: ExecutionPolicy | None = None, with_context: bool = True):
    """One analyst message through a real Runner. Returns (final text, trace row or None, plugin)."""
    plugin = HarnessPlugin("test", ALLOWED, pol or policy())
    agent = LlmAgent(name="agent", model=ScriptedLlm(model="scripted", script=script), tools=TOOLS,
                     instruction="Investigate.")
    runner = Runner(app=App(name="harness_test", root_agent=agent, plugins=[plugin]),
                    session_service=InMemorySessionService())
    ctx = RequestContext.create("analyst-test")

    async def go():
        session = await runner.session_service.create_session(app_name="harness_test", user_id="u")
        texts = []
        async for event in runner.run_async(
                user_id="u", session_id=session.id,
                new_message=types.Content(role="user", parts=[types.Part(text="Why is ORD-78421 late?")]),
                run_config=RunConfig(custom_metadata=ctx.to_metadata() if with_context else None)):
            if event.content and event.content.parts:
                texts += [p.text for p in event.content.parts if getattr(p, "text", None)]
        return texts[-1] if texts else ""

    text = asyncio.run(go())
    return text, plugin.finished_trace(ctx.correlation_id), plugin


# --- trace pieces -------------------------------------------------------------------------------

def test_fingerprint_ignores_argument_order():
    a = InvocationTrace.fingerprint("t", {"a": 1, "b": 2})
    assert a == InvocationTrace.fingerprint("t", {"b": 2, "a": 1}) != InvocationTrace.fingerprint("t", {"a": 2})


def test_first_stop_reason_wins_and_soft_can_become_hard():
    t = InvocationTrace("s", "i", RequestContext.create("u"), policy())
    t.stop("TOOL_BUDGET_EXCEEDED", "x")
    assert t.tools_blocked and not t.hard_stop
    t.stop("INVOCATION_TIME_BUDGET_EXCEEDED", "y", hard=True)
    assert t.termination_reason == "TOOL_BUDGET_EXCEEDED" and t.hard_stop


def test_logs_are_masked_json_lines(output_in_tmp):
    logs.log_event("svc", "demo", correlation_id="corr-1", customer_phone="+91 98765 43210", note="ok")
    row = json.loads((output_in_tmp / "logs" / "svc.jsonl").read_text().splitlines()[0])
    assert row["customer_phone"] == "[masked]" and row["correlation_id"] == "corr-1"


def test_cited_evidence_ids_finds_each_once():
    text = "See EV-ORD-ORD-78421-a1b2c3 and EV-ORD-ORD-78421-a1b2c3, EV-DOC-RB-PAY-004@v1-0f0f0f."
    assert cited_evidence_ids(text) == ["EV-ORD-ORD-78421-a1b2c3", "EV-DOC-RB-PAY-004@v1-0f0f0f"]


# --- the plugin in a real Runner ----------------------------------------------------------------

def test_a_normal_run_is_traced_and_its_citation_checked(output_in_tmp):
    _, probe, _ = run([{"name": "get_order", "args": {"order_id": "ORD-78421"}}, "done"])
    real_id = probe["evidence_ids"][0]
    text, row, _ = run([{"name": "get_order", "args": {"order_id": "ORD-78421"}},
                        f"Stuck in allocation [{real_id}]. Also EV-ORD-ORD-00000-ffffff."])
    assert row["termination"] == "NORMAL" and row["model_calls"] == 2 and row["tool_calls"] == 1
    assert row["tokens"] == {"in": 200, "out": 20}
    assert row["invalid_citations"] == ["EV-ORD-ORD-00000-ffffff"]          # invented: never returned
    assert (output_in_tmp / "traces" / "test.jsonl").exists()


def test_no_context_is_refused_before_any_model_call():
    text, row, plugin = run(["should not run"], with_context=False)
    assert text.startswith(STOP_PREFIX) and row is None
    assert plugin.active == {}


def test_a_tool_off_the_allowlist_never_runs():
    _, row, _ = run([{"name": "secret_tool", "args": {"order_id": "ORD-1"}}, "answer"])
    assert row["tools"][0]["outcome"] == "refused:not_allowlisted" and row["tool_calls"] == 0


def test_a_repeated_call_soft_stops_and_the_closing_call_answers():
    call = {"name": "get_order", "args": {"order_id": "ORD-78421"}}
    text, row, _ = run([call, call, call, call, "final answer from what I have"])
    assert row["termination"] == "REPEATED_CALL_PATTERN" and row["tool_calls"] == 3
    assert row["closing_call_used"] and not row["hard_stop"]
    assert text == "final answer from what I have"


def test_a_closing_call_that_asks_for_tools_becomes_a_hard_stop():
    call = {"name": "get_order", "args": {"order_id": "ORD-78421"}}
    text, row, _ = run([call] * 10)
    assert row["hard_stop"] and text.startswith(STOP_PREFIX)


def test_the_last_model_call_is_kept_for_the_answer():
    # Budget 3: call 1 runs a tool; call 2's tool is blocked (the next call is the last one);
    # call 3 is the closing call and answers.
    calls = [{"name": "get_order", "args": {"order_id": f"ORD-7842{i}"}} for i in range(2)]
    text, row, _ = run(calls + ["answer"], pol=policy(max_model_calls=3))
    assert row["termination"] == "MODEL_BUDGET_EXCEEDED" and row["model_calls"] == 3
    assert row["tool_calls"] == 1 and row["tools"][1]["outcome"] == "blocked:MODEL_BUDGET_EXCEEDED"
    assert text == "answer" and not row["hard_stop"]


def test_failures_and_raw_exceptions_count_and_stop():
    calls = [{"name": "broken_tool", "args": {"order_id": "ORD-1"}},
             {"name": "crashing_tool", "args": {"order_id": "ORD-2"}},
             {"name": "broken_tool", "args": {"order_id": "ORD-3"}},
             {"name": "get_order", "args": {"order_id": "ORD-4"}}, "answer"]
    text, row, _ = run(calls, pol=policy(max_failures=2))
    assert row["failures"] == 3 and row["termination"] == "FAILURE_BUDGET_EXCEEDED"
    assert [t["outcome"] for t in row["tools"]][:3] == ["error", "exception", "error"]
    assert row["tools"][3]["outcome"].startswith("blocked:")
