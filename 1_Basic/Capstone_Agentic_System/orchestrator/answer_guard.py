"""The answer guard: code checks the answer's header against what actually happened in the run.

The analyst acts on three lines: OUTCOME, CAUSE, FULFILABLE. A prompt rule isn't enough to keep
them honest, so this guard compares them with the run's tool results and corrects any claim the
evidence doesn't support. A correction always moves toward the safer value, rewrites the header
line, and adds "CHECKED BY CODE: ..." saying what changed and why.

Where it runs: the agent's after_model_callback (make_after_model_check). The corrected text is
what ADK saves in the session, so a reopened session and the model's next turn both read it. The
saved text is also masked there (phones, emails), before it reaches the session database.

Rules (each one is a test in tests/test_answer_guard_offline.py, plus one where the model was right):
  header
    - missing or not an allowed value                -> partial / none / unknown
    - clarify, not_found, retrieval_answer,
      analytics_answer                               -> CAUSE none, FULFILABLE not_applicable (review: these
                                                        skipped every check and let any cause through)
  the run
    - stopped by the harness, and cause_named / no_problem -> partial
    - an evidence tool failed (any tool but search and escalation) -> partial
    - cause_named with CAUSE none -> no_problem for a healthy order, else check_next
    - partial with no failed tool and no stop -> check_next (a check that worked with too little data)
  CAUSE needs its own proof, fresh, from THIS run, tied to THIS order or its warehouse:
    - carrier_weather_hold   a WX-HOLD carrier exception
    - carrier_delay          another carrier exception code (a silent carrier is not a cause)
    - warehouse_disruption   an open event at the ORDER's warehouse (review: another warehouse's
                             events were accepted)
    - recent_change          compare_before_after_change -> consistent_with_change, fresh (review:
                             a stale comparison was accepted), AND a fresh fulfilment verdict yes:
                             with ALLOC-E107 only confirmed stock makes the rule the cause
    - payment_hold           get_order -> payment_hold true
    - inventory_shortage / allocation_reserved   a fresh fulfilment verdict no, reason true_shortage /
                             reserved_stock
    - unproven cause -> none, and cause_named -> check_next
  OUTCOME
    - check_next             CAUSE none
    - escalate               needs a disagreement: shipped but the carrier has no pickup. Picked up then
                             silent agrees with the order -> check_next. Carrier not checked -> leave it
    - no_problem             the order was looked up and isn't overdue
    - answer (follow-up)     its cause must be proven in this run or the previous turn's trace
                             (review: "answer" + recent_change with nothing looked up was accepted);
                             nothing investigated at all -> clarify; CAUSE always none (the
                             cause belongs to the investigation); the session's first look at an
                             order is an investigation (no_problem or check_next), not a follow-up
  FULFILABLE
    - every stock claim must agree with the latest fresh fulfilment verdict, taken from the SAME call
      as its freshness (review: verdict from one call, "fresh" from another)
    - with a "yes" verdict: not_now needs an open disruption at the order's warehouse, and
      no_under_current_rule needs reason code ALLOC-E107 (review: not_now over a fresh yes), and
      "yes" with ALLOC-E107 becomes no_under_current_rule, and "yes" with an open disruption at the
      order's warehouse becomes not_now
    - a shipped order: not_applicable

The facts come from the harness: InvocationTrace.results holds this run's full tool results (in
memory only), and HarnessPlugin keeps the last investigation per session for follow-ups.

Open (review issue 5): numbers in the ANSWER text aren't checked yet. Until check_numbers exists,
the docs must say only the header and the citations are checked by code.
"""

from __future__ import annotations

import re
from typing import Any

from common.masking import mask_text

OUTCOMES = {"cause_named", "check_next", "escalate", "not_found", "no_problem", "partial", "clarify", "answer",
            "retrieval_answer", "analytics_answer"}
CAUSES = {"inventory_shortage", "allocation_reserved", "carrier_weather_hold", "carrier_delay", "payment_hold",
          "warehouse_disruption", "recent_change", "none"}
FULFILABLE = {"yes", "no", "not_now", "no_under_current_rule", "unknown", "not_applicable"}
NO_INVESTIGATION = {"clarify", "not_found", "retrieval_answer", "analytics_answer"}

HEADER = re.compile(r"^\s*(OUTCOME|CAUSE|FULFILABLE)\s*:\s*([A-Za-z_]+)", re.M)
LINE = {k: re.compile(rf"^\s*{k}\s*:.*$", re.M | re.I) for k in ("OUTCOME", "CAUSE", "FULFILABLE")}


STOCK_CLAIMS = {"yes", "no", "not_now", "no_under_current_rule"}
SHIPPED = {"SHIPPED", "OUT_FOR_DELIVERY", "DELIVERED"}
CHECKED_EVENT = "ANSWER_CHECKED"
EVIDENCE_OPTIONAL = {"search_knowledge", "escalate_case"}     # a failed search or a refused draft isn't missing evidence


def parse_header(answer: str) -> dict[str, str | None]:
    """{"outcome": ..., "cause": ..., "fulfilable": ...} lower-cased; None for a missing line."""
    found: dict[str, str] = {}
    for key, value in HEADER.findall(answer or ""):
        found.setdefault(key.lower(), value.strip().lower())       # the first line of each wins
    return {k: found.get(k) for k in ("outcome", "cause", "fulfilable")}


def _latest(results: list[dict], tool: str, *, status: str | None = "ok") -> dict | None:
    """The latest result of a tool in the run (optionally only with that status), or None."""
    for r in reversed(results):
        if r["tool"] == tool and (status is None or r["result"].get("status") == status):
            return r
    return None


def _fresh(r: dict | None) -> bool:
    return bool(r) and r["result"].get("freshness") == "fresh"


def facts(results: list[dict]) -> dict[str, Any]:
    """What the run proved, from its tool results. Proof is tied to the order (or its warehouse) and
    must be fresh; each fact's freshness comes from the same call as the fact itself."""
    order_r = _latest(results, "get_order")
    order = order_r["result"]["data"] if order_r else {}
    order_id = order.get("order_id")
    warehouse = order.get("warehouse_id")

    # Carrier: only this order's events count. not_found (no events at all) counts as "checked, no pickup".
    carrier_r = next((r for r in reversed(results) if r["tool"] == "get_carrier_events"
                      and r["args"].get("order_id", "").upper() == (order_id or "")
                      and r["result"].get("status") in ("ok", "not_found")), None)
    if carrier_r is None:
        carrier = None
    elif carrier_r["result"]["status"] == "not_found":
        carrier = {"has_pickup": False, "latest_exception_code": None}
    else:
        carrier = carrier_r["result"]["data"]

    # Warehouse events: only the ORDER's warehouse, only fresh.
    open_events = [e for r in results if r["tool"] == "get_warehouse_events" and r["result"].get("status") == "ok"
                   and _fresh(r) and r["result"]["data"].get("warehouse_id") == warehouse
                   for e in r["result"]["data"].get("open_events", [])]

    # Before/after: only a fresh comparison at the order's warehouse.
    patterns = [r["result"]["data"].get("pattern") for r in results
                if r["tool"] == "compare_before_after_change" and r["result"].get("status") == "ok"
                and _fresh(r) and r["result"]["data"].get("warehouse_id") == warehouse]

    # Fulfilment (check_fulfilment over A2A): the verdict and its freshness from the SAME call, the latest one.
    fulfil_r = _latest(results, "check_fulfilment", status=None)
    fulfil_ok = bool(fulfil_r) and fulfil_r["result"].get("status") == "ok"
    verdict = fulfil_r["result"]["data"] if fulfil_ok and _fresh(fulfil_r) else {}

    return {
        "order": order, "order_fresh": _fresh(order_r),
        "order_error": bool(_latest(results, "get_order", status="error")) and not order_r,
        "shipped": order.get("status") in SHIPPED or bool(order.get("shipped")),
        "carrier": carrier, "carrier_fresh": carrier_r is not None and (
            carrier_r["result"]["status"] == "not_found" or _fresh(carrier_r)),
        "warehouse_open": open_events,
        "change_patterns": patterns,
        "fulfil_tried": fulfil_r is not None, "fulfil_ok": fulfil_ok,
        "verdict": verdict.get("verdict"), "verdict_reason": verdict.get("reason"),
    }


def cause_supported(cause: str, f: dict) -> bool:
    """True when this run's facts prove the cause. An unknown cause is never supported."""
    carrier = f["carrier"] or {}
    code = carrier.get("latest_exception_code") if f["carrier_fresh"] else None
    return {
        "carrier_weather_hold": code == "WX-HOLD",
        "carrier_delay": bool(code),                                   # a silent carrier has no code
        "warehouse_disruption": bool(f["warehouse_open"]),
        # ALLOC-E107 means "no eligible warehouse under the rule": only with stock confirmed there can
        # the rule be the cause (without the stock check it may be a shortage).
        "recent_change": "consistent_with_change" in f["change_patterns"] and f["verdict"] == "yes",
        "payment_hold": f["order_fresh"] and bool(f["order"].get("payment_hold")),
        "inventory_shortage": f["verdict"] == "no" and f["verdict_reason"] == "true_shortage",
        "allocation_reserved": f["verdict"] == "no" and f["verdict_reason"] == "reserved_stock",
        "none": True,
    }.get(cause, False)


def check(answer: str, results: list[dict], *, stopped: bool,
          previous_results: list[dict] | None = None) -> tuple[str, dict, list[str]]:
    """(corrected answer text, corrected header, fixes like "CAUSE recent_change -> none: why")."""
    h = parse_header(answer)
    original = dict(h)
    fixes: list[str] = []

    def fix(field: str, value: str, why: str) -> None:
        if h.get(field) != value:
            fixes.append(f"{field.upper()} {h.get(field) or 'missing'} -> {value}: {why}")
            h[field] = value

    # 1. The header itself.
    if h["outcome"] not in OUTCOMES:
        fix("outcome", "partial", "no valid OUTCOME line")
    if h["cause"] not in CAUSES:
        fix("cause", "none", "no valid CAUSE line")
    if h["fulfilable"] not in FULFILABLE:
        fix("fulfilable", "unknown", "no valid FULFILABLE line")

    # 2. No investigation: nothing can have been proven about an order.
    if h["outcome"] in NO_INVESTIGATION:
        fix("cause", "none", f"{h['outcome']} names no cause")
        fix("fulfilable", "not_applicable", f"{h['outcome']} makes no stock claim")
        return _rewrite(answer, h, fixes)

    # 3. The evidence: this run's, plus the earlier run it continues (a confirmation reply) or, for a
    #    one-fact follow-up that looked nothing up, the session's last investigation.
    own_order = any(r["tool"] == "get_order" for r in results)
    evidence = list(previous_results or []) + list(results) if (previous_results and not own_order) else list(results)
    f = facts(evidence)

    # An "answer" (a follow-up) with nothing investigated in this run or this session can't be one:
    # there is no order to answer about, so ask which order.
    if h["outcome"] == "answer" and not any(r["result"].get("status") == "ok" for r in evidence):
        fix("outcome", "clarify", "nothing was investigated in this session, so there is no order to answer about")
        fix("cause", "none", "clarify names no cause")
        fix("fulfilable", "not_applicable", "clarify makes no stock claim")
        return _rewrite(answer, h, fixes)

    # 4. The run itself.
    if stopped and h["outcome"] in ("cause_named", "no_problem"):
        fix("outcome", "partial", "the harness stopped this investigation before it finished")
    if f["order_error"] and h["outcome"] in ("cause_named", "no_problem", "check_next"):
        fix("outcome", "partial", "the order lookup failed")
    failed = sorted({r["tool"] for r in results if r["result"].get("status") == "error"} - EVIDENCE_OPTIONAL)
    if failed and h["outcome"] in ("cause_named", "no_problem", "check_next"):
        fix("outcome", "partial", f"{', '.join(failed)} failed, so the evidence is incomplete")
    # partial means a tool failed or the run was stopped. "No inventory record" or a stale snapshot is a
    # check that worked with too little data: that is check_next.
    if (original["outcome"] == "partial" and h["outcome"] == "partial" and not stopped
            and not any(r["result"].get("status") == "error" for r in results)):
        fix("outcome", "check_next", "no tool failed and the run wasn't stopped: the checks worked, the data isn't enough")
    if f["fulfil_tried"] and not f["fulfil_ok"]:
        if h["outcome"] in ("cause_named", "no_problem", "check_next"):
            fix("outcome", "partial", "the fulfilment check failed")
        fix("fulfilable", "unknown", "the fulfilment check failed, so stock is not confirmed")

    # 5. CAUSE needs its own proof.
    if h["cause"] != "none" and not cause_supported(h["cause"], f):
        fix("cause", "none", f"nothing fresh in this investigation proves {original['cause']}")
        if h["outcome"] == "cause_named":
            fix("outcome", "check_next", "the named cause was not proven")

    # 6. OUTCOME rules.
    if h["outcome"] == "cause_named" and h["cause"] == "none":
        healthy = (f["order"] and not f["order"].get("status_reason_code") and not (f["order"].get("overdue_hours") or 0) > 0
                   and not (f["carrier"] or {}).get("latest_exception_code") and not (f["carrier"] or {}).get("silent"))
        fix("outcome", "no_problem" if healthy else "check_next",
            "cause_named needs a cause; " + ("nothing is wrong with the order" if healthy else "none was proven"))
    if h["outcome"] == "answer" and own_order and not previous_results:
        # The first question about an order in this session looked it up: an investigation, not a follow-up.
        healthy = (f["order"] and not f["order"].get("status_reason_code") and not (f["order"].get("overdue_hours") or 0) > 0
                   and not (f["carrier"] or {}).get("latest_exception_code") and not (f["carrier"] or {}).get("silent"))
        fix("outcome", "no_problem" if healthy else "check_next",
            "the first question about this order is an investigation, not a follow-up")
    if h["outcome"] == "answer" and h["cause"] != "none":
        fix("cause", "none", "a one-fact follow-up carries no cause; the cause belongs to the investigation")
    if h["outcome"] == "escalate" and f["shipped"] and f["carrier"] is not None and f["carrier"].get("has_pickup"):
        fix("outcome", "cause_named" if h["cause"] != "none" else "check_next",
            "the order and the carrier agree the parcel was picked up; nothing disagrees")
    if h["outcome"] == "check_next" and h["cause"] != "none":
        fix("cause", "none", "check_next means the evidence does not confirm a cause")
    if h["outcome"] == "no_problem" and (not f["order"] or (f["order"].get("overdue_hours") or 0) > 0):
        fix("outcome", "check_next", "the order was not looked up, or it is overdue")

    # 7. FULFILABLE: a shipped order makes no stock claim; a stock claim needs a fresh verdict.
    if f["order"] and f["shipped"]:
        fix("fulfilable", "not_applicable", "the order has already shipped")
    elif h["fulfilable"] in STOCK_CLAIMS:
        v = f["verdict"]
        if v is None:
            fix("fulfilable", "unknown", "no successful, fresh fulfilment check in this investigation")
        elif v == "no" and h["fulfilable"] != "no":
            fix("fulfilable", "no", "the fulfilment check says the stock doesn't cover the order")
        elif v == "yes" and h["fulfilable"] == "no":
            fix("fulfilable", "yes", "the fulfilment check says the stock covers the order")
        elif v == "yes" and h["fulfilable"] == "yes" and f["order"].get("status_reason_code") == "ALLOC-E107":
            fix("fulfilable", "no_under_current_rule", "stock is there, but reason code ALLOC-E107 makes the order "
                                                       "ineligible under the current allocation rule")
        elif v == "yes" and h["fulfilable"] == "yes" and f["warehouse_open"]:
            fix("fulfilable", "not_now", "stock is there, but the warehouse has an open disruption: it can't ship now")
        elif v == "yes" and h["fulfilable"] == "not_now" and not f["warehouse_open"]:
            fix("fulfilable", "yes", "stock covers the order and no open disruption at its warehouse was found")
        elif (v == "yes" and h["fulfilable"] == "no_under_current_rule"
              and f["order"].get("status_reason_code") != "ALLOC-E107"):
            fix("fulfilable", "yes", "stock covers the order and its reason code isn't the allocation rule (ALLOC-E107)")
        elif v in ("unknown", "not_applicable"):
            fix("fulfilable", v, f"the fulfilment check verdict is {v}")
    elif h["fulfilable"] == "not_applicable" and f["order"]:
        fix("fulfilable", "unknown", "the order exists and hasn't shipped, so its stock question applies")

    return _rewrite(answer, h, fixes)


def _rewrite(answer: str, h: dict, fixes: list[str]) -> tuple[str, dict, list[str]]:
    """Put the corrected header into the text and say what changed, right after the FULFILABLE line."""
    if not fixes:
        return answer, h, []
    text = answer or ""
    missing = []
    for field in ("outcome", "cause", "fulfilable"):
        line = f"{field.upper()}: {h[field]}"
        if LINE[field.upper()].search(text):
            text = LINE[field.upper()].sub(line, text, count=1)
        else:
            missing.append(line)
    if missing:
        text = "\n".join(missing) + "\n" + text
    note = "CHECKED BY CODE: " + "; ".join(fixes)
    at = LINE["FULFILABLE"].search(text)
    text = text[:at.end()] + "\n" + note + text[at.end():]
    return text, h, fixes


def answer_text(content) -> str:
    """The answer text of a model response: the text parts, thought parts left out."""
    parts = (getattr(content, "parts", None) or [])
    return "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False))


def make_after_model_check(harness):
    """The agent's after_model_callback, bound to the harness (to read this run's trace)."""
    from google.genai import types

    def after_model(callback_context, llm_response):
        content = getattr(llm_response, "content", None)
        parts = (content.parts if content else None) or []
        if getattr(llm_response, "partial", False) or any(getattr(p, "function_call", None) for p in parts):
            return None                                     # a tool call or a streamed piece, not the answer
        text = answer_text(content)
        trace = harness.trace_for(callback_context.invocation_id)
        if not text.strip() or trace is None:
            return None
        request = trace.request
        previous = (harness.results_of(request.parent_correlation_id) if request.parent_correlation_id
                    else harness.session_investigation(request.session_id))
        checked, _, fixes = check(text.strip(), trace.results, stopped=trace.stopped, previous_results=previous)
        trace.add_event(CHECKED_EVENT, fixes=fixes)
        # Masked here, before ADK saves the event: the session database and anything replayed from it
        # never hold a phone number or an email (review: sensitive text reached the session DB).
        final = mask_text(checked)
        if not fixes and final == text.strip():
            return None
        kept = [p for p in parts if getattr(p, "thought", False)]
        llm_response.content = types.Content(role=content.role or "model", parts=kept + [types.Part(text=final)])
        return llm_response

    return after_model
