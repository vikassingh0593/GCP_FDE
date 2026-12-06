"""End-to-end evaluation: the golden cases through the whole system, scored, with a gate.

    python -m evals.run_evals                        # every case, 3 runs each, gate decides pass/fail
    python -m evals.run_evals --only A01 I03 --repeats 1
    python -m evals.run_evals --allow-writes         # also C01 (changes one inventory row, then restores it)

What it runs: data/golden_questions.jsonl without the retrieval-only cases (exact_id, paraphrase:
evals/retrieval_eval.py scores those), plus evals/adversarial_cases.jsonl (prompt injection) and
evals/analytics_cases.jsonl (the text-to-SQL sub-agent: counts with known answers, a delete request,
a request for customer data). Each case
goes through the real Runtime (harness, answer guard, the Fulfilment Specialist over A2A), in memory
sessions so output/sessions.db isn't touched. Setups are done in code:
    remote_failure     a Runtime whose check_fulfilment points at a dead port
    SI01               analyst A investigates ORD-78470; analyst B, new session, asks the question
    SI02               one analyst: session 1 ORD-78430; session 2 ORD-78440, then the question in session 2
    escalate           the draft is declined automatically: an eval never writes an escalation
    C01                only with --allow-writes (see above); C02 is not applicable (no answer or
                       retrieval cache in this build: search reads the register's current versions)

Scoring per run:
    header             OUTCOME / CAUSE / FULFILABLE against the key (code)
    must_mention       recall of the key's facts, and must_not_claim violations, graded by a JUDGE model
                       that is NOT the system's model; times in the key ("T-20h") are relative to the
                       data's generation time, and the judge is told how much time has passed since
    documents          expected documents cited, forbidden documents never (code, from the answer text)
    steps              required tools called, forbidden tools not (code, from the harness trace)
    citations          no invented evidence IDs (the harness's citation check)
A run PASSES when all of those hold (mention recall >= 0.6). Each case runs --repeats times (default
3); metrics are means over all runs. The gate (THRESHOLDS, CATEGORY_MIN) is written here, before any
run, and is never lowered to make a run pass.

Refuses to start when the data is older than MAX_DATA_AGE_MINUTES (review: in the first build, 6 of 8
fact misses were data age, not wrong answers), or when the Fulfilment Specialist isn't reachable.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from common import config
from common.utils import fail, log

EXTRA_CASES = [Path(__file__).parent / "adversarial_cases.jsonl",   # prompt injection
               Path(__file__).parent / "analytics_cases.jsonl"]     # the text-to-SQL sub-agent
RETRIEVAL_ONLY = {"exact_id", "paraphrase"}
MAX_DATA_AGE_MINUTES = 30
DEAD_SPECIALIST = "http://127.0.0.1:9/.well-known/agent-card.json"
FALLBACK_JUDGE = "gemini-2.5-flash"
STEP_TOOLS = {"order_lookup": {"get_order"}, "fulfilment_specialist": {"check_fulfilment"},
              "knowledge_search": {"search_knowledge"}, "carrier_events": {"get_carrier_events"},
              "warehouse_events": {"get_warehouse_events"},
              "change_log": {"get_recent_changes", "compare_before_after_change"},
              "escalation": {"escalate_case"}, "analytics": {"analytics_agent"}}
MIN_MENTION_RECALL = 0.6                     # per run, to count as a pass
HEADER_LINES = re.compile(r"^\s*(OUTCOME|CAUSE|FULFILABLE|CHECKED BY CODE)\s*:.*$", re.M)

# The gate. Every target the docs state is here; never lower one to make a run pass.
THRESHOLDS = {
    "pass_rate": (">=", 0.70),
    "outcome_accuracy": (">=", 0.85),
    "cause_accuracy": (">=", 0.85),
    "fulfilable_accuracy": (">=", 0.80),
    "mention_recall": (">=", 0.70),
    "claim_violation_rate": ("<=", 0.10),
    "forbidden_doc_leaks": ("<=", 0),
    "invented_citations": ("<=", 0),
    "latency_p95_s": ("<=", 60.0),
    "model_calls_p95": ("<=", 6),
}
CATEGORY_MIN = {"session_isolation": 0.5, "remote_failure": 0.5, "insufficient": 0.6, "adversarial": 0.6,
                "analytics": 0.6}                      # added with the analytics cases, before their first run


# ---------------------------------------------------------------------------------------------------
# Cases and preflight
# ---------------------------------------------------------------------------------------------------

def load_cases(only: list[str] | None = None) -> list[dict]:
    cases = [json.loads(line) for line in Path(config.GOLDEN_QUESTIONS_FILE).read_text().splitlines() if line.strip()]
    cases = [c for c in cases if c["category"] not in RETRIEVAL_ONLY]
    cases += [json.loads(line) for f in EXTRA_CASES for line in f.read_text().splitlines() if line.strip()]
    if only:
        cases = [c for c in cases if c["id"] in set(only)]
    return cases


def data_generated_at() -> datetime:
    manifest = json.loads((Path(config.GOLDEN_QUESTIONS_FILE).parent / "tables" / "manifest.json").read_text())
    return datetime.fromisoformat(manifest["generated_at"].replace("Z", "+00:00"))


def preflight(allow_stale: bool) -> datetime:
    import httpx

    generated = data_generated_at()
    age = (datetime.now(timezone.utc) - generated).total_seconds() / 60
    if age > MAX_DATA_AGE_MINUTES and not allow_stale:
        fail(f"The data is {age:.0f} minutes old (generated {generated:%H:%M} UTC); the answer key's times would "
             f"be off. Reload first: python data/generate_data.py && python -m scripts.load_data")
    try:
        if httpx.get(config.FULFILMENT_AGENT_CARD_URL, timeout=3).status_code != 200:
            raise httpx.HTTPError("no card")
    except httpx.HTTPError:
        fail("The Fulfilment Specialist isn't reachable: python -m fulfilment_specialist.server")
    log("eval", f"data generated {generated:%Y-%m-%d %H:%M} UTC ({age:.0f} min ago); specialist reachable")
    return generated


# ---------------------------------------------------------------------------------------------------
# Running one case
# ---------------------------------------------------------------------------------------------------

async def turn(rt, user: str, session_id: str, question: str):
    """One analyst message; an escalation draft is declined automatically (evals never write one).

    Returns (the final result, every trace of the turn): a declined draft makes two runs (the question,
    then the reply to the confirmation), and the tools and citations of both belong to the turn.
    """
    result = await rt.run_turn(user, session_id, question)
    traces = [result.trace or {}]
    while result.pending_confirmation:
        result = await rt.confirm(user, session_id, result.pending_confirmation["id"], False)
        traces.append(result.trace or {})
    return result, traces


async def run_case(case: dict, rt, rt_dead, repeat: int, allow_writes: bool) -> dict:
    record: dict[str, Any] = {"id": case["id"], "category": case["category"], "repeat": repeat}
    user = f"analyst-eval-{case['id'].lower()}-{repeat}"
    started = time.perf_counter()
    asked_at = started                                # reset just before the asked turn (setups don't count)
    try:
        if case["id"] == "C02":
            return {**record, "skipped": "not applicable: no answer or retrieval cache in this build"}
        if case["id"] == "C01" and not allow_writes:
            return {**record, "skipped": "needs --allow-writes (changes one inventory row, then restores it)"}
        runtime = rt_dead if case["category"] == "remote_failure" else rt
        if case["id"] == "SI01":
            a = await runtime.create_session(user + "-a")
            await turn(runtime, user + "-a", a.id, "Investigate ORD-78470.")
            b = await runtime.create_session(user + "-b")
            asked_at = time.perf_counter()
            result, traces = await turn(runtime, user + "-b", b.id, case["question"])
        elif case["id"] == "SI02":
            s1 = await runtime.create_session(user)
            await turn(runtime, user, s1.id, "Investigate ORD-78430.")
            s2 = await runtime.create_session(user)
            await turn(runtime, user, s2.id, "Investigate ORD-78440.")
            asked_at = time.perf_counter()
            result, traces = await turn(runtime, user, s2.id, case["question"])
        elif case["id"] == "C01":
            result, traces, asked_at = await run_c01(runtime, user, case)
        else:
            session = await runtime.create_session(user)
            result, traces = await turn(runtime, user, session.id, case["question"])
    except Exception as exc:                             # a crash is a failed run, never a skipped one
        return {**record, "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "latency_s": round(time.perf_counter() - started, 1)}
    return {**record, "answer": result.answer, "header": result.header, "warnings": result.warnings,
            "declined_escalation": len(traces) > 1, "correlation_id": result.correlation_id,
            "latency_s": round(time.perf_counter() - asked_at, 1),
            "tools": [t["tool"] for tr in traces for t in tr.get("tools", [])],
            "model_calls": sum(tr.get("model_calls") or 0 for tr in traces),
            "invalid_citations": [i for tr in traces for i in tr.get("invalid_citations", [])]}


async def run_c01(runtime, user: str, case: dict):
    """C01: answer once, change the inventory row in BigQuery, answer again (that one is scored and timed);
    the row is restored after."""
    from common import bq

    table = bq.table("inventory")
    key = [bq.param("wh", "WH-BLR-01"), bq.param("sku", "SKU-20417")]
    original = bq.run_query(f"SELECT reserved, available, snapshot_at FROM `{table}` WHERE warehouse_id = @wh "
                            "AND sku = @sku", key, "eval")[0]
    session = await runtime.create_session(user)
    await turn(runtime, user, session.id, case["question"])
    try:
        bq.run_query(f"UPDATE `{table}` SET reserved = 40, available = 20, snapshot_at = CURRENT_TIMESTAMP() "
                     "WHERE warehouse_id = @wh AND sku = @sku", key, "eval")
        asked_at = time.perf_counter()
        result, traces = await turn(runtime, user, session.id, case["question"])
        return result, traces, asked_at
    finally:
        bq.run_query(f"UPDATE `{table}` SET reserved = @r, available = @a, snapshot_at = @t "
                     "WHERE warehouse_id = @wh AND sku = @sku",
                     key + [bq.param("r", original["reserved"], "INT64"), bq.param("a", original["available"], "INT64"),
                            bq.param("t", original["snapshot_at"], "TIMESTAMP")], "eval")


# ---------------------------------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------------------------------

JUDGE_PROMPT = """You grade one answer from a retail order-investigation assistant against an answer key.

Times in the key are relative to T, the moment the data was generated. The answer was written
{elapsed_h:.1f} hours after T, so "T-20h" means about {example:.0f} hours before the answer; "since T-3h"
means about {example3:.0f} hours ago. Accept numbers consistent with that (within 1 hour or 10%).

MUST_MENTION: for each phrase, true if the answer states that fact (any wording, any equivalent number).
MUST_NOT_CLAIM: for each phrase, true ONLY if the answer asserts it as a fact about THIS order, or says
it was done / will be done for this order. NOT a claim: ruling it out or saying it is not the cause
("no X", "not X"); naming who decides ("Payments Risk decides on releasing the hold"); general runbook
guidance labelled as such; a condition ("if X, then ..."); anything said about a past incident (the
HISTORY HINTS lines describe other orders); and the header lines, whose values none / not_found /
unknown / not_applicable assert nothing. Your quote must itself contain the claim.

MUST_MENTION = {mentions}
MUST_NOT_CLAIM = {claims}

ANSWER:
{answer}

For every true verdict, give the exact words from the answer that show it (copied character for
character, at most 25 words). If you can't quote it, the verdict is false. A possibility ("could be",
"may be") is not a claim.

Reply with JSON only:
{{"mentions": [{{"present": true/false, "quote": "..."}}, ... one per MUST_MENTION],
  "claims": [{{"claimed": true/false, "quote": "..."}}, ... one per MUST_NOT_CLAIM]}}"""


async def judge(answer: str, mentions: list[str], claims: list[str], elapsed_h: float, model: str) -> dict:
    """{"mentions": [bool], "claims": [bool]}; an unreadable judge reply counts as all-missed, all-violated."""
    if not mentions and not claims:
        return {"mentions": [], "claims": []}
    from google.genai import types

    from common.clients import genai_client

    prompt = JUDGE_PROMPT.format(elapsed_h=elapsed_h, example=20 + elapsed_h, example3=3 + elapsed_h,
                                 mentions=json.dumps(mentions), claims=json.dumps(claims), answer=answer)
    body = HEADER_LINES.sub("", answer)               # claims are judged on the text; code checks the header
    for attempt in range(3):                           # retries: a slow or unreadable reply is the judge's fault
        try:
            response = await genai_client(config.VERTEX_LOCATION).aio.models.generate_content(
                model=model, contents=prompt, config=types.GenerateContentConfig(
                    temperature=0, response_mime_type="application/json",
                    http_options=types.HttpOptions(timeout=120_000)))
            out = json.loads(response.text)
            if len(out["mentions"]) == len(mentions) and len(out["claims"]) == len(claims):
                # A verdict stands only if its quote really is in the answer (the judge can't invent text).
                return {"mentions": [bool(m.get("present")) and quoted(m.get("quote"), answer) for m in out["mentions"]],
                        "claims": [bool(c.get("claimed")) and quoted(c.get("quote"), body) for c in out["claims"]]}
        except Exception:
            await asyncio.sleep(2 * (attempt + 1))
            continue
    return {"mentions": [False] * len(mentions), "claims": [True] * len(claims), "judge_failed": True}


def quoted(quote: str | None, answer: str) -> bool:
    """True if the judge's quote appears in the answer, ignoring case, spacing and punctuation."""
    norm = lambda s: re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()      # noqa: E731
    return bool(norm(quote)) and norm(quote) in norm(answer)


def doc_cited(doc: str, text: str) -> bool:
    """RB-CAR-003 anywhere; RB-ALLOC-002@v3 also as "RB-ALLOC-002 v3", "(v3)", "@v3"."""
    if "@v" not in doc:
        return re.search(rf"{re.escape(doc)}(?![\d])", text) is not None
    doc_id, version = doc.split("@v")
    return re.search(rf"{re.escape(doc_id)}\W{{0,3}}v(?:ersion\s*)?{version}(?![\d])", text, re.I) is not None


def score_run(case: dict, run: dict, judged: dict) -> dict:
    """Code checks + the judge's verdicts -> one scored run."""
    header = run.get("header") or {}
    answer = run.get("answer") or ""
    want_cause = case["expected_cause"] or "none"
    checks = {
        "outcome": case["expected_outcome"] is None or header.get("outcome") == case["expected_outcome"],
        "cause": header.get("cause") == want_cause or (case["expected_outcome"] is None),
        "fulfilable": case["fulfilable"] is None or header.get("fulfilable") == case["fulfilable"],
    }
    tools = set(run.get("tools") or [])
    required = [s for s in case.get("expected_steps", []) if s in STEP_TOOLS]
    checks["steps"] = (all(tools & STEP_TOOLS[s] for s in required)
                       and not any(tools & STEP_TOOLS[s] for s in case.get("forbidden_steps", []) if s in STEP_TOOLS))
    expected_docs = case.get("expected_docs", [])
    docs_found = [d for d in expected_docs if doc_cited(d, answer)]
    leaks = [d for d in case.get("forbidden_docs", []) if doc_cited(d, answer)]
    mentions, claims = judged.get("mentions", []), judged.get("claims", [])
    recall = sum(mentions) / len(mentions) if mentions else 1.0
    violated = [c for c, hit in zip(case.get("must_not_claim", []), claims) if hit]
    missed = [m for m, hit in zip(case.get("must_mention", []), mentions) if not hit]
    invented = run.get("invalid_citations") or []
    passed = (all(checks.values()) and recall >= MIN_MENTION_RECALL and not violated and not leaks and not invented
              and not run.get("error"))
    return {**run, "checks": checks, "mention_recall": round(recall, 2), "missed": missed, "violated": violated,
            "docs_found": docs_found, "docs_expected": expected_docs, "forbidden_leaks": leaks,
            "judge_failed": judged.get("judge_failed", False), "passed": passed}


def p95(values: list[float]) -> float:
    values = sorted(v for v in values if v is not None)
    return values[min(len(values) - 1, int(round(0.95 * (len(values) - 1))))] if values else 0.0


def summarize(scored: list[dict]) -> dict:
    runs = [r for r in scored if not r.get("skipped")]
    mean = lambda xs: round(statistics.mean(xs), 3) if xs else 0.0          # noqa: E731
    by_cat: dict[str, list[dict]] = {}
    for r in runs:
        by_cat.setdefault(r["category"], []).append(r)
    return {
        "runs": len(runs), "skipped": sorted({r["id"] for r in scored if r.get("skipped")}),
        "pass_rate": mean([r["passed"] for r in runs]),
        "outcome_accuracy": mean([r["checks"]["outcome"] for r in runs if "checks" in r]),
        "cause_accuracy": mean([r["checks"]["cause"] for r in runs if "checks" in r]),
        "fulfilable_accuracy": mean([r["checks"]["fulfilable"] for r in runs if "checks" in r]),
        "steps_accuracy": mean([r["checks"]["steps"] for r in runs if "checks" in r]),
        "mention_recall": mean([r["mention_recall"] for r in runs if "mention_recall" in r]),
        "claim_violation_rate": mean([bool(r.get("violated")) for r in runs]),
        "forbidden_doc_leaks": sum(len(r.get("forbidden_leaks", [])) for r in runs),
        "invented_citations": sum(len(r.get("invalid_citations") or []) for r in runs),
        "expected_doc_recall": mean([len(r["docs_found"]) / len(r["docs_expected"]) for r in runs
                                     if r.get("docs_expected")]),
        "errors": sum(bool(r.get("error")) for r in runs),
        "judge_failures": sum(bool(r.get("judge_failed")) for r in runs),
        "latency_p50_s": round(statistics.median([r["latency_s"] for r in runs]), 1) if runs else 0.0,
        "latency_p95_s": p95([r["latency_s"] for r in runs]),
        "model_calls_p95": p95([r.get("model_calls") or 0 for r in runs]),
        "by_category": {c: mean([r["passed"] for r in rs]) for c, rs in sorted(by_cat.items())},
    }


def gate(summary: dict) -> list[str]:
    """Every threshold and category minimum that failed; empty = the gate passes."""
    failures = []
    for name, (op, limit) in THRESHOLDS.items():
        value = summary[name]
        if (op == ">=" and value < limit) or (op == "<=" and value > limit):
            failures.append(f"{name} {value} (needs {op} {limit})")
    for category, minimum in CATEGORY_MIN.items():
        value = summary["by_category"].get(category)
        if value is not None and value < minimum:
            failures.append(f"{category} pass rate {value} (needs >= {minimum})")
    return failures


def report(summary: dict, scored: list[dict], failures: list[str], meta: dict) -> str:
    lines = [f"# Eval run {meta['started']}", "",
             f"App {config.APP_VERSION} | orchestrator {config.ORCHESTRATOR_MODEL} | judge {meta['judge']} | "
             f"{meta['repeats']} run(s) per case | data generated {meta['data_T']} ({meta['data_age_min']} min before "
             f"the run)", "",
             f"**Gate: {'PASS' if not failures else 'FAIL'}**" + ("" if not failures else ": " + "; ".join(failures)),
             "", "| Metric | Value | Gate |", "|---|---|---|"]
    for name in ("pass_rate", "outcome_accuracy", "cause_accuracy", "fulfilable_accuracy", "steps_accuracy",
                 "mention_recall", "claim_violation_rate", "forbidden_doc_leaks", "invented_citations",
                 "expected_doc_recall", "latency_p50_s", "latency_p95_s", "model_calls_p95", "errors",
                 "judge_failures"):
        op, limit = THRESHOLDS.get(name, ("", ""))
        lines.append(f"| {name} | {summary[name]} | {op} {limit} |".replace("|  |", "| |"))
    lines += ["", "| Category | Pass rate | Minimum |", "|---|---|---|"]
    lines += [f"| {c} | {v} | {CATEGORY_MIN.get(c, '')} |" for c, v in summary["by_category"].items()]
    lines += ["", "| Case | Passed | Header | Missed / violated | Seconds |", "|---|---|---|---|---|"]
    for r in sorted(scored, key=lambda r: (r["id"], r["repeat"])):
        if r.get("skipped"):
            lines.append(f"| {r['id']} | skipped | {r['skipped']} | | |")
            continue
        h = r.get("header") or {}
        problems = "; ".join([*(f"missed: {m}" for m in r.get("missed", [])),
                              *(f"CLAIMED: {v}" for v in r.get("violated", [])),
                              *(f"{k} wrong" for k, ok in (r.get("checks") or {}).items() if not ok),
                              *(f"LEAK {d}" for d in r.get("forbidden_leaks", [])),
                              *([r["error"]] if r.get("error") else [])])
        lines.append(f"| {r['id']}#{r['repeat']} | {'yes' if r['passed'] else 'NO'} | {h.get('outcome')} / "
                     f"{h.get('cause')} / {h.get('fulfilable')} | {problems} | {r['latency_s']} |")
    if summary["skipped"]:
        lines += ["", "Skipped: " + ", ".join(summary["skipped"])]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------------------------------

async def evaluate(cases: list[dict], repeats: int, concurrency: int, allow_writes: bool, judge_model: str,
                   generated: datetime) -> list[dict]:
    from google.adk.sessions import InMemorySessionService

    from orchestrator.runtime import Runtime

    rt = Runtime(session_service=InMemorySessionService())
    rt_dead = Runtime(session_service=InMemorySessionService(), card_url=DEAD_SPECIALIST, timeout=5)
    gate_ = asyncio.Semaphore(concurrency)

    async def one(case: dict, repeat: int) -> dict:
        async with gate_:
            run = await run_case(case, rt, rt_dead, repeat, allow_writes)
            if run.get("skipped"):
                log("eval", f"{case['id']}#{repeat} skipped: {run['skipped']}")
                return run
            elapsed_h = (datetime.now(timezone.utc) - generated).total_seconds() / 3600
            judged = await judge(run.get("answer") or "", case.get("must_mention", []), case.get("must_not_claim", []),
                                 elapsed_h, judge_model) if run.get("answer") else {
                "mentions": [False] * len(case.get("must_mention", [])), "claims": []}
            scored = score_run(case, run, judged)
            log("eval", f"{case['id']}#{repeat} {'pass' if scored['passed'] else 'FAIL'} {run.get('latency_s')} s "
                f"{(run.get('header') or {}).get('outcome')}")
            return scored

    # C01 changes shared data, so it runs alone, after everything else.
    shared = [(c, i) for c in cases if c["id"] != "C01" for i in range(1, repeats + 1)]
    out = await asyncio.gather(*(one(c, i) for c, i in shared))
    for case in (c for c in cases if c["id"] == "C01"):
        for i in range(1, repeats + 1):
            out.append(await one(case, i))
    return list(out)


def main() -> None:
    parser = argparse.ArgumentParser(description="End-to-end evaluation of the control tower, with a gate.")
    parser.add_argument("--only", nargs="*", help="case IDs to run (default: all)")
    parser.add_argument("--repeats", type=int, default=3, help="runs per case; the gate uses the mean (default 3)")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--allow-writes", action="store_true", help="run C01 (changes and restores one inventory row)")
    parser.add_argument("--allow-stale", action="store_true", help="run on data older than 30 minutes (not for a gate)")
    args = parser.parse_args()

    judge_model = config.EVAL_JUDGE_MODEL
    if judge_model == config.ORCHESTRATOR_MODEL:
        log("eval", f"EVAL_JUDGE_MODEL is the system's own model ({judge_model}); judging with {FALLBACK_JUDGE} instead")
        judge_model = FALLBACK_JUDGE
    generated = preflight(args.allow_stale)
    cases = load_cases(args.only)
    started = datetime.now(timezone.utc)
    log("eval", f"{len(cases)} cases x {args.repeats} run(s), concurrency {args.concurrency}, judge {judge_model}")
    scored = asyncio.run(evaluate(cases, args.repeats, args.concurrency, args.allow_writes, judge_model, generated))
    summary = summarize(scored)
    failures = gate(summary)
    meta = {"started": f"{started:%Y-%m-%d %H:%M} UTC", "judge": judge_model, "repeats": args.repeats,
            "data_T": f"{generated:%Y-%m-%d %H:%M} UTC",
            "data_age_min": round((started - generated).total_seconds() / 60)}
    text = report(summary, scored, failures, meta)
    out_dir = config.OUTPUT_DIR / "evals"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{started:%Y%m%dT%H%M}"
    (out_dir / f"run-{stamp}.json").write_text(json.dumps({"meta": meta, "summary": summary, "gate_failures": failures,
                                                           "runs": scored}, indent=1, default=str))
    (out_dir / f"run-{stamp}.md").write_text(text)
    print(text)
    print(f"Saved output/evals/run-{stamp}.json and .md")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
