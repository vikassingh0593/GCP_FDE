"""Terminal runner: ask the orchestrator questions and watch every tool call and the harness report.

    python -m orchestrator.cli                                  # interactive, one session
    python -m orchestrator.cli -q "Investigate ORD-78421."      # one question, then exit

Use this instead of `adk web`: the harness refuses requests without a trusted context, and this
runner sends one.
"""

from __future__ import annotations

import argparse
import asyncio
import json

from common import config, masking


def print_event(event) -> None:
    for call in event.get_function_calls() or []:
        if call.name != "adk_request_confirmation":
            print(f"  [TOOL CALL]   {call.name} {json.dumps(dict(call.args or {}), default=str)[:200]}")
    for response in event.get_function_responses() or []:
        body = response.response or {}
        if "status" not in body and isinstance(body.get("result"), str):      # a sub-agent's text reply
            print(f"  [TOOL RESULT] {response.name}: {body['result'].splitlines()[0][:160]}")
            continue
        print(f"  [TOOL RESULT] {response.name}: status={body.get('status')} freshness={body.get('freshness')} "
              f"evidence={body.get('evidence_id')}")


def report(trace: dict | None) -> str:
    if not trace:
        return "(no trace: the run was refused or is still pending)"
    b = trace["budgets"]
    fixes = [e.get("fixes") for e in trace["events"] if e["kind"] == "ANSWER_CHECKED" and e.get("fixes")]
    lines = [f"termination {trace['termination']} | {trace['latency_s']} s | model calls {trace['model_calls']}/"
             f"{b['model_calls']} | tool calls {trace['tool_calls']}/{b['tool_calls']} | failures {trace['failures']}"
             f" | tokens {trace['tokens']['in']}/{trace['tokens']['out']}"]
    lines += [f"  {t['tool']:<28} {t['outcome']:<12} {t.get('freshness') or ''}" for t in trace["tools"]]
    lines.append(f"evidence: {len(trace['evidence_ids'])} returned, {len(trace['cited_ids'])} cited, "
                 f"unverified {trace['invalid_citations'] or 'none'}")
    if fixes:
        lines.append(f"answer guard corrected: {fixes[-1]}")
    lines.append(f"correlation ID {trace['correlation_id']}")
    return "\n".join(lines)


async def ask(runtime, user_id: str, session_id: str, question: str) -> None:
    result = await runtime.run_turn(user_id, session_id, question, on_event=print_event)
    while result.pending_confirmation:
        draft = result.pending_confirmation
        print(f"\n[CONFIRMATION NEEDED] {draft['tool']}:\n{json.dumps(draft['args'], indent=2)}")
        approved = input("Save this escalation? [y/N] ").strip().lower() == "y"
        result = await runtime.confirm(user_id, session_id, draft["id"], approved,
                                       parent_correlation_id=result.correlation_id, on_event=print_event)
    print(f"\n{result.answer}\n\n--- harness ---\n{report(result.trace)}")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Terminal runner for the Order Exception Orchestrator.")
    parser.add_argument("-q", "--question", help="ask one question and exit")
    args = parser.parse_args()

    from orchestrator.runtime import Runtime

    runtime = Runtime()
    user_id = "analyst-" + masking.pseudonymize("cli-analyst", config.IDENTITY_SALT)   # never a name
    session = await runtime.create_session(user_id)
    print(f"ORDER EXCEPTION CONTROL TOWER (terminal) | user {user_id} | session {session.id}")
    if args.question:
        print(f"\n> {args.question}")
        await ask(runtime, user_id, session.id, args.question)
        return
    print('Type "exit" to stop.')
    while True:
        question = input("\n> ").strip()
        if question.lower() in {"exit", "quit"}:
            return
        if question:
            await ask(runtime, user_id, session.id, question)


if __name__ == "__main__":
    asyncio.run(main())
