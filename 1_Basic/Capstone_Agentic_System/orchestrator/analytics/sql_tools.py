"""run_sql: the analytics sub-agent's only tool. Every query is checked in code before it runs.

    1. validate     one statement, a SELECT (WITH and UNION allowed), parsed by sqlglot (BigQuery dialect);
                    every table is one of the views (orchestrator/analytics/views.py), in our dataset;
                    no DML, no DDL, no scripting. A rule in the prompt can be talked around; this can't.
    2. dry run      BigQuery checks names, columns and types, and how many bytes it would scan,
                    without running it or billing it (over MAX_BYTES: refused)
    3. run          wrapped in SELECT * FROM (...) LIMIT, billed bytes capped, the 20 s time limit
    4. result       rows (masked, dates as ISO text), the SQL, an evidence ID and freshness

Self-correction: a failure at step 1, 2 or 3 comes back as an error result whose message says what
was wrong (BigQuery's own message, without project paths or job IDs): the sub-agent reads it, fixes
the query and calls run_sql again. BigQuery names an unknown column but never says which ones exist,
so for "Unrecognized name" the message also lists the real columns of the views the query used, read
from BigQuery's table metadata (free, and true even when the instruction's schema is out of date).

At most MAX_FAILURES failed queries per analyst message, however many times the orchestrator calls the
sub-agent: the count is kept in session state with the request's correlation ID (temp: state can't do
it: ADK drops temp: keys from the events a nested run passes back, so each call started again at 0;
found live, 8 queries in one turn). After that run_sql refuses, and the sub-agent says the question
couldn't be answered.

A look at the data is not an answer: SELECT * with a LIMIT and no filter, grouping or aggregate (what a
stuck model runs to see the columns) comes back marked as a look, so code doesn't write the sub-agent's
reply from it; the model goes on to write the query that answers. Found live: such a probe became the
reply, and the orchestrator got one sample row as the result. The harness counts every attempt like any tool call.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from decimal import Decimal

from common import bq, config, results
from common.masking import mask
from orchestrator.analytics.views import VIEWS

SOURCE = "bigquery:analytics"
MAX_ROWS = 200
MAX_BYTES = 100 * 1024 * 1024          # 100 MB scanned at most
MAX_FAILURES = 3                       # failed queries per analyst message; then run_sql refuses
FAILURES_KEY = "analytics_sql_failures"  # {"request": correlation ID, "count": n}; see the docstring
LOOK_ROWS = 10                         # SELECT * ... LIMIT <= this, nothing else: a look, not an answer


def validate(sql: str) -> tuple[str | None, str | None]:
    """(clean SQL, None) or (None, what's wrong). Pure code: nothing is sent anywhere."""
    import sqlglot
    from sqlglot import exp

    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        return None, "the query is empty"
    try:
        statements = [s for s in sqlglot.parse(sql, read="bigquery") if s is not None]
    except sqlglot.errors.ParseError as exc:
        return None, f"not valid BigQuery SQL: {str(exc).splitlines()[0][:200]}"
    if len(statements) != 1:
        return None, f"exactly one statement is allowed, got {len(statements)}"
    statement = statements[0]
    if not isinstance(statement, (exp.Select, exp.SetOperation)):
        return None, f"only a SELECT is allowed (read-only), got {type(statement).__name__.upper()}"
    if any(statement.find_all(exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter,
                              exp.Command)):
        return None, "only a SELECT is allowed (read-only)"
    ctes = {cte.alias for cte in statement.find_all(exp.CTE)}
    for table in statement.find_all(exp.Table):
        if table.name in ctes and not table.db:
            continue
        if table.name not in VIEWS:
            return None, f"{table.name} can't be queried: use only these views: {', '.join(VIEWS)}"
        if (table.db and table.db != config.BQ_DATASET) or (table.catalog and table.catalog != config.PROJECT_ID):
            return None, f"{table.sql(dialect='bigquery')}: use the view name alone, e.g. FROM v_orders"
    return sql, None


def is_look(sql: str) -> bool:
    """SELECT * FROM one view with a small LIMIT and no WHERE, GROUP BY or aggregate: a look at a few
    rows to see the columns, not a query that answers a question."""
    import sqlglot
    from sqlglot import exp

    statement = sqlglot.parse_one(sql, read="bigquery")
    if not isinstance(statement, exp.Select) or not statement.is_star or statement.args.get("with"):
        return False
    limit = statement.args.get("limit")
    size = limit.expression if limit is not None else None
    return (isinstance(size, exp.Literal) and size.is_int and int(size.this) <= LOOK_ROWS
            and not statement.args.get("where") and not statement.args.get("group")
            and not statement.find(exp.AggFunc))


def request_id(tool_context) -> str:
    """The analyst message this call belongs to: the trusted context's correlation ID, the same in the
    orchestrator and in every nested run of the sub-agent (they share the run config)."""
    from common.harness.context import from_metadata

    run_config = getattr(tool_context, "run_config", None)
    context = from_metadata(getattr(run_config, "custom_metadata", None))
    return context.correlation_id if context else "no-request"


def failures_so_far(tool_context) -> tuple[str, int]:
    request = request_id(tool_context)
    saved = tool_context.state.get(FAILURES_KEY) or {}
    return request, int(saved.get("count") or 0) if saved.get("request") == request else 0


def clean_error(exc: Exception) -> str:
    """BigQuery's message, which the model needs to fix the query, without project paths or job IDs."""
    message = getattr(exc, "message", None) or str(exc)
    message = message.replace(f"{config.PROJECT_ID}:", "").replace(f"{config.PROJECT_ID}.", "")
    message = re.sub(r"(Location|Job ID):\s*\S+", "", message)
    message = re.sub(r"https?://\S+", "", message)
    message = re.sub(r"^\s*(\d{3}\s+)?(GET|POST)\s*:?\s*", "", message)          # "400 POST <url>: ..."
    return " ".join(message.split())[:300]


def column_hint(client, sql: str) -> str:
    """The columns that really exist in the views the query uses, from BigQuery's table metadata (no
    query, nothing billed). "" when they can't be read: the error message alone still goes back."""
    import sqlglot
    from google.api_core import exceptions as api
    from sqlglot import exp

    used = sorted({t.name for t in sqlglot.parse_one(sql, read="bigquery").find_all(exp.Table) if t.name in VIEWS})
    found = []
    for name in used:
        try:
            found.append(f"{name}: {', '.join(field.name for field in client.get_table(config.table_id(name)).schema)}")
        except api.GoogleAPICallError:
            continue
    return f" Columns that exist: {'; '.join(found)}." if found else ""


def _plain(value):
    if isinstance(value, (datetime, date)):
        return results.iso(value) if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def run_sql(sql: str, tool_context) -> dict:
    """Run one read-only BigQuery SELECT over the analytics views and return its rows.

    Use only the views v_orders, v_inventory, v_carrier_events, v_warehouse_events and v_change_log,
    by name alone (FROM v_orders). If the result is an error, read its message, fix the query and
    call run_sql again; after 3 failed attempts, stop and say the question couldn't be answered.

    Args:
        sql: one BigQuery Standard SQL SELECT statement.
    """
    from google.api_core import exceptions as api
    from google.cloud import bigquery

    from common.clients import bigquery_client

    request, failed = failures_so_far(tool_context)
    if failed >= MAX_FAILURES:
        return results.error(SOURCE, "policy", f"{MAX_FAILURES} queries failed for this question: stop, and say "
                                               "it couldn't be answered with a working query.")

    def failure(error_type: str, message: str) -> dict:
        tool_context.state[FAILURES_KEY] = {"request": request, "count": failed + 1}
        return results.error(SOURCE, error_type, f"{message} Fix the query and call run_sql again (failed "
                                                 f"attempt {failed + 1} of {MAX_FAILURES}).")

    sql, problem = validate(sql)
    if problem:
        return failure("invalid_argument", f"Query refused: {problem}.")
    wrapped = f"SELECT * FROM (\n{sql}\n) LIMIT {MAX_ROWS + 1}"
    dataset = bigquery.DatasetReference(config.PROJECT_ID, config.BQ_DATASET)
    client = bigquery_client()

    try:
        dry = client.query(wrapped, job_config=bigquery.QueryJobConfig(
            dry_run=True, use_query_cache=False, default_dataset=dataset))
    except api.GoogleAPICallError as exc:
        message = clean_error(exc)
        hint = column_hint(client, sql) if "Unrecognized name" in message else ""
        return failure("invalid_argument", f"BigQuery rejected the query: {message}.{hint}")
    if (dry.total_bytes_processed or 0) > MAX_BYTES:
        return failure("invalid_argument", f"the query would scan {dry.total_bytes_processed:,} bytes "
                                           f"(limit {MAX_BYTES:,}): filter or aggregate more.")
    try:
        rows = [dict(row) for row in client.query(wrapped, job_config=bigquery.QueryJobConfig(
            use_query_cache=False, default_dataset=dataset, maximum_bytes_billed=MAX_BYTES)).result(
            timeout=bq.QUERY_TIMEOUT_SECONDS)]
    except (api.DeadlineExceeded, TimeoutError):
        return failure("timeout", f"the query took longer than {bq.QUERY_TIMEOUT_SECONDS} s: simplify it.")
    except api.GoogleAPICallError as exc:
        return failure("invalid_argument", f"BigQuery failed running the query: {clean_error(exc)}.")

    truncated = len(rows) > MAX_ROWS
    rows = [{k: _plain(v) for k, v in row.items()} for row in rows[:MAX_ROWS]]
    try:
        loaded = bq.table_loaded_at("orders", SOURCE)          # the data's age, for freshness
    except bq.QueryFailed:
        loaded = None
    key = hashlib.sha256(sql.encode()).hexdigest()[:10]
    return results.ok("SQL", key, SOURCE, {
        "sql": sql, "columns": list(rows[0]) if rows else [], "rows": mask(rows), "row_count": len(rows),
        "truncated": truncated, "bytes_scanned": dry.total_bytes_processed,
        "look": is_look(sql),
        "note": ("A look at a few rows, not an answer: now write the query that answers the question."
                 if is_look(sql) else f"Only the first {MAX_ROWS} rows." if truncated else "All rows.")},
        feed="orders", source_time=loaded)
