"""Trusted request context: who is asking and which request this is. Made by code, never by the model.

The caller (CLI, web app, eval runner) creates one RequestContext per analyst message and hands it
to the Runner in RunConfig(custom_metadata=ctx.to_metadata()). The plugin reads it back in
before_run_callback; a run without it is refused before any model or tool call (fail closed).

Later, the orchestrator forwards the same metadata to the Fulfilment Specialist over A2A, so one
correlation ID follows a request from the browser to the specialist's inventory read. ADK puts
incoming A2A metadata under custom_metadata["a2a_metadata"]: from_metadata() reads both shapes.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from common import config

A2A_METADATA_KEY = "a2a_metadata"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_correlation_id() -> str:
    """A short random ID for one request, e.g. corr-3f9a1c2b7d4e."""
    return f"corr-{uuid.uuid4().hex[:12]}"


@dataclass(frozen=True)                     # frozen: nothing can change it once the request starts
class RequestContext:
    correlation_id: str
    user: str                               # a pseudonymous analyst ID (masking.pseudonymize), never a name
    session_id: str | None = None
    parent_correlation_id: str | None = None   # the request this one resumes (e.g. after a confirmation)
    environment: str = config.LAB_ENVIRONMENT
    received_at: str = field(default_factory=_now_iso)

    def to_metadata(self) -> dict[str, Any]:
        """The fields as a dict for RunConfig.custom_metadata, leaving out the None ones."""
        return {name: value for name, value in asdict(self).items() if value is not None}

    @classmethod
    def create(cls, user: str, session_id: str | None = None,
               parent_correlation_id: str | None = None) -> "RequestContext":
        """A context for a new request: a fresh correlation ID, received now."""
        return cls(correlation_id=new_correlation_id(), user=user, session_id=session_id,
                   parent_correlation_id=parent_correlation_id)


def from_metadata(metadata: Any) -> RequestContext | None:
    """The context from RunConfig.custom_metadata, or None if it's missing or incomplete.

    None means "refuse the run": the plugin never invents a correlation ID or a user, because a
    run nobody can trace back to a person and a request must not touch the data.
    """
    # 1. Nothing, or not a dict: no context.
    if not isinstance(metadata, Mapping) or not metadata:
        return None
    metadata = dict(metadata)

    # 2. A call from the orchestrator over A2A: ADK puts the sender's metadata under "a2a_metadata".
    nested = metadata.get(A2A_METADATA_KEY)
    if not metadata.get("correlation_id") and isinstance(nested, Mapping):
        metadata = dict(nested)

    # 3. The two required fields, as non-blank strings.
    correlation_id = str(metadata.get("correlation_id") or "").strip()
    user = str(metadata.get("user") or "").strip()
    if not correlation_id or not user:
        return None

    # 4. Optional fields: use them when present, otherwise the dataclass defaults.
    optional = {name: metadata[name] for name in ("session_id", "parent_correlation_id",
                                                   "environment", "received_at")
                if metadata.get(name)}
    return RequestContext(correlation_id=correlation_id, user=user, **optional)
