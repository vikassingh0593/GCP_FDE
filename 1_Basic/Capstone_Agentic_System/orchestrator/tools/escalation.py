"""escalate_case: the one tool that writes. Built with the agent, because it needs ADK's
confirmation step (the analyst approves the draft before anything is saved)."""

from __future__ import annotations

from common import results


def escalate_case(order_id: str, owner_team: str, summary: str, check_next: list[str],
                  evidence_ids: list[str]) -> dict:
    """Draft an escalation for the analyst to approve: the team that owns the next action, a
    two-sentence summary, what to check next, and the evidence IDs behind it. Nothing is saved
    until the analyst confirms.

    Args:
        order_id: the order under investigation, like ORD-78421.
        owner_team: the team that owns the next action (from the runbook).
        summary: two sentences on what is wrong and why it needs this team.
        check_next: what the team should check, one item per entry.
        evidence_ids: the evidence IDs (EV-...) the escalation rests on.
    """
    # Review lesson (build it in): validate BEFORE the analyst is asked to confirm, not after:
    #   order_id valid and the one this session investigates; owner_team on the allowed list;
    #   summary and check_next present; only evidence IDs this session's tools really returned.
    #   Show the kept IDs in the draft. Then, after confirmation: write one row (idempotent:
    #   the same session + order never writes twice) to the escalations table.
