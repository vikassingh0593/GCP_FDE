"""Step 5 offline: the answer guard's rules, escalation validation, the forced fresh lookup, and the
whole agent loop (runtime + harness + guard + confirmation) with a scripted stand-in model. No cloud.

The six "bypass" tests are the review's six made-up answers that went through the first build's guard.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from google.genai import types

from common import config, results
from orchestrator import answer_guard as guard
from common import bq
from orchestrator.tools import escalation


def r(tool, args, result):
    return {"tool": tool, "args": args, "result": result}


def order(order_id="ORD-78421", warehouse="WH-BLR-01", status="ALLOCATION_PENDING", fresh=True, **data):
    res = results.ok("ORD", order_id, "t", {"order_id": order_id, "warehouse_id": warehouse, "status": status,
                                             "shipped": status in ("SHIPPED", "DELIVERED"), "payment_hold": False,
                                             "overdue_hours": 6.0, "status_reason_code": "ALLOC-E101", **data})
    res["freshness"] = "fresh" if fresh else "stale"
    return r("get_order", {"order_id": order_id}, res)


def tool_ok(tool, args, data, fresh=True):
    res = results.ok("X", "k", "t", data)
    res["freshness"] = "fresh" if fresh else "stale"
    return r(tool, args, res)


def answer(outcome, cause, fulfilable):
    return f"OUTCOME: {outcome}\nCAUSE: {cause}\nFULFILABLE: {fulfilable}\nANSWER: text."


# --- header -----------------------------------------------------------------------------------

def test_a_missing_header_gets_the_safe_values():
    text, h, fixes = guard.check("I think it's the weather.", [], stopped=False)
    assert h == {"outcome": "partial", "cause": "none", "fulfilable": "unknown"} and len(fixes) == 3
    assert text.startswith("OUTCOME: partial") and "CHECKED BY CODE:" in text


@pytest.mark.parametrize("outcome", ["retrieval_answer", "not_found", "clarify"])
def test_bypass_1_no_investigation_outcomes_carry_no_cause(outcome):
    _, h, _ = guard.check(answer(outcome, "inventory_shortage", "yes"), [], stopped=False)
    assert h["cause"] == "none" and h["fulfilable"] == "not_applicable"


# --- FULFILABLE (step 6 verdicts, tested now) ---------------------------------------------------

def fulfil(verdict, fresh=True, status="ok"):
    if status != "ok":
        return r("check_fulfilment", {"order_id": "ORD-78421"}, results.error("t", "timeout", "slow"))
    return tool_ok("check_fulfilment", {"order_id": "ORD-78421"}, {"verdict": verdict, "reason": "x"}, fresh)


def test_bypass_2_not_now_over_a_fresh_yes_without_a_disruption():
    _, h, _ = guard.check(answer("check_next", "none", "not_now"), [order(), fulfil("yes")], stopped=False)
    assert h["fulfilable"] == "yes"


def test_bypass_3_verdict_and_freshness_come_from_the_same_call():
    runs = [order(), fulfil("no", fresh=True), fulfil("yes", fresh=False)]      # latest call is stale
    _, h, _ = guard.check(answer("check_next", "none", "yes"), runs, stopped=False)
    assert h["fulfilable"] == "unknown"


def test_a_stock_claim_without_a_stock_check_is_unknown():
    _, h, _ = guard.check(answer("check_next", "none", "yes"), [order()], stopped=False)
    assert h["fulfilable"] == "unknown"


def test_a_failed_stock_check_makes_the_answer_partial():
    _, h, _ = guard.check(answer("check_next", "none", "no"), [order(), fulfil(None, status="error")], stopped=False)
    assert h["outcome"] == "partial" and h["fulfilable"] == "unknown"


def test_a_shipped_order_makes_no_stock_claim():
    _, h, _ = guard.check(answer("check_next", "none", "unknown"), [order(status="SHIPPED")], stopped=False)
    assert h["fulfilable"] == "not_applicable"


# --- CAUSE proof -------------------------------------------------------------------------------

def warehouse(wh, open_events, fresh=True):
    return tool_ok("get_warehouse_events", {"warehouse_id": wh}, {"warehouse_id": wh, "open_events": open_events}, fresh)


def test_bypass_4_a_disruption_at_another_warehouse_proves_nothing():
    runs = [order(warehouse="WH-BLR-01"), warehouse("WH-HYD-01", ["WHE-1053"])]
    _, h, _ = guard.check(answer("cause_named", "warehouse_disruption", "unknown"), runs, stopped=False)
    assert h["cause"] == "none" and h["outcome"] == "check_next"


def test_a_disruption_at_the_orders_warehouse_is_kept():               # the model was right: no change
    runs = [order(warehouse="WH-HYD-01"), warehouse("WH-HYD-01", ["WHE-1053"])]
    text = answer("cause_named", "warehouse_disruption", "unknown")
    assert guard.check(text, runs, stopped=False) == (text, {"outcome": "cause_named",
                                                             "cause": "warehouse_disruption",
                                                             "fulfilable": "unknown"}, [])


def comparison(pattern, wh="WH-BOM-01", fresh=True):
    return tool_ok("compare_before_after_change", {"change_id": "CHG-2311"},
                   {"warehouse_id": wh, "pattern": pattern}, fresh)


def test_bypass_5_a_stale_comparison_proves_nothing():
    runs = [order(warehouse="WH-BOM-01"), comparison("consistent_with_change", fresh=False)]
    _, h, _ = guard.check(answer("cause_named", "recent_change", "unknown"), runs, stopped=False)
    assert h["cause"] == "none"


def test_a_fresh_consistent_comparison_with_stock_confirmed_is_kept():
    runs = [order(warehouse="WH-BOM-01", status_reason_code="ALLOC-E107"), comparison("consistent_with_change"),
            fulfil("yes")]
    _, h, fixes = guard.check(answer("cause_named", "recent_change", "no_under_current_rule"), runs, stopped=False)
    assert h["cause"] == "recent_change" and fixes == []


def test_a_change_without_a_stock_check_is_not_a_cause():               # R02: the specialist was down
    runs = [order(warehouse="WH-BOM-01", status_reason_code="ALLOC-E107"), comparison("consistent_with_change"),
            fulfil(None, status="error")]
    _, h, _ = guard.check(answer("partial", "recent_change", "unknown"), runs, stopped=False)
    assert h["cause"] == "none" and h["outcome"] == "partial"


def test_stock_there_under_alloc_e107_is_no_under_current_rule():        # A06 / A07
    runs = [order(warehouse="WH-BOM-01", status_reason_code="ALLOC-E107"), fulfil("yes")]
    _, h, _ = guard.check(answer("check_next", "none", "yes"), runs, stopped=False)
    assert h["fulfilable"] == "no_under_current_rule"


def test_an_answer_with_nothing_investigated_becomes_clarify():           # SI01
    _, h, _ = guard.check(answer("answer", "none", "not_applicable"), [], stopped=False, previous_results=[])
    assert h == {"outcome": "clarify", "cause": "none", "fulfilable": "not_applicable"}


def test_bypass_6_a_follow_up_carries_no_cause():
    earlier = [order(warehouse="WH-BOM-01"), comparison("consistent_with_change"), fulfil("yes")]
    _, h, _ = guard.check(answer("answer", "recent_change", "unknown"), [], stopped=False, previous_results=earlier)
    assert h["outcome"] == "answer" and h["cause"] == "none"     # the cause belongs to the investigation


def test_cause_named_without_a_cause_and_a_failed_check():
    healthy = order(status="SHIPPED", status_reason_code=None, overdue_hours=0)
    _, h, _ = guard.check(answer("cause_named", "none", "not_applicable"), [healthy], stopped=False)
    assert h["outcome"] == "no_problem"                                     # A09 / D03
    broken = r("get_warehouse_events", {"warehouse_id": "WH-HYD-01"}, results.error("t", "timeout", "slow"))
    _, h, _ = guard.check(answer("check_next", "none", "unknown"), [order(), broken], stopped=False)
    assert h["outcome"] == "partial"                                        # A05: a check failed


def test_stock_there_during_an_open_disruption_is_not_now():
    runs = [order(warehouse="WH-HYD-01", status="PICKING"), warehouse("WH-HYD-01", ["WHE-1053"]), fulfil("yes")]
    _, h, _ = guard.check(answer("cause_named", "warehouse_disruption", "yes"), runs, stopped=False)
    assert h["fulfilable"] == "not_now" and h["cause"] == "warehouse_disruption"


def carrier(code=None, has_pickup=True, fresh=True, order_id="ORD-78433"):
    return tool_ok("get_carrier_events", {"order_id": order_id},
                   {"latest_exception_code": code, "has_pickup": has_pickup}, fresh)


def test_carrier_causes_need_this_orders_exception_code():
    shipped = order("ORD-78433", status="SHIPPED")
    _, h, _ = guard.check(answer("cause_named", "carrier_weather_hold", "not_applicable"),
                          [shipped, carrier("WX-HOLD")], stopped=False)
    assert h["cause"] == "carrier_weather_hold"
    _, h, _ = guard.check(answer("cause_named", "carrier_delay", "not_applicable"),
                          [shipped, carrier(None)], stopped=False)              # silent: no code
    assert h["cause"] == "none" and h["outcome"] == "check_next"
    _, h, _ = guard.check(answer("cause_named", "carrier_weather_hold", "not_applicable"),
                          [shipped, carrier("WX-HOLD", order_id="ORD-11111")], stopped=False)
    assert h["cause"] == "none"                                                  # another order's events


def test_payment_hold_needs_the_flag():
    _, h, _ = guard.check(answer("cause_named", "payment_hold", "unknown"), [order(payment_hold=True)], stopped=False)
    assert h["cause"] == "payment_hold"
    _, h, _ = guard.check(answer("cause_named", "payment_hold", "unknown"), [order()], stopped=False)
    assert h["cause"] == "none"


# --- OUTCOME rules -----------------------------------------------------------------------------

def test_escalate_needs_a_disagreement():
    shipped = order("ORD-78465", status="SHIPPED")
    no_pickup = r("get_carrier_events", {"order_id": "ORD-78465"}, results.not_found("CAR", "ORD-78465", "t", "none"))
    _, h, fixes = guard.check(answer("escalate", "none", "not_applicable"), [shipped, no_pickup], stopped=False)
    assert h["outcome"] == "escalate" and fixes == []                       # S9: shipped, no pickup -> keep
    picked_up = carrier(None, has_pickup=True, order_id="ORD-78468")
    _, h, _ = guard.check(answer("escalate", "none", "not_applicable"),
                          [order("ORD-78468", status="SHIPPED"), picked_up], stopped=False)
    assert h["outcome"] == "check_next"                                      # S10: picked up then silent


def test_check_next_carries_no_cause_and_a_stopped_run_is_partial():
    _, h, _ = guard.check(answer("check_next", "payment_hold", "unknown"), [order(payment_hold=True)], stopped=False)
    assert h["cause"] == "none"
    _, h, _ = guard.check(answer("cause_named", "payment_hold", "unknown"), [order(payment_hold=True)], stopped=True)
    assert h["outcome"] == "partial"


def test_no_problem_needs_an_order_that_is_not_overdue():
    _, h, _ = guard.check(answer("no_problem", "none", "unknown"), [order()], stopped=False)     # 6 h overdue
    assert h["outcome"] == "check_next"


# --- escalation: validated before the analyst is asked ------------------------------------------

STATE = {"current_order_id": "ORD-78465", "evidence_ids_seen": ["EV-ORD-ORD-78465-aaaaaa"]}


def test_a_valid_draft_keeps_only_real_evidence():
    draft, problem = escalation.validate_draft("ORD-78465", "Logistics Operations", "Shipped, no pickup.",
                                               ["ask the carrier"], ["EV-ORD-ORD-78465-aaaaaa", "EV-FAKE-x-000000"],
                                               STATE)
    assert problem is None and draft["evidence_ids"] == ["EV-ORD-ORD-78465-aaaaaa"]
    assert draft["dropped_evidence_ids"] == ["EV-FAKE-x-000000"]


@pytest.mark.parametrize("change, expected", [
    ({"order_id": "ORD-11111"}, "not the order this session investigated"),
    ({"owner_team": "Someone"}, "owner_team must be one of"),
    ({"summary": "  "}, "summary is empty"),
    ({"check_next": []}, "check_next needs at least one item"),
    ({"evidence_ids": ["EV-FAKE-x-000000"]}, "none of these evidence IDs"),
])
def test_an_invalid_draft_is_never_shown_for_confirmation(change, expected):
    args = dict(order_id="ORD-78465", owner_team="Logistics Operations", summary="s", check_next=["c"],
                evidence_ids=["EV-ORD-ORD-78465-aaaaaa"], **{})
    args.update(change)
    assert escalation.validate_draft(**args, state=STATE)[1].startswith(expected) or expected in \
        escalation.validate_draft(**args, state=STATE)[1]
    assert escalation.needs_confirmation(**args, tool_context=SimpleNamespace(state=STATE)) is False


# --- the fresh lookup is forced in code -----------------------------------------------------------

def request(*contents):
    return SimpleNamespace(contents=list(contents), config=types.GenerateContentConfig())


def ok(data):
    return {"status": "ok", "data": data}


SHIPPED_ORDER = {"order_id": "ORD-78433", "shipped": True, "status": "SHIPPED", "status_reason_code": None,
                 "overdue_hours": 3, "warehouse_id": "WH-BLR-01"}
E107_ORDER = {"order_id": "ORD-78450", "shipped": False, "status": "ALLOCATION_PENDING",
              "status_reason_code": "ALLOC-E107", "overdue_hours": 2, "warehouse_id": "WH-BOM-01"}


def test_routing_runs_the_checks_an_order_needs_with_their_arguments():
    from orchestrator.order_exception_agent.agent import required_calls

    q, done, rounds = "Investigate ORD-78450", {}, []
    replies = {"get_order": ok(E107_ORDER), "check_fulfilment": ok({"verdict": "yes"}),
               "get_recent_changes": ok({"changes": [{"change_id": "CHG-2307", "scope": "ALL", "changed_at": "2026-12-06"},
                                                     {"change_id": "CHG-2311", "scope": "WH-BOM-01", "changed_at": "2026-12-05"}]}),
               "compare_before_after_change": ok({}), "search_knowledge": ok({})}
    while calls := required_calls(q, done, None):
        rounds.append(calls)
        done.update({name: replies[name] for name, _ in calls})
    assert rounds == [
        [("get_order", {"order_id": "ORD-78450"})],
        [("check_fulfilment", {"order_id": "ORD-78450"}), ("get_recent_changes", {"scope": "WH-BOM-01"}),
         ("search_knowledge", {"question": "ALLOC-E107 allocation stock"})],
        [("compare_before_after_change", {"change_id": "CHG-2311"})]]       # the warehouse's change, not "ALL"


def test_routing_for_a_shipped_order_a_follow_up_and_a_procedure_question():
    from orchestrator.order_exception_agent.agent import required_calls

    assert required_calls("Where is ORD-78433?", {"get_order": ok(SHIPPED_ORDER)}, None) == \
        [("get_carrier_events", {"order_id": "ORD-78433"})]                 # the search waits for the carrier code
    after_carrier = {"get_order": ok(SHIPPED_ORDER), "get_carrier_events": ok({"latest_exception_code": "WX-HOLD",
                                                                              "has_pickup": True})}
    assert required_calls("Where is ORD-78433?", after_carrier, None) == \
        [("search_knowledge", {"question": "WX-HOLD carrier delay"})]
    healthy = {**SHIPPED_ORDER, "overdue_hours": 0}
    assert required_calls("Where is ORD-78433?", {"get_order": ok(healthy), "get_carrier_events": ok({})}, None) == []
    assert required_calls("How many units are reserved?", {}, "ORD-78440") == \
        [("check_fulfilment", {"order_id": "ORD-78440"})]                    # SI02: stock never from memory
    assert required_calls("How many units are reserved?", {}, None) == []
    assert required_calls("What does PAY-H205 mean?", {}, "ORD-78440") == []


def test_the_routing_plugin_runs_checks_without_a_model_call_and_stops_when_tools_are_blocked():
    from common.harness.context import RequestContext
    from common.harness.plugin import HarnessPlugin
    from common.harness.policy import ExecutionPolicy
    from common.harness.trace import InvocationTrace
    from orchestrator.order_exception_agent.agent import RoutingPlugin

    harness = HarnessPlugin("t", set())
    plugin = RoutingPlugin(harness)
    trace = InvocationTrace("t", "inv-1", RequestContext.create("u"), ExecutionPolicy.from_config())
    harness.active["inv-1"] = trace
    ctx = SimpleNamespace(invocation_id="inv-1", state={}, agent_name="order_exception_orchestrator")
    req = request(types.Content(role="user", parts=[types.Part(text="Investigate ORD-78421 again")]))
    response = asyncio.run(plugin.before_model_callback(callback_context=ctx, llm_request=req))
    call = response.content.parts[0].function_call
    assert (call.name, dict(call.args)) == ("get_order", {"order_id": "ORD-78421"})

    sub_agent = SimpleNamespace(invocation_id="inv-1", state={}, agent_name="analytics_agent")
    assert asyncio.run(plugin.before_model_callback(callback_context=sub_agent, llm_request=req)) is None

    trace.stop("TOOL_BUDGET_EXCEEDED", "x")
    assert asyncio.run(plugin.before_model_callback(callback_context=ctx, llm_request=req)) is None


# --- the whole loop: runtime + harness + guard + confirmation, scripted model -------------------

@pytest.fixture
def runtime(monkeypatch, tmp_path):
    from orchestrator.runtime import Runtime
    from tests.test_harness_offline import ScriptedLlm

    monkeypatch.setattr(config, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "TRACES_DIR", tmp_path / "traces")
    writes = []
    shipped_row = {"order_id": "ORD-78465", "order_type": "B2C", "shipping_city": "Delhi", "sku": "SKU-1",
                   "quantity": 1, "warehouse_id": "WH-DEL-01", "status": "SHIPPED", "status_reason_code": None,
                   "carrier": "Blue Dart", "tracking_number": "BD1", "placed_at": None,
                   "promised_delivery_at": None, "last_updated_at": None, "extracted_at": None, "payment_hold": False}

    def fake_query(sql, params, source):
        if "MERGE" in sql:
            writes.append({p.name: getattr(p, "value", getattr(p, "values", None)) for p in params})
            return []
        if "carrier_events" in source:
            return []                                                      # no carrier events: no pickup
        return [shipped_row]

    monkeypatch.setattr(bq, "run_query", fake_query)
    monkeypatch.setattr(escalation, "_ensure_table", lambda: None)
    from google.adk.sessions import InMemorySessionService

    rt = Runtime(session_service=InMemorySessionService())
    rt.writes = writes
    rt.use_script = lambda script: setattr(rt.app.root_agent, "model", ScriptedLlm(model="scripted", script=script))
    return rt


def esc_call(evidence):
    return {"name": "escalate_case", "args": {"order_id": "ORD-78465", "owner_team": "Logistics Operations",
                                              "summary": "Order says shipped; carrier has no pickup.",
                                              "check_next": ["ask Blue Dart for the pickup scan"],
                                              "evidence_ids": evidence}}


def run_escalation(rt, approve: bool):
    first_id = results.evidence_id("ORD", "ORD-78465")            # extracted_at None -> no source time
    # get_order and get_carrier_events are run by the routing plugin, in code; the model only drafts
    # the escalation and answers.
    script = [esc_call([first_id]),
              f"OUTCOME: escalate\nCAUSE: none\nFULFILABLE: not_applicable\nANSWER: Conflict [{first_id}]."]
    rt.use_script(script)

    async def go():
        session = await rt.create_session("analyst-test")
        turn = await rt.run_turn("analyst-test", session.id, "Why is ORD-78465 not delivered?")
        assert turn.pending_confirmation and turn.pending_confirmation["tool"] == "escalate_case"
        return await rt.confirm("analyst-test", session.id, turn.pending_confirmation["id"], approve,
                                parent_correlation_id=turn.correlation_id)

    return asyncio.run(go())


def test_an_approved_escalation_is_saved_once(runtime):
    final = run_escalation(runtime, approve=True)
    assert len(runtime.writes) == 1 and runtime.writes[0]["order_id"] == "ORD-78465"
    assert final.answer.startswith("OUTCOME: escalate")


def test_a_declined_escalation_saves_nothing_and_reads_as_declined(runtime):
    final = run_escalation(runtime, approve=False)
    assert runtime.writes == []
    outcomes = [t["outcome"] for t in final.trace["tools"]]
    assert "not_run" in outcomes or "declined" in outcomes


def test_the_request_deadline_fires_while_a_sync_tool_is_still_running(runtime, monkeypatch):
    """A sync BigQuery tool runs in the tool thread pool, so the event loop stays free and the deadline
    (asyncio.wait_for) fires on time. On the loop itself, the deadline would wait for the query to end."""
    import time as clock

    from orchestrator import runtime as runtime_module

    def slow_query(sql, params, source):
        clock.sleep(3)                                     # a BigQuery call that hangs past the deadline
        return []

    monkeypatch.setattr(bq, "run_query", slow_query)
    monkeypatch.setattr(runtime_module.config, "REQUEST_DEADLINE_SECONDS", 1)
    runtime.use_script(["never reached"])                 # the routed get_order is the slow call

    async def go():
        session = await runtime.create_session("analyst-test")
        started = clock.perf_counter()
        turn = await runtime.run_turn("analyst-test", session.id, "Why is ORD-78421 late?")
        return turn, clock.perf_counter() - started

    turn, elapsed = asyncio.run(go())
    assert turn.timed_out and elapsed < 2.5                # the deadline, not the 3 s query, ended the turn
    assert turn.answer.startswith("OUTCOME: partial")
    assert turn.trace["termination"] == "REQUEST_DEADLINE_EXCEEDED"      # abandon() still wrote the trace


def test_an_order_tool_only_sees_an_order_named_now_or_the_sessions_order():
    from orchestrator.order_exception_agent.agent import order_in_scope

    def ctx(text, current=None):
        content = types.Content(role="user", parts=[types.Part(text=text)]) if text else None
        return SimpleNamespace(user_content=content, state={"current_order_id": current} if current else {})

    tool = SimpleNamespace(name="get_order")
    assert order_in_scope(tool, {"order_id": "ORD-78421"}, ctx("Why is ORD-78421 late?")) is None
    assert order_in_scope(tool, {"order_id": "ORD-78440"}, ctx("How many reserved?", "ORD-78440")) is None
    refused = order_in_scope(tool, {"order_id": "ORD-78421"}, ctx("What was the cause for the order we just looked at?"))
    assert refused["status"] == "error" and refused["error_type"] == "policy"          # SI01: no guessing
    assert order_in_scope(SimpleNamespace(name="search_knowledge"), {"question": "x"}, ctx("hi")) is None


def test_partial_needs_a_failed_tool_or_a_stop():                           # I02: no record is a check that worked
    no_record = r("check_fulfilment", {"order_id": "ORD-78462"}, results.ok("FUL", "ORD-78462", "t", {"verdict": "unknown"}))
    _, h, _ = guard.check(answer("partial", "none", "unknown"), [order("ORD-78462"), no_record], stopped=False)
    assert h["outcome"] == "check_next"
    _, h, _ = guard.check(answer("partial", "none", "unknown"), [order(), fulfil(None, status="error")], stopped=False)
    assert h["outcome"] == "partial"                                       # a tool failed: partial stands


def test_the_first_look_at_an_order_is_an_investigation_not_a_follow_up():      # D03
    healthy = order("ORD-78402", status="SHIPPED", status_reason_code=None, overdue_hours=0)
    _, h, _ = guard.check(answer("answer", "none", "not_applicable"), [healthy], stopped=False, previous_results=[])
    assert h["outcome"] == "no_problem"
    _, h, _ = guard.check(answer("answer", "none", "not_applicable"), [healthy], stopped=False,
                          previous_results=[order("ORD-78402", status="SHIPPED")])
    assert h["outcome"] == "answer"                                    # a real follow-up stays one
