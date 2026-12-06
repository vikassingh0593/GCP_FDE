"""The harness: one ADK plugin on the Runner. It sees every run, model call and tool call.

    app = App(name=..., root_agent=agent, plugins=[HarnessPlugin("orchestrator", {tool names})])

Why a plugin, not agent callbacks: a plugin on the Runner covers every agent the Runner drives,
so a sub-agent added later can't slip past the budgets.

The hooks, in the order ADK calls them for one analyst message:

    before_run        read the trusted context; none -> refuse (fail closed); start the trace
      before_model    budgets and time; soft stop -> the one closing call; hard stop -> stop message
      after_model     count tokens; on the final answer, check every cited evidence ID was returned
      before_tool     allowlist; count; repeated call; budgets -> block with a "budget" result
      after_tool      record status, freshness and evidence IDs; count "error" results as failures
      on_tool_error   a raw exception -> the standard error result (the model never sees a traceback)
    after_run         finish the trace; write the trace row and the run_end log

If the caller gives up on a run (its request deadline), it calls abandon(correlation_id), so the
trace is still written: ADK never reaches after_run for a run nobody is waiting for.

Returning None from a hook means "carry on". Returning something replaces the step:
    before_run    -> types.Content           (the run ends with that message)
    before_model  -> LlmResponse             (no model call; that's the response)
    before_tool   -> dict                    (the tool doesn't run; the model sees that dict)
    after_tool    -> dict                    (replaces the tool's result)
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any, Optional

from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

from common import results
from common.harness.context import from_metadata
from common.harness.logs import log_event, write_trace
from common.harness.policy import ExecutionPolicy
from common.harness.trace import InvocationTrace
from common.inputs import EVIDENCE_ID

STOP_PREFIX = "HARNESS_STOP"
SEEN_KEY = "evidence_ids_seen"     # session state: IDs returned in earlier turns may be cited in a follow-up
MAX_SEEN = 300                     # keep session state small: the newest 300 IDs
BLOCKED = "_harness"               # marks a result the harness returned itself (see before_tool)


def cited_evidence_ids(text: str) -> list[str]:
    """Every evidence ID in the answer text, each once, in order."""
    return list(dict.fromkeys(EVIDENCE_ID.findall(text or "")))


def _text_of(content: types.Content | None) -> str:
    """The answer text: the text parts joined, thought parts left out."""
    if content is None or not content.parts:
        return ""
    return "".join(part.text for part in content.parts
                   if getattr(part, "text", None) and not getattr(part, "thought", False))


def _has_function_call(content: types.Content | None) -> bool:
    """True if any part is a function call: this response asks for a tool, it's not the answer."""
    return bool(content and content.parts and any(getattr(part, "function_call", None) for part in content.parts))


def _model_text(text: str) -> types.Content:
    return types.Content(role="model", parts=[types.Part(text=text)])


def _tool_name(tool: Any) -> str:
    return getattr(tool, "name", type(tool).__name__)


class HarnessPlugin(BasePlugin):

    def __init__(self, service: str, allowed_tools: set[str], policy: ExecutionPolicy | None = None, *,
                 build: dict | None = None, track_session_evidence: bool = True, keep_finished: int = 200):
        super().__init__(name=f"harness_{service}")
        self.service = service
        self.allowed_tools = set(allowed_tools)
        self.policy = policy or ExecutionPolicy.from_config()
        # What produced the answer (app version, model, instruction hash): on every trace row.
        self.build = dict(build or {})
        # Off for the specialist: its A2A sessions last one request.
        self.track_session_evidence = track_session_evidence
        self.active: dict[str, InvocationTrace] = {}                   # invocation_id -> run in progress
        self.finished: "OrderedDict[str, dict]" = OrderedDict()        # correlation_id -> its trace row
        # For the answer guard: each finished run's tool results, and per session the last run that
        # looked an order up (a follow-up's cause must be proven there). In memory, bounded.
        self.finished_results: "OrderedDict[str, list]" = OrderedDict()
        self.last_investigation: "OrderedDict[str, str]" = OrderedDict()   # session_id -> correlation_id
        self._keep = keep_finished

    # --------------------------------------------------------------------------- helpers

    def trace_for(self, invocation_id: str | None) -> InvocationTrace | None:
        return self.active.get(invocation_id or "")

    def finished_trace(self, correlation_id: str) -> dict | None:
        """The trace row of a finished run, for the CLI report, the web inspector and the evals."""
        return self.finished.get(correlation_id)

    def results_of(self, correlation_id: str | None) -> list[dict]:
        """The tool results of a finished run (empty if unknown or already dropped)."""
        return list(self.finished_results.get(correlation_id or "", []))

    def session_investigation(self, session_id: str | None) -> list[dict]:
        """The tool results of this session's last run that looked an order up."""
        return self.results_of(self.last_investigation.get(session_id or ""))

    def _stop_message(self, trace: InvocationTrace) -> str:
        return (f"{STOP_PREFIX} ({trace.termination_reason}): the investigation stopped before finishing. "
                "Only the evidence gathered so far can be reported; everything else is UNKNOWN and should be "
                f"escalated to an analyst. Correlation ID {trace.request.correlation_id}.")

    def _check_time(self, trace: InvocationTrace) -> None:
        if trace.elapsed_seconds > trace.policy.max_elapsed_seconds:
            trace.stop("INVOCATION_TIME_BUDGET_EXCEEDED", "The run used its time budget.", hard=True)

    def _check_citations(self, trace: InvocationTrace, cited: list[str], earlier: list[str]) -> None:
        if not cited:
            return
        known = set(trace.evidence_ids) | set(earlier)
        trace.cited_ids = cited
        trace.invalid_citations = [i for i in cited if i not in known]
        if trace.invalid_citations:
            trace.add_event("CITATION_CHECK_FAILED", unknown=trace.invalid_citations)
            log_event(self.service, "citation_check_failed", correlation_id=trace.request.correlation_id,
                      level="WARNING", unknown=trace.invalid_citations)

    def _blocked(self, trace: InvocationTrace, name: str, args: dict, outcome: str, result: dict) -> dict:
        """Record a call the harness refused and return the result the model sees instead."""
        trace.tools.append({"tool": name, "args": args, "outcome": outcome})
        return {**result, BLOCKED: "blocked"}

    # --------------------------------------------------------------------------- run

    async def before_run_callback(self, *, invocation_context) -> Optional[types.Content]:
        run_config = getattr(invocation_context, "run_config", None)
        request = from_metadata(getattr(run_config, "custom_metadata", None))
        if request is None:                                          # fail closed
            log_event(self.service, "refused_no_context", correlation_id=None, level="WARNING",
                      invocation_id=invocation_context.invocation_id)
            return _model_text(f"{STOP_PREFIX}: request refused because its trace context (user and "
                               "correlation ID) is missing. Nothing was looked up.")

        trace = InvocationTrace(service=self.service, invocation_id=invocation_context.invocation_id,
                                request=request, policy=self.policy,
                                parent_invocation_id=getattr(invocation_context, "_parent_invocation_id", None))
        trace.add_event("REQUEST_ACCEPTED", user=request.user, parent=request.parent_correlation_id)
        self.active[invocation_context.invocation_id] = trace
        log_event(self.service, "run_start", correlation_id=request.correlation_id, user=request.user,
                  session_id=request.session_id, parent_correlation_id=request.parent_correlation_id)
        return None

    async def after_run_callback(self, *, invocation_context) -> None:
        trace = self.active.pop(invocation_context.invocation_id, None)
        if trace is not None:
            trace.finish("NORMAL")
            self._close(trace)

    async def on_run_error_callback(self, *, invocation_context, error: Exception) -> None:
        trace = self.active.pop(invocation_context.invocation_id, None)
        if trace is not None:
            trace.add_event("UNHANDLED_RUNTIME_ERROR", error_type=type(error).__name__, message=str(error)[:300])
            trace.finish("UNHANDLED_RUNTIME_ERROR")
            self._close(trace)

    def abandon(self, correlation_id: str, reason: str = "REQUEST_DEADLINE_EXCEEDED") -> None:
        """The caller stopped waiting (request deadline): close the run's trace, which would never finish."""
        for invocation_id, trace in list(self.active.items()):
            if trace.request.correlation_id == correlation_id:
                self.active.pop(invocation_id, None)
                trace.stop(reason, "The caller stopped waiting for this run.", hard=True)
                trace.finish(reason)
                self._close(trace)

    def _close(self, trace: InvocationTrace) -> None:
        row = {**trace.to_row(), "build": self.build}
        write_trace(self.service, row)
        self.finished[trace.request.correlation_id] = row
        self.finished_results[trace.request.correlation_id] = list(trace.results)
        if trace.request.session_id and any(r["tool"] == "get_order" for r in trace.results):
            self.last_investigation[trace.request.session_id] = trace.request.correlation_id
        for kept in (self.finished, self.finished_results, self.last_investigation):
            while len(kept) > self._keep:
                kept.popitem(last=False)
        log_event(self.service, "run_end", correlation_id=trace.request.correlation_id,
                  level="INFO" if row["termination"] == "NORMAL" else "WARNING",
                  termination=row["termination"], latency_s=row["latency_s"], model_calls=trace.model_calls,
                  tool_calls=trace.tool_calls, failures=trace.failures, tokens=row["tokens"],
                  invalid_citations=trace.invalid_citations)

    # --------------------------------------------------------------------------- model

    async def before_model_callback(self, *, callback_context, llm_request):
        """Runs before every model call the agent makes. NOT before ADK's compaction summaries: the
        summarizer (google/adk/apps/llm_event_summarizer.py) calls the model directly, past the plugin.
        That's the review finding "compaction calls aren't counted": either turn compaction off for
        these short investigations, or wrap the summarizer's model and count its calls here too.
        """
        from google.adk.models.llm_response import LlmResponse

        trace = self.trace_for(callback_context.invocation_id)
        if trace is None:                                            # a model call outside an accepted run
            return LlmResponse(content=_model_text(f"{STOP_PREFIX}: no trace context for this model call."))

        if trace.model_calls >= trace.policy.max_model_calls:
            trace.stop("MODEL_BUDGET_EXCEEDED", "The run used its model-call budget.", hard=True)
        self._check_time(trace)
        if trace.tools_blocked and not trace.hard_stop:
            if trace.closing_call_used:                              # it asked for tools instead of answering
                trace.stop(trace.termination_reason, "The closing call did not write an answer.", hard=True)
            else:
                trace.closing_call_used = True
                trace.add_event("CLOSING_CALL", reason=trace.termination_reason)
        if trace.hard_stop:
            return LlmResponse(content=_model_text(self._stop_message(trace)))

        trace.model_calls += 1
        trace.add_event("BEFORE_MODEL", model_call=trace.model_calls)
        return None

    async def after_model_callback(self, *, callback_context, llm_response):
        trace = self.trace_for(callback_context.invocation_id)
        if trace is None:
            return None
        usage = getattr(llm_response, "usage_metadata", None)
        tokens_in = getattr(usage, "prompt_token_count", None)
        tokens_out = getattr(usage, "candidates_token_count", None)
        trace.add_tokens(tokens_in, tokens_out)
        trace.add_event("AFTER_MODEL", tokens_in=tokens_in, tokens_out=tokens_out)

        content = getattr(llm_response, "content", None)
        if getattr(llm_response, "partial", False) or _has_function_call(content):
            return None                                              # not the answer yet
        earlier = list(callback_context.state.get(SEEN_KEY) or []) if self.track_session_evidence else []
        self._check_citations(trace, cited_evidence_ids(_text_of(content)), earlier)
        return None

    async def on_model_error_callback(self, *, callback_context, llm_request, error):
        trace = self.trace_for(callback_context.invocation_id)
        if trace is not None:
            trace.add_event("MODEL_ERROR", error_type=type(error).__name__)
        log_event(self.service, "model_error", correlation_id=trace.request.correlation_id if trace else None,
                  level="ERROR", error_type=type(error).__name__, message=str(error)[:300])
        return None                         # the error propagates; the runtime turns it into a message

    # --------------------------------------------------------------------------- tools

    async def before_tool_callback(self, *, tool, tool_args, tool_context):
        name = _tool_name(tool)
        trace = self.trace_for(tool_context.invocation_id)
        if trace is None:
            return results.error(name, "policy", "no trace context for this tool call; refused")

        if name not in self.allowed_tools:
            trace.add_event("TOOL_NOT_ALLOWED", tool=name)
            log_event(self.service, "tool_refused", correlation_id=trace.request.correlation_id,
                      level="WARNING", tool=name, reason="not_allowlisted")
            return self._blocked(trace, name, tool_args, "refused:not_allowlisted",
                                 results.error(name, "policy", f"tool {name} is not allowed for this service"))

        repeats = trace.record_proposal(name, tool_args)
        self._check_time(trace)
        if trace.tool_calls >= trace.policy.max_tool_calls:
            trace.stop("TOOL_BUDGET_EXCEEDED", "The run used its tool-call budget.")
        if repeats > trace.policy.max_same_tool_calls:
            trace.stop("REPEATED_CALL_PATTERN", "The same tool and arguments were proposed too many times.")
        if trace.failures > trace.policy.max_failures:
            trace.stop("FAILURE_BUDGET_EXCEEDED", "Too many tool failures in this run.")
        if trace.model_calls >= trace.policy.max_model_calls - 1:
            # The next model call is the last one allowed: keep it for the answer.
            trace.stop("MODEL_BUDGET_EXCEEDED", "Model-call budget nearly used: tools stopped so the last "
                                                "model call can write the answer.")
        if trace.tools_blocked:
            return self._blocked(trace, name, tool_args, f"blocked:{trace.termination_reason}", results.error(
                name, "budget", f"blocked by the harness ({trace.termination_reason}). Make no more tool calls: "
                                "write the answer now from the evidence already gathered, and mark everything "
                                "else UNKNOWN."))

        trace.tool_calls += 1
        trace.add_event("TOOL_ALLOWED", tool=name)
        log_event(self.service, "tool_call", correlation_id=trace.request.correlation_id, tool=name, args=tool_args)
        return None

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result):
        name = _tool_name(tool)
        trace = self.trace_for(tool_context.invocation_id)
        if trace is None:
            return None
        if isinstance(result, str):
            # A sub-agent (AgentTool) returns its reply as text: record it like any tool (found in the eval:
            # skipped, the call was counted but missing from the trace's tool list).
            result = {"status": "ok", "result": result}
        if not isinstance(result, dict):
            return None
        if result.get(BLOCKED):                                      # recorded in before_tool already
            return {k: v for k, v in result.items() if k != BLOCKED}

        # No status but an "error" key: ADK's own reply (e.g. a confirmation not given or declined).
        status = result.get("status") or ("not_run" if "error" in result else "other")
        new_ids = results.collect_evidence_ids(result)
        if isinstance(result.get("result"), str):
            # A sub-agent's reply (AgentTool) is text: keep only the IDs its own tools really returned,
            # which its run has already added to this run's evidence (below).
            new_ids += [i for i in cited_evidence_ids(result["result"]) if i in trace.evidence_ids and i not in new_ids]
        trace.evidence_ids.extend(i for i in new_ids if i not in trace.evidence_ids)
        parent = self.trace_for(trace.parent_invocation_id) if trace.parent_invocation_id else None
        if parent is not None:
            parent.evidence_ids.extend(i for i in new_ids if i not in parent.evidence_ids)
        if new_ids and self.track_session_evidence:
            seen = list(tool_context.state.get(SEEN_KEY) or [])
            seen += [i for i in new_ids if i not in seen]
            tool_context.state[SEEN_KEY] = seen[-MAX_SEEN:]
        trace.tools.append({"tool": name, "args": tool_args, "outcome": status, "evidence_ids": new_ids,
                            "freshness": result.get("freshness")})
        trace.results.append({"tool": name, "args": dict(tool_args or {}), "result": result})
        trace.add_event("TOOL_COMPLETED", tool=name, status=status, error_type=result.get("error_type"))
        if status == "error":
            trace.record_failure(name, result.get("error_type") or "unknown")
            if trace.failures > trace.policy.max_failures:
                trace.stop("FAILURE_BUDGET_EXCEEDED", "Too many tool failures in this run.")
        log_event(self.service, "tool_result", correlation_id=trace.request.correlation_id, tool=name,
                  status=status, evidence_ids=new_ids, freshness=result.get("freshness"))
        return None

    async def on_tool_error_callback(self, *, tool, tool_args, tool_context, error):
        """A raw exception becomes the standard error result: the model sees a fact, never a traceback."""
        name = _tool_name(tool)
        trace = self.trace_for(tool_context.invocation_id)
        kind = "timeout" if "timeout" in type(error).__name__.lower() else "unavailable"
        if trace is not None:
            trace.tools.append({"tool": name, "args": tool_args, "outcome": "exception"})
            trace.record_failure(name, kind)
            if trace.failures > trace.policy.max_failures:
                trace.stop("FAILURE_BUDGET_EXCEEDED", "Too many tool failures in this run.")
        log_event(self.service, "tool_exception", correlation_id=trace.request.correlation_id if trace else None,
                  level="ERROR", tool=name, error_type=type(error).__name__, message=str(error)[:300])
        return results.error(name, kind, f"{name} failed ({type(error).__name__}); treat its facts as UNKNOWN")
