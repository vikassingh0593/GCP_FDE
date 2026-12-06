"""The budgets one invocation may use. Values come from lab.env through common.config.

Over a limit, the harness blocks the call (it doesn't just record it).

Worst-case time (review finding, step 4: "timeouts compound"). The harness checks the clock
BETWEEN steps; it can't interrupt a call that is already running. So the worst case is

    MAX_INVOCATION_SECONDS (90 s, the last check passes just under it)
  + the longest single step that starts then:
        one model call      MODEL_TIMEOUT_SECONDS (30 s)
        one BigQuery tool   QUERY_TIMEOUT_SECONDS (20 s; the before/after test runs up to 3 queries)
        search_knowledge    register 20 + embed 30 + dense 20 + lexical 20 + rank 15 = up to 105 s
        the specialist      FULFILMENT_TIMEOUT_SECONDS (30 s)

That can pass 105 s, and adding up "8 model calls x 30 s" gives 240 s. Neither budget alone bounds
the time: the caller's REQUEST_DEADLINE_SECONDS (105 s) is the real cap. It stops waiting, answers
"partial", and the plugin closes the trace. The harness budget sits below it so a normal stop
(soft stop, closing call, a real answer) happens first in almost every run.
"""

from __future__ import annotations

from dataclasses import dataclass

from common import config


@dataclass(frozen=True)
class ExecutionPolicy:
    max_model_calls: int          # the agent's model calls (compaction bypasses the plugin: see plugin.py)
    max_tool_calls: int
    max_same_tool_calls: int      # the same tool with the same arguments: a loop
    max_failures: int             # tool results with status "error"
    max_elapsed_seconds: float

    def __post_init__(self):
        """Refuse budgets that can't work, at startup, not in the middle of an investigation."""
        if self.max_model_calls < 2:
            # One call to ask for tools, one kept for the answer (tools stop one call early).
            raise ValueError(f"max_model_calls must be at least 2, got {self.max_model_calls}")
        for name in ("max_tool_calls", "max_same_tool_calls", "max_elapsed_seconds"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive, got {getattr(self, name)}")
        if self.max_failures < 0:
            raise ValueError(f"max_failures can't be negative, got {self.max_failures}")

    @classmethod
    def from_config(cls) -> "ExecutionPolicy":
        """The budgets from lab.env. The time budget must leave room under the request deadline."""
        if config.MAX_INVOCATION_SECONDS >= config.REQUEST_DEADLINE_SECONDS:
            raise ValueError(f"MAX_INVOCATION_SECONDS ({config.MAX_INVOCATION_SECONDS}) must be below "
                             f"REQUEST_DEADLINE_SECONDS ({config.REQUEST_DEADLINE_SECONDS})")
        return cls(
            max_model_calls=config.MAX_MODEL_CALLS_PER_INVOCATION,
            max_tool_calls=config.MAX_TOOL_CALLS_PER_INVOCATION,
            max_same_tool_calls=config.MAX_SAME_TOOL_CALLS,
            max_failures=config.MAX_FAILURES_PER_INVOCATION,
            max_elapsed_seconds=float(config.MAX_INVOCATION_SECONDS),
        )
