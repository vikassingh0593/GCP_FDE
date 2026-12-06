"""Live check: the analytics sub-agent's first query fails, and it corrects itself.

    python -m evals.sql_correction_live              # 3 runs; exit code 1 if any run fails
    python -m evals.sql_correction_live --runs 5
    python -m evals.sql_correction_live --without-hint     # ablation: BigQuery's message alone

In normal runs the first SELECT is valid (the instruction lists every column), so the correction loop
never fires live. This check makes it fire the way it would in production: the sub-agent's
instruction is out of date. Its schema shows v_orders' status_reason_code under an old name,
reason_code, as if the view changed after the prompt was written. Only the prompt in this process
changes; nothing in BigQuery is touched.

Each run asks the orchestrator, through the real Runtime (harness, routing, answer guard, in-memory
sessions), a question that needs that column. A run PASSES when:
    0. the sub-agent was asked the analyst's question, not SQL the orchestrator wrote (so the
       failure below comes from the stale schema, not from the orchestrator's guess);
    1. the first run_sql call fails at BigQuery with "Unrecognized name: reason_code"
       (the failure really happened, and the bad query never ran: it was refused at the dry run);
    2. a later query answers (a look at a few rows, SELECT * ... LIMIT, doesn't count as one), with
       at most 3 failed queries;
    3. that query's rows equal the right answer, computed here by code with its own query;
    4. the answer is OUTCOME analytics_answer, cites the successful query's evidence ID, has no
       invented citations, and states every reason code with its count.
Real Gemini and BigQuery; costs a few model calls and small queries. The specialist isn't needed.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import re
import sys
import time

STALE, REAL = "reason_code", "status_reason_code"
QUESTION = "How many orders have each reason code? Leave out orders with no reason code."
TRUTH_SQL = (f"SELECT {REAL} AS code, COUNT(*) AS n FROM v_orders WHERE {REAL} IS NOT NULL GROUP BY 1")


def right_answer() -> dict[str, int]:
    """The answer, by code: {reason code: number of orders}."""
    from google.cloud import bigquery

    from common import config
    from common.clients import bigquery_client

    job = bigquery_client().query(TRUTH_SQL, job_config=bigquery.QueryJobConfig(
        default_dataset=bigquery.DatasetReference(config.PROJECT_ID, config.BQ_DATASET)))
    return {row["code"]: int(row["n"]) for row in job.result(timeout=30)}


def stale_instruction(instruction: str) -> str:
    """The sub-agent's instruction with the column's old name in its schema."""
    line = f"    {REAL}:"
    assert instruction.count(line) == 1, "the schema line for the column moved: update this check"
    return instruction.replace(line, f"    {STALE}:")


def rows_as_counts(rows: list[dict]) -> dict[str, int]:
    """{code: n} from the sub-agent's rows, whatever it named the columns."""
    counts = {}
    for row in rows:
        text = [v for v in row.values() if isinstance(v, str)]
        numbers = [v for v in row.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if len(text) == 1 and len(numbers) == 1:
            counts[text[0]] = int(numbers[0])
    return counts


def stated(answer: str, code: str, n: int) -> bool:
    """The answer states this code with this count (the number within a few words of the code)."""
    return any(re.search(rf"\b{n}\b", answer[max(0, m.start() - 60): m.end() + 60])
               for m in re.finditer(re.escape(code), answer))


async def one_run(rt, calls: list[dict], requests: list[str], truth: dict[str, int], index: int) -> dict:
    from orchestrator.order_exception_agent.agent import SQL_TEXT

    calls.clear()
    requests.clear()
    user = f"analyst-sqlfix-{index}"
    session = await rt.create_session(user)
    started = time.monotonic()
    result = await rt.run_turn(user, session.id, QUESTION)
    elapsed = round(time.monotonic() - started, 1)
    trace, answer = result.trace or {}, result.answer or ""
    answering = [c for c in calls if c["status"] == "ok" and not c["look"]]
    ok_call = answering[-1] if answering else None

    checks = {
        "the sub-agent was asked a question, not SQL": bool(requests) and not any(SQL_TEXT.search(r) for r in requests),
        "first query failed at BigQuery on the stale name":
            bool(calls) and calls[0]["status"] == "error"
            and f"Unrecognized name: {STALE}" in (calls[0]["message"] or ""),
        "a later query answered, with at most 3 failures":
            ok_call is not None and calls.index(ok_call) > 0
            and sum(c["status"] == "error" for c in calls) <= 3,
        "its rows are the right answer": ok_call is not None and rows_as_counts(ok_call["rows"]) == truth,
        "answer: analytics_answer, cites that query, no invented IDs":
            ok_call is not None and result.header.get("outcome") == "analytics_answer"
            and ok_call["evidence_id"] in answer and not trace.get("invalid_citations"),
        "answer states every code with its count": all(stated(answer, c, n) for c, n in truth.items()),
    }
    return {"run": index, "passed": all(checks.values()), "checks": checks, "seconds": elapsed,
            "requests": list(requests),
            "attempts": [("look" if c["look"] else c["status"], c["sql"]) for c in calls], "first_error": calls[0]["message"] if calls else None,
            "answer": answer}


async def main_async(runs: int, without_hint: bool) -> int:
    from google.adk.sessions import InMemorySessionService

    from orchestrator.analytics import agent as analytics, sql_tools
    from orchestrator.order_exception_agent import agent as orchestrator
    from orchestrator.runtime import Runtime

    truth = right_answer()
    print(f"right answer (by code): {truth}")

    calls: list[dict] = []

    @functools.wraps(sql_tools.run_sql)               # same name, docstring and signature for ADK
    def recorded_run_sql(sql: str, tool_context) -> dict:
        result = sql_tools.run_sql(sql, tool_context)
        calls.append({"sql": sql, "status": result["status"], "message": result.get("message"),
                      "evidence_id": result.get("evidence_id"), "rows": (result.get("data") or {}).get("rows", []),
                      "look": bool((result.get("data") or {}).get("look"))})
        return result

    requests: list[str] = []
    rule = orchestrator.analytics_request

    def recorded_request(tool, args, tool_context):        # what the sub-agent is asked, after the rule
        out = rule(tool, args, tool_context)
        if getattr(tool, "name", "") == analytics.NAME:
            requests.append(str(args.get("request")))
        return out

    # The patches are in this process only, and must be in place before the Runtime builds the agents.
    analytics.INSTRUCTION = stale_instruction(analytics.INSTRUCTION)
    analytics.run_sql = recorded_run_sql
    orchestrator.analytics_request = recorded_request
    if without_hint:                                   # ablation: the error without the real columns
        sql_tools.column_hint = lambda client, sql: ""
        print("ablation: run_sql's column hint is off")
    rt = Runtime(session_service=InMemorySessionService())

    outcomes = []
    for i in range(1, runs + 1):
        outcome = await one_run(rt, calls, requests, truth, i)
        outcomes.append(outcome)
        print(f"\nrun {i}: {'PASS' if outcome['passed'] else 'FAIL'}  ({outcome['seconds']} s, "
              f"{len(outcome['attempts'])} run_sql call(s))")
        for request in outcome["requests"]:
            print(f"  asked: {' '.join(request.split())[:150]}")
        for n, (status, sql) in enumerate(outcome["attempts"], 1):
            print(f"  query {n} {status:5}  {' '.join(sql.split())[:150]}")
        if outcome["first_error"]:
            print(f"  first error: {outcome['first_error'][:160]}")
        for name, ok in outcome["checks"].items():
            print(f"  [{'x' if ok else ' '}] {name}")
        if not outcome["passed"]:
            print("  answer:", " ".join(outcome["answer"].split())[:400])

    passed = sum(o["passed"] for o in outcomes)
    print(f"\n{passed} of {runs} runs corrected themselves live")
    return 0 if passed == runs else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Live check: a failing first query, corrected by the sub-agent.")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--without-hint", action="store_true", help="turn off run_sql's list of real columns")
    args = parser.parse_args()
    sys.exit(asyncio.run(main_async(args.runs, args.without_hint)))


if __name__ == "__main__":
    main()
