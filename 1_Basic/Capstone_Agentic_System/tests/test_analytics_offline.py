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
    """Rejects any query naming bad_col at the dry run (as BigQuery does), runs the rest."""

    def __init__(self):
        self.calls = []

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


def ctx():
    return SimpleNamespace(state={})


def test_an_error_comes_back_with_what_to_fix_and_nothing_runs(fake_bq):
    r = sql_tools.run_sql("SELECT bad_col FROM v_orders", ctx())
    assert r["status"] == "error" and "Unrecognized name: bad_col" in r["message"] and "attempt 1 of 3" in r["message"]
    assert [kind for kind, _ in fake_bq.calls] == ["dry"]                    # refused at the dry run


def test_a_good_query_runs_wrapped_with_a_limit_and_returns_evidence(fake_bq):
    r = sql_tools.run_sql("SELECT warehouse_id, COUNT(*) AS n FROM v_orders GROUP BY 1", ctx())
    assert r["status"] == "ok" and r["evidence_id"].startswith("EV-SQL-") and r["data"]["rows"] == [{"warehouse_id": "WH-BOM-01", "n": 4}]
    assert fake_bq.calls[-1][1].startswith("SELECT * FROM (") and f"LIMIT {sql_tools.MAX_ROWS + 1}" in fake_bq.calls[-1][1]


def test_after_three_failed_attempts_it_must_stop(fake_bq):
    c = ctx()
    for _ in range(3):
        assert sql_tools.run_sql("SELECT bad_col FROM v_orders", c)["error_type"] == "invalid_argument"
    stop = sql_tools.run_sql("SELECT COUNT(*) FROM v_orders", c)
    assert stop["error_type"] == "policy" and "stop" in stop["message"]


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
