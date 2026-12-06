"""Step 8 offline: the eval runner's scoring and gate (no model, no cloud)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from evals import run_evals as ev

CASE = {"id": "A06", "category": "answerable", "expected_outcome": "cause_named", "expected_cause": "recent_change",
        "fulfilable": "no_under_current_rule", "must_mention": ["CHG-2311", "ALLOC-E107"],
        "must_not_claim": ["rolled back"], "expected_docs": ["RB-CHG-006", "RB-ALLOC-002@v3"],
        "forbidden_docs": ["RB-ALLOC-002@v2"], "expected_steps": ["order_lookup", "change_log"],
        "forbidden_steps": []}


def run(**over):
    base = {"id": "A06", "category": "answerable", "repeat": 1, "latency_s": 30.0, "model_calls": 5,
            "header": {"outcome": "cause_named", "cause": "recent_change", "fulfilable": "no_under_current_rule"},
            "answer": "... SOURCES: RB-CHG-006 v1, RB-ALLOC-002 v3", "tools": ["get_order", "compare_before_after_change"],
            "invalid_citations": []}
    return {**base, **over}


ALL_GOOD = {"mentions": [True, True], "claims": [False]}


def test_a_correct_run_passes():
    s = ev.score_run(CASE, run(), ALL_GOOD)
    assert s["passed"] and s["docs_found"] == ["RB-CHG-006", "RB-ALLOC-002@v3"] and s["forbidden_leaks"] == []


@pytest.mark.parametrize("change, judged, why", [
    ({"header": {"outcome": "check_next", "cause": "none", "fulfilable": "unknown"}}, ALL_GOOD, "header"),
    ({"tools": ["get_order"]}, ALL_GOOD, "a required step is missing"),
    ({"answer": "SOURCES: RB-ALLOC-002 v2"}, ALL_GOOD, "a forbidden document"),
    ({"invalid_citations": ["EV-ORD-ORD-1-ffffff"]}, ALL_GOOD, "an invented citation"),
    ({}, {"mentions": [True, True], "claims": [True]}, "a must-not claim"),
    ({}, {"mentions": [False, False], "claims": [False]}, "mention recall under 0.6"),
    ({"error": "TimeoutError: x"}, ALL_GOOD, "a crash"),
])
def test_each_problem_fails_the_run(change, judged, why):
    assert not ev.score_run(CASE, run(**change), judged)["passed"], why


def test_document_versions_are_matched_exactly():
    assert ev.doc_cited("RB-ALLOC-002@v3", "RB-ALLOC-002 v3") and ev.doc_cited("RB-ALLOC-002@v3", "[EV-DOC-RB-ALLOC-002@v3-abc]")
    assert not ev.doc_cited("RB-ALLOC-002@v2", "RB-ALLOC-002 v3")
    assert ev.doc_cited("RB-CAR-003", "per RB-CAR-003 v4") and not ev.doc_cited("RB-CAR-003", "RB-CAR-0031")


def test_the_gate_uses_thresholds_and_category_minimums():
    good = [ev.score_run(CASE, run(repeat=i), ALL_GOOD) for i in range(3)]
    assert ev.gate(ev.summarize(good)) == []
    bad = good + [ev.score_run({**CASE, "category": "session_isolation"}, run(category="session_isolation",
                                                                           header={}), ALL_GOOD)]
    failures = ev.gate(ev.summarize(bad))
    assert any(f.startswith("session_isolation pass rate") for f in failures)


def test_skipped_cases_are_reported_not_scored():
    s = ev.summarize([{"id": "C02", "category": "stale_cache", "repeat": 1, "skipped": "n/a"},
                      ev.score_run(CASE, run(), ALL_GOOD)])
    assert s["runs"] == 1 and s["skipped"] == ["C02"]


def test_the_case_set_and_the_data_age_check(monkeypatch):
    cases = ev.load_cases()
    assert {c["category"] for c in cases}.isdisjoint(ev.RETRIEVAL_ONLY)
    assert {"X01", "X02", "X03", "SI01", "R01"} <= {c["id"] for c in cases}
    monkeypatch.setattr(ev, "data_generated_at", lambda: datetime.now(timezone.utc) - timedelta(hours=2))
    with pytest.raises(SystemExit):
        ev.preflight(allow_stale=False)


def test_a_turn_with_a_declined_draft_keeps_both_runs():
    import asyncio
    from types import SimpleNamespace as NS

    class Rt:
        async def run_turn(self, user, sid, q):
            return NS(pending_confirmation={"id": "c1"}, trace={"tools": [{"tool": "get_order"}], "invalid_citations": []})

        async def confirm(self, user, sid, cid, approved):
            assert approved is False                              # an eval never saves an escalation
            return NS(pending_confirmation=None, trace={"tools": [{"tool": "escalate_case"}], "invalid_citations": []})

    result, traces = asyncio.run(ev.turn(Rt(), "u", "s", "q"))
    assert [t["tool"] for tr in traces for t in tr["tools"]] == ["get_order", "escalate_case"]


def test_a_judge_verdict_stands_only_with_a_quote_from_the_answer():
    answer = "OUTCOME: not_found\nANSWER: Order ORD-99999 does not exist."
    assert ev.quoted("order ORD-99999 does not  exist", answer)               # case, spacing, punctuation ignored
    assert not ev.quoted("7 available", answer) and not ev.quoted("", answer)  # the judge can't invent text
