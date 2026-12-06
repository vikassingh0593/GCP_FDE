"""The record of one invocation: counters, stop state, the tools that ran, the evidence they returned.

The plugin updates it at every step; at the end, to_row() turns it into one masked JSON row in
output/traces/<service>.jsonl. That row is how you reproduce and debug a bad answer.

Two kinds of stop:
    soft: tools are blocked; the model gets ONE closing call to answer from the evidence it has
          (tool budget used, a repeated call, too many failures, model budget nearly used)
    hard: no more model calls either; the answer is the stop message
          (model budget used, out of time, or the closing call asked for more tools)
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any

from common.harness.context import RequestContext
from common.harness.policy import ExecutionPolicy
from common.masking import mask

RUNNING = "RUNNING"


@dataclass
class InvocationTrace:
    service: str
    invocation_id: str
    request: RequestContext
    policy: ExecutionPolicy
    started: float = field(default_factory=time.monotonic)   # monotonic: immune to clock changes

    model_calls: int = 0
    tool_calls: int = 0
    failures: int = 0
    tokens_in: int = 0
    tokens_out: int = 0

    termination_reason: str = RUNNING
    tools_blocked: bool = False       # soft stop
    hard_stop: bool = False
    closing_call_used: bool = False

    call_counts: dict[str, int] = field(default_factory=dict)       # fingerprint -> times proposed
    tools: list[dict[str, Any]] = field(default_factory=list)       # one entry per tool call
    evidence_ids: list[str] = field(default_factory=list)           # every ID a tool returned
    cited_ids: list[str] = field(default_factory=list)              # the IDs the answer cited
    invalid_citations: list[str] = field(default_factory=list)      # cited but never returned
    events: list[dict[str, Any]] = field(default_factory=list)      # the step-by-step timeline
    # The full tool results, for the answer guard. In memory only: to_row() leaves them out, so the
    # trace file stays small and holds no tool data beyond status, freshness and evidence IDs.
    results: list[dict[str, Any]] = field(default_factory=list)
    # A sub-agent's run (ADK AgentTool) inside another run: the caller's invocation ID, so the evidence
    # the sub-agent's tools return also counts as returned in the caller's run.
    parent_invocation_id: str | None = None

    @property
    def elapsed_seconds(self) -> float:
        return time.monotonic() - self.started

    @property
    def stopped(self) -> bool:
        return self.termination_reason != RUNNING

    def add_event(self, kind: str, **detail: Any) -> None:
        """One step on the timeline: what happened and when (seconds since the run started).
        The detail is masked here, so nothing sensitive reaches the trace file through an event."""
        self.events.append({"kind": kind, "t": round(self.elapsed_seconds, 3), **mask(detail)})

    def add_tokens(self, tokens_in: int | None, tokens_out: int | None) -> None:
        """Add one model call's token usage (either can be missing on some responses)."""
        self.tokens_in += tokens_in or 0
        self.tokens_out += tokens_out or 0

    @staticmethod
    def fingerprint(tool: str, args: dict) -> str:
        """Same tool + same arguments -> same string, whatever order the arguments came in."""
        normalized = json.dumps(args or {}, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(f"{tool}:{normalized}".encode("utf-8")).hexdigest()[:16]

    def record_proposal(self, tool: str, args: dict) -> int:
        """Count this exact call and return how many times it has been proposed in this run.

        Counted when the model PROPOSES the call (before_tool), not when it runs: a call the harness
        blocks still counts, so a model that keeps asking for the same blocked call is seen too.
        """
        key = self.fingerprint(tool, args)
        self.call_counts[key] = self.call_counts.get(key, 0) + 1
        self.add_event("TOOL_PROPOSED", tool=tool, args=args, repeat=self.call_counts[key])
        return self.call_counts[key]

    def record_failure(self, tool: str, code: str) -> None:
        """A tool returned status "error" (or raised): count it against the failure budget."""
        self.failures += 1
        self.add_event("TOOL_FAILURE", tool=tool, code=code)

    def stop(self, reason: str, message: str, *, hard: bool = False) -> None:
        """Block tools (soft), or tools and model calls (hard).

        The first reason wins: if the tool budget stopped the run and time runs out later, the trace
        still says TOOL_BUDGET_EXCEEDED, the real cause. A soft stop can still become hard (it gets
        its own event); a hard stop never goes back to soft.
        """
        if not self.stopped:
            self.termination_reason = reason
            self.add_event("POLICY_BLOCK", code=reason, message=message, hard=hard)
        elif hard and not self.hard_stop:
            self.add_event("POLICY_BLOCK", code=reason, message=message, hard=True)
        self.tools_blocked = True
        self.hard_stop = self.hard_stop or hard

    def finish(self, reason: str = "NORMAL") -> None:
        """The run ended: keep the stop reason if there was one, otherwise record this reason."""
        if not self.stopped:
            self.termination_reason = reason
        self.add_event("INVOCATION_END", reason=self.termination_reason)

    def to_row(self) -> dict[str, Any]:
        """One row for output/traces/<service>.jsonl: enough to reproduce and debug the run."""
        return {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "service": self.service,
            "correlation_id": self.request.correlation_id,
            "parent_correlation_id": self.request.parent_correlation_id,
            "invocation_id": self.invocation_id,
            "parent_invocation_id": self.parent_invocation_id,
            "session_id": self.request.session_id,
            "user": self.request.user,
            "environment": self.request.environment,
            "termination": self.termination_reason,
            "latency_s": round(self.elapsed_seconds, 2),
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "failures": self.failures,
            "hard_stop": self.hard_stop,
            "closing_call_used": self.closing_call_used,
            "tokens": {"in": self.tokens_in, "out": self.tokens_out},
            "budgets": {"model_calls": self.policy.max_model_calls, "tool_calls": self.policy.max_tool_calls,
                        "same_tool_calls": self.policy.max_same_tool_calls,
                        "failures": self.policy.max_failures, "seconds": self.policy.max_elapsed_seconds},
            "tools": mask(self.tools),
            "evidence_ids": self.evidence_ids,
            "cited_ids": self.cited_ids,
            "invalid_citations": self.invalid_citations,
            "events": self.events,                  # already masked by add_event
        }
