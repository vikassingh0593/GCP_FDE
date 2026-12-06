"""escalate_case: the one tool that writes. The analyst approves the draft before anything is saved.

How ADK's confirmation works here:
    escalate_case_tool = FunctionTool(escalate_case, require_confirmation=needs_confirmation)
  ADK calls needs_confirmation(...) with the same arguments BEFORE the tool body runs:
    True  -> ADK pauses the run and emits an adk_request_confirmation event; the caller (CLI / web)
             shows the draft; the analyst's yes/no comes back as a new message; then the body runs
             (yes) or ADK replies {"error": "This tool call is rejected."} (no)
    False -> no confirmation; the body runs straight away

Review finding: in the first build every check ran in the body, i.e. AFTER the analyst confirmed,
so a confirmed draft could still be refused, or saved with every evidence ID filtered out. Here
needs_confirmation validates first: an invalid draft returns False, the body runs at once and
returns the invalid_argument error, and the analyst is never asked to approve something that
can't be saved. A valid draft is shown with the evidence IDs that will actually be kept.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from common import bq, config, inputs, results

SOURCE = "bigquery:escalations"
OWNERS = ("Fulfilment duty manager", "Inventory Control", "Logistics Operations", "Payments Risk",
          "Warehouse Operations", "Change owner", "Order system team")
SEEN_KEY = "evidence_ids_seen"           # the harness keeps every evidence ID this session's tools returned
CURRENT_ORDER_KEY = "current_order_id"
MAX_SUMMARY_CHARS = 600
MAX_CHECK_ITEMS = 8

SCHEMA = [("escalation_id", "STRING", "REQUIRED"), ("created_at", "TIMESTAMP", "REQUIRED"),
          ("order_id", "STRING", "REQUIRED"), ("owner_team", "STRING", "REQUIRED"),
          ("summary", "STRING", "REQUIRED"), ("check_next", "STRING", "REPEATED"),
          ("evidence_ids", "STRING", "REPEATED"), ("session_id", "STRING", "NULLABLE"),
          ("analyst", "STRING", "NULLABLE"), ("correlation_id", "STRING", "NULLABLE"),
          ("status", "STRING", "REQUIRED")]
_table_ready = False


def validate_draft(order_id: str, owner_team: str, summary: str, check_next: list[str],
                   evidence_ids: list[str], state: Any) -> tuple[dict | None, str | None]:
    """(clean draft, None) or (None, problem). Used by BOTH needs_confirmation and the body, so the
    analyst is only ever asked to approve a draft that will be saved exactly as shown."""
    order_id, problem = inputs.check_id("order_id", order_id)
    if problem:
        return None, problem
    current = state.get(CURRENT_ORDER_KEY)
    if order_id != current:
        return None, (f"{order_id} is not the order this session investigated ({current or 'none yet'}): "
                      "investigate it first")
    if owner_team not in OWNERS:
        return None, f"owner_team must be one of: {', '.join(OWNERS)}"
    summary = " ".join(str(summary or "").split())
    if not summary:
        return None, "summary is empty"
    items = [" ".join(str(i).split()) for i in (check_next or []) if str(i).strip()]
    if not items:
        return None, "check_next needs at least one item"
    seen = set(state.get(SEEN_KEY) or [])
    kept = list(dict.fromkeys(i for i in (evidence_ids or []) if i in seen))
    if not kept:
        return None, "none of these evidence IDs were returned by a tool in this session: cite real ones"
    return {"order_id": order_id, "owner_team": owner_team, "summary": summary[:MAX_SUMMARY_CHARS],
            "check_next": items[:MAX_CHECK_ITEMS], "evidence_ids": kept,
            "dropped_evidence_ids": [i for i in (evidence_ids or []) if i not in kept]}, None


def needs_confirmation(order_id: str, owner_team: str, summary: str, check_next: list[str],
                       evidence_ids: list[str], tool_context) -> bool:
    """require_confirmation callback: ask the analyst only for a draft that can be saved. An invalid
    draft returns False, so the body runs at once and returns the problem to the model."""
    draft, _ = validate_draft(order_id, owner_team, summary, check_next, evidence_ids, tool_context.state)
    return draft is not None


def escalation_id(session_id: str | None, order_id: str) -> str:
    """The same session and order -> the same ID: a retry or a double confirm can't write twice."""
    return "ESC-" + hashlib.sha256(f"{session_id}:{order_id}".encode()).hexdigest()[:10]


def _ensure_table() -> None:
    """Create the append-only escalations table once (load_data never truncates it)."""
    global _table_ready
    if _table_ready:
        return
    from google.cloud import bigquery
    from common.clients import bigquery_client

    table = bigquery.Table(config.table_id(config.BQ_ESCALATIONS_TABLE),
                           schema=[bigquery.SchemaField(n, t, mode=m) for n, t, m in SCHEMA])
    table.description = "Escalations confirmed by an analyst (append-only)."
    bigquery_client().create_table(table, exists_ok=True)
    _table_ready = True


def escalate_case(order_id: str, owner_team: str, summary: str, check_next: list[str],
                  evidence_ids: list[str], tool_context) -> dict:
    """Draft an escalation for the analyst to approve: the team that owns the next action, a
    two-sentence summary, what to check next, and the evidence IDs behind it. Nothing is saved
    until the analyst confirms.

    Args:
        order_id: the order under investigation, like ORD-78421.
        owner_team: one of Fulfilment duty manager, Inventory Control, Logistics Operations,
            Payments Risk, Warehouse Operations, Change owner, Order system team.
        summary: two sentences on what is wrong and why it needs this team.
        check_next: what the team should check, one item per entry.
        evidence_ids: the evidence IDs (EV-...) the escalation rests on.
    """
    from common.harness.context import from_metadata

    draft, problem = validate_draft(order_id, owner_team, summary, check_next, evidence_ids, tool_context.state)
    if problem:
        return results.error(SOURCE, "invalid_argument", problem)

    session_id = tool_context.session.id if tool_context.session else None
    request = from_metadata(getattr(tool_context.run_config, "custom_metadata", None))
    esc_id = escalation_id(session_id, draft["order_id"])
    try:
        _ensure_table()
    except Exception as exc:
        return results.error(SOURCE, "unavailable", f"the escalations table isn't reachable ({type(exc).__name__})")

    # MERGE: insert only if this ID isn't there yet (idempotent).
    sql = f"""
        MERGE `{config.table_id(config.BQ_ESCALATIONS_TABLE)}` t
        USING (SELECT @escalation_id AS escalation_id) s ON t.escalation_id = s.escalation_id
        WHEN NOT MATCHED THEN INSERT (escalation_id, created_at, order_id, owner_team, summary, check_next,
                                      evidence_ids, session_id, analyst, correlation_id, status)
        VALUES (@escalation_id, @created_at, @order_id, @owner_team, @summary, @check_next, @evidence_ids,
                @session_id, @analyst, @correlation_id, 'open')"""
    params = [bq.param("escalation_id", esc_id),
              bq.param("created_at", datetime.now(timezone.utc), "TIMESTAMP"),
              bq.param("order_id", draft["order_id"]), bq.param("owner_team", draft["owner_team"]),
              bq.param("summary", draft["summary"]),
              bq.array_param("check_next", "STRING", draft["check_next"]),
              bq.array_param("evidence_ids", "STRING", draft["evidence_ids"]),
              bq.param("session_id", session_id), bq.param("analyst", request.user if request else None),
              bq.param("correlation_id", request.correlation_id if request else None)]
    try:
        bq.run_query(sql, params, SOURCE)
    except bq.QueryFailed as failed:
        return failed.result
    return results.ok("ESC", esc_id, SOURCE, {**draft, "escalation_id": esc_id, "saved": True,
                                             "message": "Saved after the analyst confirmed. Now write your COMPLETE answer in the answer format, every heading from OUTCOME to SOURCES, and say it was saved, with its escalation ID."})


def make_escalate_tool():
    """The tool the agent registers: escalate_case behind ADK's confirmation step."""
    from google.adk.tools import FunctionTool

    return FunctionTool(escalate_case, require_confirmation=needs_confirmation)
