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
the query and calls run_sql again. At most MAX_ATTEMPTS per question; after that it must stop and
say the question couldn't be answered. The harness counts every attempt like any tool call.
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
MAX_ATTEMPTS = 3                       # per question; the sub-agent stops after that
ATTEMPTS_KEY = "temp:sql_attempts"     # temp: state lives for one request only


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


def clean_error(exc: Exception) -> str:
    """BigQuery's message, which the model needs to fix the query, without project paths or job IDs."""
    message = getattr(exc, "message", None) or str(exc)
    message = message.replace(f"{config.PROJECT_ID}:", "").replace(f"{config.PROJECT_ID}.", "")
    message = re.sub(r"(Location|Job ID):\s*\S+", "", message)
    message = re.sub(r"https?://\S+", "", message)
    message = re.sub(r"^\s*(\d{3}\s+)?(GET|POST)\s*:?\s*", "", message)          # "400 POST <url>: ..."
    return " ".join(message.split())[:300]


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

    attempts = int(tool_context.state.get(ATTEMPTS_KEY) or 0) + 1
    tool_context.state[ATTEMPTS_KEY] = attempts
    if attempts > MAX_ATTEMPTS:
        return results.error(SOURCE, "policy", f"{MAX_ATTEMPTS} attempts used: stop, and say the question couldn't "
                                               "be answered with a working query.")
    fix = f" Fix the query and call run_sql again (attempt {attempts} of {MAX_ATTEMPTS})."

    sql, problem = validate(sql)
    if problem:
        return results.error(SOURCE, "invalid_argument", f"Query refused: {problem}.{fix}")
    wrapped = f"SELECT * FROM (\n{sql}\n) LIMIT {MAX_ROWS + 1}"
    dataset = bigquery.DatasetReference(config.PROJECT_ID, config.BQ_DATASET)
    client = bigquery_client()

    try:
        dry = client.query(wrapped, job_config=bigquery.QueryJobConfig(
            dry_run=True, use_query_cache=False, default_dataset=dataset))
    except api.GoogleAPICallError as exc:
        return results.error(SOURCE, "invalid_argument", f"BigQuery rejected the query: {clean_error(exc)}.{fix}")
    if (dry.total_bytes_processed or 0) > MAX_BYTES:
        return results.error(SOURCE, "invalid_argument", f"the query would scan {dry.total_bytes_processed:,} bytes "
                                                         f"(limit {MAX_BYTES:,}): filter or aggregate more.{fix}")
    try:
        rows = [dict(row) for row in client.query(wrapped, job_config=bigquery.QueryJobConfig(
            use_query_cache=False, default_dataset=dataset, maximum_bytes_billed=MAX_BYTES)).result(
            timeout=bq.QUERY_TIMEOUT_SECONDS)]
    except (api.DeadlineExceeded, TimeoutError):
        return results.error(SOURCE, "timeout", f"the query took longer than {bq.QUERY_TIMEOUT_SECONDS} s: simplify it.{fix}")
    except api.GoogleAPICallError as exc:
        return results.error(SOURCE, "invalid_argument", f"BigQuery failed running the query: {clean_error(exc)}.{fix}")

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
        "note": f"Only the first {MAX_ROWS} rows." if truncated else "All rows."},
        feed="orders", source_time=loaded)
