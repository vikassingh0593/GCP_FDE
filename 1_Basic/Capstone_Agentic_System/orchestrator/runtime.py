"""Runtime: runs one analyst turn through the Runner, with the trusted context and the request deadline.

Shared by the CLI now and the web app and eval runner later, so every caller starts runs the same
way. Sessions are in memory for step 5; step 7 swaps in the persistent session service.

    runtime = Runtime()
    session = await runtime.create_session(user_id)
    result  = await runtime.run_turn(user_id, session.id, "Why is ORD-78421 stuck?")
    while result.pending_confirmation:                 # escalate_case asked for the analyst's yes/no
        result = await runtime.confirm(user_id, session.id, result.pending_confirmation["id"], approved,
                                        parent_correlation_id=result.correlation_id)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable

from google.adk.agents.run_config import RunConfig, ToolThreadPoolConfig
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from common import config
from common.harness.context import RequestContext
from orchestrator import answer_guard
from orchestrator.order_exception_agent.agent import build_app

CONFIRMATION = "adk_request_confirmation"       # ADK's function call when a tool needs the analyst's yes/no
# Sync tools (BigQuery calls) run in this pool, not on the event loop. On the loop, a 20 s query would
# block everything: the request deadline (asyncio.wait_for) couldn't fire, and in the web app every other
# analyst's request would wait. Caveat: a thread can't be killed, so a timed-out query finishes in the
# background (bounded by its own 20 s limit) while the analyst already has the partial answer.
TOOL_THREADS = 4


@dataclass
class TurnResult:
    answer: str                                   # the final text (already checked by the answer guard)
    correlation_id: str
    trace: dict | None = None                     # harness.finished_trace(correlation_id)
    pending_confirmation: dict | None = None      # {"id", "tool", "args"} when escalate_case awaits a yes/no
    timed_out: bool = False
    events: list[Any] = field(default_factory=list)


class Runtime:

    def __init__(self):
        self.app, self.harness = build_app()
        self.sessions = InMemorySessionService()            # step 7: the persistent session service
        self.runner = Runner(app=self.app, session_service=self.sessions)

    async def create_session(self, user_id: str):
        return await self.sessions.create_session(app_name=self.app.name, user_id=user_id)

    async def run_turn(self, user_id: str, session_id: str, question: str, *,
                       parent_correlation_id: str | None = None, on_event: Callable | None = None) -> TurnResult:
        """One analyst message, end to end."""
        message = types.Content(role="user", parts=[types.Part(text=question)])
        return await self._run(user_id, session_id, message, parent_correlation_id, on_event)

    async def confirm(self, user_id: str, session_id: str, confirmation_id: str, approved: bool, *,
                      parent_correlation_id: str, on_event: Callable | None = None) -> TurnResult:
        """The analyst's yes/no to a pending escalation: a new request whose parent is the run that asked."""
        message = types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
            id=confirmation_id, name=CONFIRMATION, response={"confirmed": approved}))])
        return await self._run(user_id, session_id, message, parent_correlation_id, on_event)

    async def _run(self, user_id, session_id, message, parent_correlation_id, on_event) -> TurnResult:
        ctx = RequestContext.create(user_id, session_id=session_id, parent_correlation_id=parent_correlation_id)
        events: list = []

        async def consume():
            async for event in self.runner.run_async(user_id=user_id, session_id=session_id, new_message=message,
                                                     run_config=RunConfig(
                                                         custom_metadata=ctx.to_metadata(),
                                                         tool_thread_pool_config=ToolThreadPoolConfig(
                                                             max_workers=TOOL_THREADS))):
                events.append(event)
                if on_event:
                    on_event(event)

        timed_out = False
        try:
            await asyncio.wait_for(consume(), timeout=config.REQUEST_DEADLINE_SECONDS)
        except asyncio.TimeoutError:
            # The caller's hard cap: a call that hangs past the harness's own checks ends here.
            timed_out = True
            self.harness.abandon(ctx.correlation_id)

        pending = _pending_confirmation(events)
        answer = _final_text(events)
        if timed_out:
            answer = ("OUTCOME: partial\nCAUSE: none\nFULFILABLE: unknown\nANSWER: The request took longer than "
                      f"{config.REQUEST_DEADLINE_SECONDS} s and was stopped; only partial evidence was gathered. "
                      f"Correlation ID {ctx.correlation_id}.")
        elif answer and not pending and answer_guard.parse_header(answer)["outcome"] is None:
            # No model call wrote this text (e.g. a harness stop message): still give it a checked header.
            answer = answer_guard.check(answer, self.harness.results_of(ctx.correlation_id), stopped=True)[0]
        return TurnResult(answer=answer, correlation_id=ctx.correlation_id,
                          trace=self.harness.finished_trace(ctx.correlation_id), pending_confirmation=pending,
                          timed_out=timed_out, events=events)


def _final_text(events: list) -> str:
    """The last complete model text of the turn."""
    for event in reversed(events):
        if getattr(event, "partial", False) or not event.content:
            continue
        text = answer_guard.answer_text(event.content)
        if text.strip():
            return text.strip()
    return ""


def _pending_confirmation(events: list) -> dict | None:
    """The escalation draft waiting for the analyst, if the turn ended on one."""
    for event in reversed(events):
        for call in event.get_function_calls() or []:
            if call.name == CONFIRMATION:
                original = (call.args or {}).get("originalFunctionCall") or {}
                return {"id": call.id, "tool": original.get("name"), "args": original.get("args") or {}}
    return None
