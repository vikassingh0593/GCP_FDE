"""Runtime: runs one analyst turn through the Runner, with the trusted context and the request deadline.

One Runtime per process (the CLI, the web app, the eval runner): the Runner, the session service and
the harness live as long as the process. For every analyst message it:
  1. refuses a second message on a session that is still answering (two tabs, a double submit);
  2. creates the trusted RequestContext (new correlation ID, the analyst's pseudonymous ID, the session);
  3. runs one invocation under the request deadline, sync tools in a thread pool;
  4. collects the answer (already checked by the answer guard), any pending escalation draft and the
     harness trace, and turns the trace into warnings for the analyst;
  5. saves those warnings WITH the answer in the session (a notes event), so a reopened session shows
     them too (review: reloads dropped them), and saves a deadline answer the same way (review: a
     turn stopped by the deadline showed no reply after reload).

    runtime = Runtime()
    session = await runtime.create_session(user_id)
    result  = await runtime.run_turn(user_id, session.id, "Why is ORD-78421 stuck?")
    while result.pending_confirmation:                 # escalate_case asked for the analyst's yes/no
        result = await runtime.confirm(user_id, session.id, result.pending_confirmation["id"], approved)
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from google.adk.agents.run_config import RunConfig, ToolThreadPoolConfig
from google.adk.events import Event, EventActions
from google.adk.runners import Runner
from google.genai import types

from common import config
from common.harness.context import RequestContext
from common.harness.logs import log_event
from common.masking import mask_text
from orchestrator import answer_guard, sessions
from orchestrator.order_exception_agent.agent import build_app

CONFIRMATION = "adk_request_confirmation"       # ADK's function call when a tool needs the analyst's yes/no
NOTES_KEY = "turn"                               # custom_metadata key of the event that carries a turn's warnings
TITLE_KEY = "title"                             # session state: the first question, for the session list
# Sync tools (BigQuery calls) run in this pool, not on the event loop. On the loop, a 20 s query would
# block everything: the request deadline (asyncio.wait_for) couldn't fire, and in the web app every other
# analyst's request would wait. Caveat: a thread can't be killed, so a timed-out query finishes in the
# background (bounded by its own 20 s limit) while the analyst already has the partial answer.
TOOL_THREADS = 4


class SessionBusy(Exception):
    """A second message arrived while this session is still answering the first."""


@dataclass
class TurnResult:
    answer: str                                   # the final text (already checked by the answer guard)
    correlation_id: str
    header: dict = field(default_factory=dict)
    trace: dict | None = None                     # harness.finished_trace(correlation_id)
    pending_confirmation: dict | None = None      # {"id", "tool", "args"} when escalate_case awaits a yes/no
    warnings: list[str] = field(default_factory=list)
    timed_out: bool = False
    events: list[Any] = field(default_factory=list)

    def to_dict(self) -> dict:
        out = asdict(self)
        out.pop("events")
        return out


def warnings_for(trace: dict | None, timed_out: bool) -> list[str]:
    """What the analyst must know about how this answer was produced, from the harness trace."""
    out: list[str] = []
    if timed_out:
        out.append(f"Stopped at the {config.REQUEST_DEADLINE_SECONDS} s request deadline: nothing was concluded.")
    if not trace:
        return out
    if trace.get("termination") not in (None, "NORMAL") and not timed_out:
        out.append(f"The investigation was stopped early ({trace['termination']}): the answer uses only the "
                   "evidence gathered so far.")
    if trace.get("invalid_citations"):
        out.append("Unverified evidence IDs (no tool returned them): " + ", ".join(trace["invalid_citations"]))
    for event in trace.get("events", []):
        if event.get("kind") == "ANSWER_CHECKED" and event.get("fixes"):
            out.append("Corrected by code: " + "; ".join(event["fixes"]))
    if any(t["tool"] == "check_fulfilment" and t["outcome"] == "error" for t in trace.get("tools", [])):
        out.append("The fulfilment check was unavailable: stock is unknown.")
    return out


class Runtime:

    def __init__(self, session_service=None, card_url: str | None = None, timeout: float | None = None):
        self.app, self.harness = build_app(card_url, timeout)
        self.session_service = session_service or sessions.build_session_service()
        self.app_name = sessions.app_name() if session_service is None else self.app.name
        self.runner = Runner(app=self.app, app_name=self.app_name, session_service=self.session_service)
        self._busy: set[str] = set()                  # sessions answering right now (one at a time)
        self._paused: dict[str, str] = {}             # confirmation id -> the run that asked (its parent)

    # ------------------------------------------------------------------ sessions

    async def create_session(self, user_id: str):
        return await self.session_service.create_session(app_name=self.app_name, user_id=user_id,
                                                         session_id=f"s-{uuid.uuid4().hex[:16]}", state={})

    async def get_session(self, user_id: str, session_id: str):
        """None for a session that doesn't exist OR belongs to another analyst (sessions are keyed by user)."""
        return await self.session_service.get_session(app_name=self.app_name, user_id=user_id, session_id=session_id)

    async def list_sessions(self, user_id: str) -> list:
        response = await self.session_service.list_sessions(app_name=self.app_name, user_id=user_id)
        return sorted(response.sessions, key=lambda s: s.last_update_time or 0, reverse=True)

    @staticmethod
    def transcript(session) -> list[dict]:
        """Analyst messages and final answers, each answer with its saved warnings, masked."""
        turns: list[dict] = []
        for event in session.events or []:
            if (event.custom_metadata or {}).get(NOTES_KEY) is not None and not event.content:
                note = event.custom_metadata[NOTES_KEY]
                if turns and turns[-1]["role"] == "agent":
                    turns[-1].update(note)
                continue
            parts = (event.content.parts if event.content else None) or []
            if any(getattr(p, "function_call", None) or getattr(p, "function_response", None) for p in parts):
                continue
            text = answer_guard.answer_text(event.content).strip()
            if text:
                turns.append({"role": "analyst" if event.author == "user" else "agent", "text": mask_text(text)})
        return turns

    # ------------------------------------------------------------------ turns

    async def run_turn(self, user_id: str, session_id: str, question: str, *,
                       parent_correlation_id: str | None = None, on_event: Callable | None = None) -> TurnResult:
        message = types.Content(role="user", parts=[types.Part(text=question)])
        return await self._run(user_id, session_id, message, parent_correlation_id, on_event)

    async def confirm(self, user_id: str, session_id: str, confirmation_id: str, approved: bool, *,
                      parent_correlation_id: str | None = None, on_event: Callable | None = None) -> TurnResult:
        """The analyst's yes/no to a pending escalation: a new request whose parent is the run that asked."""
        message = types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
            id=confirmation_id, name=CONFIRMATION, response={"confirmed": bool(approved)}))])
        parent = parent_correlation_id or self._paused.pop(confirmation_id, None)
        return await self._run(user_id, session_id, message, parent, on_event)

    async def _run(self, user_id, session_id, message, parent_correlation_id, on_event) -> TurnResult:
        if session_id in self._busy:
            raise SessionBusy(session_id)
        self._busy.add(session_id)
        try:
            return await self._run_once(user_id, session_id, message, parent_correlation_id, on_event)
        finally:
            self._busy.discard(session_id)

    async def _run_once(self, user_id, session_id, message, parent_correlation_id, on_event) -> TurnResult:
        ctx = RequestContext.create(user_id, session_id=session_id, parent_correlation_id=parent_correlation_id)
        run_config = RunConfig(custom_metadata=ctx.to_metadata(),
                               tool_thread_pool_config=ToolThreadPoolConfig(max_workers=TOOL_THREADS))
        events: list = []

        async def consume():
            async for event in self.runner.run_async(user_id=user_id, session_id=session_id, new_message=message,
                                                     run_config=run_config):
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
            log_event("orchestrator", "turn_deadline", correlation_id=ctx.correlation_id, level="ERROR",
                      deadline_s=config.REQUEST_DEADLINE_SECONDS)

        pending = _pending_confirmation(events)
        answer = _final_text(events)
        if timed_out:
            answer = ("OUTCOME: partial\nCAUSE: none\nFULFILABLE: unknown\nANSWER: The request took longer than "
                      f"{config.REQUEST_DEADLINE_SECONDS} s and was stopped; nothing was concluded. "
                      f"Correlation ID {ctx.correlation_id}.")
        elif answer and not pending and answer_guard.parse_header(answer)["outcome"] is None:
            # No model call wrote this text (e.g. a harness stop message): still give it a checked header.
            answer = answer_guard.check(answer, self.harness.results_of(ctx.correlation_id), stopped=True)[0]
        answer = mask_text(answer)
        trace = self.harness.finished_trace(ctx.correlation_id)
        warnings = warnings_for(trace, timed_out)
        if pending:
            self._paused[pending["id"]] = ctx.correlation_id
        else:
            await self._save_notes(user_id, session_id, ctx.correlation_id, answer, warnings,
                                   save_answer=timed_out or not _final_text(events), title=_question(message))
        return TurnResult(answer=answer, correlation_id=ctx.correlation_id, header=answer_guard.parse_header(answer),
                          trace=trace, pending_confirmation=pending, warnings=warnings, timed_out=timed_out,
                          events=events)

    async def _save_notes(self, user_id, session_id, correlation_id, answer, warnings, *, save_answer: bool,
                          title: str | None = None) -> None:
        """Keep the turn's warnings (and an answer no model call wrote) in the session itself."""
        session = await self.get_session(user_id, session_id)
        if session is None:
            return
        if save_answer and answer:
            await self.session_service.append_event(session, Event(
                invocation_id=correlation_id, author=self.app.root_agent.name,
                content=types.Content(role="model", parts=[types.Part(text=answer)])))
        delta = {TITLE_KEY: mask_text(title)[:80]} if title and not (session.state or {}).get(TITLE_KEY) else {}
        await self.session_service.append_event(session, Event(
            invocation_id=correlation_id, author=self.app.root_agent.name, actions=EventActions(state_delta=delta),
            custom_metadata={NOTES_KEY: {"correlation_id": correlation_id, "warnings": warnings}}))


def _question(message) -> str | None:
    """The analyst's text (None for a confirmation reply, which has no text)."""
    return " ".join(p.text for p in message.parts or [] if getattr(p, "text", None)).strip() or None


def _final_text(events: list) -> str:
    """The last complete model text of the turn."""
    for event in reversed(events):
        if getattr(event, "partial", False) or not event.content or event.author == "user":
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
