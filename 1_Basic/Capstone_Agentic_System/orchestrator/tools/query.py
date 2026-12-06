"""The orchestrator's query helpers. The shared part (run_query, QueryFailed, param, table) lives in
common/bq.py, so the Fulfilment Specialist uses the same code without importing from orchestrator/.
Tools call query.run_query(...) through this module, so tests can replace it here."""

from __future__ import annotations

from common import config
from common.bq import QUERY_TIMEOUT_SECONDS, QueryFailed, param, run_query, table  # noqa: F401  (re-exported)


def table_loaded_at(name: str, source: str):
    """When an operational table was last written (its last load): the watermark for a feed whose
    rows carry no received time (warehouse events, change log). Raises QueryFailed like run_query."""
    rows = run_query(f"""
        SELECT TIMESTAMP_MILLIS(last_modified_time) AS loaded_at
        FROM `{config.PROJECT_ID}.{config.BQ_DATASET}.__TABLES__`
        WHERE table_id = @table""", [param("table", config.OPERATIONAL_TABLES[name])], source)
    return rows[0]["loaded_at"] if rows else None
