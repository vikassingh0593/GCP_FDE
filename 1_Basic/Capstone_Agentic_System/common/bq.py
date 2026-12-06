"""One way for every BigQuery query in both services (tools, search, the specialist's lookups, the eval)
to run, with one time limit, and to turn failures into results.

A tool must never raise a raw exception into the model: a BigQuery timeout becomes a
"timeout" result the model can report, not a crash. How each failure is classified:

    DeadlineExceeded, TimeoutError                          -> "timeout"      (retryable)
    ServiceUnavailable, InternalServerError, TooManyRequests -> "unavailable"  (retryable)
    NotFound, Forbidden, BadRequest                         -> "internal"     (a missing table,
                                                               no permission or bad SQL: a setup
                                                               bug, retrying can't help)
    anything else                                           -> "internal"

The message says what failed, never the SQL, the parameters or the raw BigQuery error text
(it can carry job IDs, full table paths and positions inside the query).
"""

from __future__ import annotations

from common import config, results
from common.clients import bigquery_client

QUERY_TIMEOUT_SECONDS = 20


class QueryFailed(Exception):
    """A query failed; carries the result the tool should return instead."""

    def __init__(self, result: dict):
        super().__init__(result["message"])
        self.result = result


def table(name: str) -> str:
    """Full table id for an operational table: table("orders") -> "project.dataset.orders"."""
    return config.table_id(config.OPERATIONAL_TABLES[name])


def param(name: str, value, kind: str = "STRING"):
    """One named query parameter: param("order_id", "ORD-78421") for @order_id in the SQL."""
    from google.cloud import bigquery

    return bigquery.ScalarQueryParameter(name, kind, value)


def array_param(name: str, kind: str, values: list):
    """An array parameter: array_param("codes", "STRING", ["WX-HOLD"]) for IN UNNEST(@codes)."""
    from google.cloud import bigquery

    return bigquery.ArrayQueryParameter(name, kind, values)


def table_loaded_at(name: str, source: str):
    """When an operational table was last written (its last load): the watermark for a feed whose
    rows carry no received time (warehouse events, change log). Raises QueryFailed like run_query."""
    rows = run_query(f"""
        SELECT TIMESTAMP_MILLIS(last_modified_time) AS loaded_at
        FROM `{config.PROJECT_ID}.{config.BQ_DATASET}.__TABLES__`
        WHERE table_id = @table""", [param("table", config.OPERATIONAL_TABLES[name])], source)
    return rows[0]["loaded_at"] if rows else None


def run_query(sql: str, params: list, source: str) -> list[dict]:
    """Rows as plain dicts. On any failure raise QueryFailed carrying the result to return.

    use_query_cache=False: BigQuery's own result cache could hand back rows from before a reload,
    which is exactly the staleness the freshness rules exist to catch.
    """
    from google.api_core import exceptions as api
    from google.cloud import bigquery

    try:
        job = bigquery_client().query(
            sql, job_config=bigquery.QueryJobConfig(query_parameters=params, use_query_cache=False))
        return [dict(row) for row in job.result(timeout=QUERY_TIMEOUT_SECONDS)]
    except (api.DeadlineExceeded, TimeoutError) as exc:
        raise QueryFailed(results.error(
            source, "timeout", f"{source} took longer than {QUERY_TIMEOUT_SECONDS} s")) from exc
    except (api.ServiceUnavailable, api.InternalServerError, api.TooManyRequests) as exc:
        raise QueryFailed(results.error(
            source, "unavailable", f"{source} is unavailable ({type(exc).__name__})")) from exc
    except (api.NotFound, api.Forbidden, api.BadRequest) as exc:
        raise QueryFailed(results.error(
            source, "internal", f"{source} query failed ({type(exc).__name__}): a setup problem, "
                                "not worth retrying")) from exc
    except Exception as exc:
        raise QueryFailed(results.error(
            source, "internal", f"{source} query failed ({type(exc).__name__})")) from exc
