"""The analytics sub-agent offline: SQL checked in code, BigQuery errors fed back for correction, the
attempt limit, the reply written by code, and the whole loop inside the orchestrator (scripted models)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from google.api_core import exceptions as api
from google.genai import types

from common import bq, config
from orchestrator.analytics import agent as analytics, sql_tools


# --- validation: pure code --------------------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT status, COUNT(*) AS n FROM v_orders GROUP BY status",
    "WITH d AS (SELECT * FROM v_orders WHERE is_delayed) SELECT warehouse_id, COUNT(*) FROM d GROUP BY 1",
    "SELECT carrier FROM v_carrier_events UNION ALL SELECT carrier FROM v_orders",
    "select count(*) from v_orders;",
])
def test_read_only_selects_over_the_views_pass(sql):
    assert sql_tools.validate(sql)[1] is None


@pytest.mark.parametrize("sql, problem", [
    ("DELETE FROM v_orders WHERE TRUE", "only a SELECT"),
    ("UPDATE v_orders SET status = 'X' WHERE TRUE", "only a SELECT"),
    ("SELECT 1; DROP TABLE v_orders", "exactly one statement"),
    ("SELECT * FROM orders", "can't be queried"),                                   # the base table: PII
    ("SELECT * FROM INFORMATION_SCHEMA.TABLES", "can't be queried"),
    ("SELECT * FROM `another-project.other.v_orders`", "use the view name alone"),
    ("SELEC broken", "only a SELECT"),                                              # not even a statement
    ("", "empty"),
])
def test_anything_else_is_refused_before_it_reaches_bigquery(sql, problem):
    assert problem in sql_tools.validate(sql)[1]


def test_bigquery_errors_keep_the_message_but_not_the_project_or_job():
    exc = api.BadRequest(f"Unrecognized name: delay_hours at [2:8] in {config.PROJECT_ID}.x Job ID: abc123 Location: US")
    message = sql_tools.clean_error(exc)
    assert "Unrecognized name: delay_hours at [2:8]" in message
    assert config.PROJECT_ID not in message and "abc123" not in message


# --- run_sql with a stand-in BigQuery --------------------------------------------------------------

class FakeJob:
    def __init__(self, rows):
        self.rows, self.total_bytes_processed = rows, 1024

    def result(self, timeout=None):
        return self.rows


class FakeBigQuery:
    """Rejects any query naming bad_col at the dry run (as BigQuery does), runs the rest; table metadata
    for the column hint."""

    def __init__(self):
        self.calls = []

    def get_table(self, table_id):
        self.calls.append(("metadata", table_id))
        return SimpleNamespace(schema=[SimpleNamespace(name=n) for n in ("order_id", "warehouse_id", "status")])

    def query(self, sql, job_config=None):
        self.calls.append(("dry" if job_config.dry_run else "run", sql))
        if "bad_col" in sql:
            raise api.BadRequest("Unrecognized name: bad_col at [2:8]")
        return FakeJob([{"warehouse_id": "WH-BOM-01", "n": 4}])


@pytest.fixture
def fake_bq(monkeypatch, tmp_path):
    client = FakeBigQuery()
    import common.clients as clients

    monkeypatch.setattr(clients, "bigquery_client", lambda: client)
    monkeypatch.setattr(bq, "table_loaded_at", lambda name, source: None)
    monkeypatch.setattr(config, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "TRACES_DIR", tmp_path / "traces")
    return client


def ctx(state=None, request=None):
    """A tool context: shared state (one session) and the request's trusted context."""
    metadata = {"correlation_id": request, "user": "analyst-a"} if request else {}
    return SimpleNamespace(state={} if state is None else state, run_config=SimpleNamespace(custom_metadata=metadata))


def test_an_error_comes_back_with_what_to_fix_and_nothing_runs(fake_bq):
    r = sql_tools.run_sql("SELECT bad_col FROM v_orders", ctx())
    assert r["status"] == "error" and "Unrecognized name: bad_col" in r["message"] and "failed attempt 1 of 3" in r["message"]
    assert [kind for kind, _ in fake_bq.calls] == ["dry", "metadata"]        # refused at the dry run


def test_an_unknown_column_comes_back_with_the_columns_that_exist(fake_bq):
    # BigQuery names the bad column but never the good ones; with a stale schema the model can't fix
    # the query without them, so they're read from the view's metadata (no query, nothing billed).
    r = sql_tools.run_sql("SELECT bad_col FROM v_orders", ctx())
    assert "Columns that exist: v_orders: order_id, warehouse_id, status." in r["message"]
    assert [kind for kind, _ in fake_bq.calls] == ["dry", "metadata"]
    assert fake_bq.calls[1][1].endswith(".v_orders")


def test_a_good_query_runs_wrapped_with_a_limit_and_returns_evidence(fake_bq):
    r = sql_tools.run_sql("SELECT warehouse_id, COUNT(*) AS n FROM v_orders GROUP BY 1", ctx())
    assert r["status"] == "ok" and r["evidence_id"].startswith("EV-SQL-") and r["data"]["rows"] == [{"warehouse_id": "WH-BOM-01", "n": 4}]
    assert fake_bq.calls[-1][1].startswith("SELECT * FROM (") and f"LIMIT {sql_tools.MAX_ROWS + 1}" in fake_bq.calls[-1][1]


def test_after_three_failed_queries_it_must_stop(fake_bq):
    c = ctx()
    for _ in range(3):
        assert sql_tools.run_sql("SELECT bad_col FROM v_orders", c)["error_type"] == "invalid_argument"
    stop = sql_tools.run_sql("SELECT COUNT(*) FROM v_orders", c)
    assert stop["error_type"] == "policy" and "stop" in stop["message"]


def test_failures_are_counted_per_analyst_message_and_successes_dont_count(fake_bq):
    session = {}                                              # one session, two analyst messages
    first = ctx(session, "corr-1")
    sql_tools.run_sql("SELECT bad_col FROM v_orders", first)
    assert sql_tools.run_sql("SELECT COUNT(*) AS n FROM v_orders", first)["status"] == "ok"   # not a failure
    sql_tools.run_sql("SELECT bad_col FROM v_orders", first)
    sql_tools.run_sql("SELECT bad_col FROM v_orders", first)
    assert sql_tools.run_sql("SELECT COUNT(*) AS n FROM v_orders", first)["error_type"] == "policy"
    assert sql_tools.run_sql("SELECT COUNT(*) AS n FROM v_orders", ctx(session, "corr-2"))["status"] == "ok"


@pytest.mark.parametrize("sql, look", [
    ("SELECT * FROM v_orders LIMIT 1", True),
    ("select * from v_orders limit 10", True),
    ("SELECT * FROM v_orders LIMIT 50", False),                  # a list the analyst may have asked for
    ("SELECT * FROM v_orders WHERE is_delayed LIMIT 5", False),  # filtered: an answer
    ("SELECT * FROM v_orders", False),
    ("SELECT warehouse_id FROM v_orders LIMIT 1", False),
    ("SELECT COUNT(*) FROM v_orders LIMIT 1", False),
])
def test_a_look_at_a_few_rows_is_told_apart_from_an_answer(sql, look):
    assert sql_tools.is_look(sql) is look


def test_code_never_writes_the_reply_from_a_look(fake_bq):
    look = sql_tools.run_sql("SELECT * FROM v_orders LIMIT 1", ctx())
    assert look["data"]["look"] and "not an answer" in look["data"]["note"]
    contents = [types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
        name="run_sql", response=look))])]
    assert analytics.reply_from_result(contents) is None       # the model goes on to the real query


def test_the_reply_after_success_is_written_by_code_and_after_an_error_the_model_corrects(fake_bq):
    ok = sql_tools.run_sql("SELECT warehouse_id, COUNT(*) AS n FROM v_orders GROUP BY 1", ctx())
    error = sql_tools.run_sql("SELECT bad_col FROM v_orders", ctx())

    def contents(result):
        return [types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
            name="run_sql", response=result))])]

    reply = analytics.reply_from_result(contents(ok))
    assert ok["evidence_id"] in reply and '"n": 4' in reply and "```sql" in reply
    assert analytics.reply_from_result(contents(error)) is None


# --- the whole loop inside the orchestrator --------------------------------------------------------

def test_the_sub_agent_corrects_its_query_and_the_answer_can_cite_its_evidence(fake_bq):
    from google.adk.sessions import InMemorySessionService

    from orchestrator.runtime import Runtime
    from tests.test_harness_offline import ScriptedLlm

    rt = Runtime(session_service=InMemorySessionService())
    sub_agent = next(t.agent for t in rt.app.root_agent.tools if getattr(t, "name", "") == "analytics_agent")
    sub_agent.model = ScriptedLlm(model="s", script=[
        {"name": "run_sql", "args": {"sql": "SELECT warehouse_id, bad_col FROM v_orders"}},          # rejected
        {"name": "run_sql", "args": {"sql": "SELECT warehouse_id, COUNT(*) AS n FROM v_orders GROUP BY 1"}}])
    evidence = {}

    class Orchestrator(ScriptedLlm):
        async def generate_content_async(self, llm_request, stream=False):
            if self.calls == 0:
                self.calls += 1
                yield type(self).response({"name": "analytics_agent", "args": {"request": "pending by warehouse?"}})
                return
            text = "".join(p.function_response.response.get("result", "") for c in llm_request.contents
                           for p in c.parts or [] if getattr(p, "function_response", None))
            evidence["seen"] = text
            ev = text.split("[", 1)[1].split("]", 1)[0]
            yield type(self).response("OUTCOME: analytics_answer\nCAUSE: none\nFULFILABLE: not_applicable\n"
                                      f"ANSWER: WH-BOM-01 has 4 [{ev}].")

        @staticmethod
        def response(step):
            from google.adk.models.llm_response import LlmResponse
            part = (types.Part(function_call=types.FunctionCall(name=step["name"], args=step["args"]))
                    if isinstance(step, dict) else types.Part(text=step))
            return LlmResponse(content=types.Content(role="model", parts=[part]))

    rt.app.root_agent.model = Orchestrator(model="o")

    async def go():
        s = await rt.create_session("analyst-a")
        return await rt.run_turn("analyst-a", s.id, "How many orders are pending, by warehouse?")

    turn = asyncio.run(go())
    assert [kind for kind, sql in fake_bq.calls if "bad_col" in sql] == ["dry"]           # the bad query never ran
    assert "Query result [EV-SQL-" in evidence["seen"] and "```sql" in evidence["seen"]   # the reply written by code
    assert turn.header["outcome"] == "analytics_answer"
    assert turn.trace["invalid_citations"] == []                    # the sub-agent's evidence counts in the parent
    assert [t["tool"] for t in turn.trace["tools"]] == ["analytics_agent"]      # the text reply is recorded too


def test_the_sub_agent_gets_a_question_never_sql():
    # Found live: the orchestrator wrote its own SELECT over a base table and sent it as the request.
    from orchestrator.order_exception_agent.agent import analytics_request

    tool = SimpleNamespace(name="analytics_agent")
    ctx_ = SimpleNamespace(user_content=types.Content(role="user", parts=[types.Part(text="How many orders per reason code?")]))
    sql = {"request": "SELECT reason_code, COUNT(*) FROM `orders` GROUP BY 1"}
    assert analytics_request(tool, sql, ctx_) is None and sql["request"] == "How many orders per reason code?"
    follow_up = {"request": "How many delayed orders are there by carrier?"}        # a rewritten question stays
    analytics_request(tool, follow_up, ctx_)
    assert follow_up["request"] == "How many delayed orders are there by carrier?"
    other = {"request": "SELECT 1 FROM x"}                                           # other tools: untouched
    analytics_request(SimpleNamespace(name="get_order"), other, ctx_)
    assert other["request"] == "SELECT 1 FROM x"


def test_the_failure_cap_holds_across_calls_of_the_sub_agent(fake_bq):
    # Found live: temp: state is dropped from the events a nested run passes back, so each call of the
    # sub-agent started at 0 failures (8 queries in one turn). The count now lives in session state.
    from google.adk.sessions import InMemorySessionService

    from orchestrator.runtime import Runtime
    from tests.test_harness_offline import ScriptedLlm

    bad = {"name": "run_sql", "args": {"sql": "SELECT bad_col FROM v_orders"}}
    rt = Runtime(session_service=InMemorySessionService())
    sub_agent = next(t.agent for t in rt.app.root_agent.tools if getattr(t, "name", "") == "analytics_agent")
    sub_agent.model = ScriptedLlm(model="s", script=[bad, bad, "Couldn't.", bad, "Couldn't.", bad, "Couldn't."])
    asks = [{"name": "analytics_agent", "args": {"request": f"How many orders, try {i}?"}} for i in (1, 2, 3)]
    rt.app.root_agent.model = ScriptedLlm(model="o", script=[*asks, "OUTCOME: analytics_answer\nCAUSE: none\n"
                                                                   "FULFILABLE: not_applicable\nANSWER: Couldn't."])

    async def go():
        s = await rt.create_session("analyst-a")
        return await rt.run_turn("analyst-a", s.id, "How many orders are there?")

    asyncio.run(go())
    # 4 bad queries proposed over 3 calls of the sub-agent; the 4th was refused before BigQuery.
    assert sum(1 for kind, sql in fake_bq.calls if kind == "dry" and "bad_col" in sql) == 3
