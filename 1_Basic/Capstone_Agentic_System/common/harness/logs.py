"""Masked JSON-line logs and traces, one file per service, under output/.

    output/logs/<service>.jsonl     one row per event (run start, tool call, refusal, error, run end)
    output/traces/<service>.jsonl   one row per invocation (InvocationTrace.to_row)

Every row carries the correlation ID, so one request can be followed across services:
    grep corr-3f9a1c2b7d4e output/logs/*.jsonl
Values are masked before they're written. WARNING and ERROR rows also go to stderr.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from common import config
from common.masking import mask

_lock = threading.Lock()          # the web app runs requests concurrently: one writer at a time


LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


def _append(path: Path, row: dict) -> None:
    """One JSON line appended to the file. The lock stops two requests interleaving half-lines."""
    line = json.dumps(row, default=str, ensure_ascii=False)     # default=str: datetimes, Paths, ...
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def log_event(service: str, event: str, *, correlation_id: str | None, level: str = "INFO",
              **fields: Any) -> None:
    """One masked log row in output/logs/<service>.jsonl; WARNING and ERROR also go to stderr.

        log_event("orchestrator", "tool_call", correlation_id=ctx.correlation_id, tool="get_order",
                  args={"order_id": "ORD-78421"})
    """
    if level not in LEVELS:
        raise ValueError(f"level must be one of {LEVELS}, got {level!r}")
    row = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "level": level,
           "service": service, "event": event, "correlation_id": correlation_id, **mask(fields)}
    _append(config.LOGS_DIR / f"{service}.jsonl", row)
    if level in ("WARNING", "ERROR"):
        print(json.dumps(row, default=str, ensure_ascii=False), file=sys.stderr, flush=True)


def write_trace(service: str, row: dict) -> None:
    """The run's trace row in output/traces/<service>.jsonl (InvocationTrace.to_row already masked it)."""
    _append(config.TRACES_DIR / f"{service}.jsonl", row)
