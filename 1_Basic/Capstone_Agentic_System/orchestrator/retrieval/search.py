"""Search the runbooks and postmortems: the knowledge tool the orchestrator agent calls.

Built one fix at a time, each measured with `python -m evals.retrieval_eval` against the
baseline in docs/evaluation.md, and kept only if it beats it:

  1. Fetch more, group by document  - top 20 chunks, best chunk per document, then the top N.
                                      Fixes P02: one document can't fill every slot.
  2. Lexical leg                    - exact codes and IDs in the question (PAY-H205, RB-CAR-003,
                                      WX-HOLD) matched word for word. Fixes E04. Codes only, never
                                      keywords: a keyword leg made the first build worse (Gate 4).
  3. Fusion (RRF)                   - merge the dense and lexical lists by position, so neither
                                      side needs comparable scores.
  4. Rerank                         - the Ranking API (pinned model) reads the question and each
                                      candidate together; picks the section that answers it.

Rules for every leg:
  - Only the register's current versions are searched (doc_key IN the current keys, an array
    parameter: VECTOR_SEARCH rejects a JOIN). A superseded runbook can never come back.
  - Cosine distance is computed by BigQuery, next to the data (see docs/evaluation.md).
  - Errors are raised, never fail(): this runs inside the agent.

The same dense-leg SQL is in scripts/ingest_docs.vector_search (step 8's probes); search keeps
its own copy so the agent never imports the ingest script.
"""

from __future__ import annotations

import re

from common import config
from common.clients import bigquery_client

FETCH_K = 20          # chunks fetched per leg, before grouping (fix 1)
RRF_K = 60            # the usual RRF constant: a lower rank adds 1 / (RRF_K + rank)
CODE = re.compile(r"\b[A-Z]{2,}(?:-[A-Z0-9]+)+\b")   # PAY-H205, RB-CAR-003, WX-HOLD, ALLOC-E107, PM-2026-009


def current_doc_keys() -> list[str]:
    """doc_keys of the register's current versions, read at question time.

    A runbook marked superseded disappears from search at once, before any re-ingest.
    (Later: cache for ~60 s, so not every question reads the register.)
    """
    # SELECT doc_id, version FROM document_register WHERE status = 'current'
    #   -> [f"{doc_id}@v{version}", ...]


def dense_leg(query_vector: list[float], doc_keys: list[str], top_k: int = FETCH_K) -> list[dict]:
    """The top_k chunks closest to the question vector (COSINE), limited to doc_keys.

    Same SQL as scripts/ingest_docs.vector_search; returns chunk_id, doc_key, section, text, distance.
    """


def group_by_document(hits: list[dict]) -> list[dict]:
    """Fix 1: one entry per document, in order of its best chunk; each keeps its matching chunks.

    e.g. [{"doc_key": "RB-CAR-003@v4", "chunks": [hit, hit], "best_rank": 2}, ...]
    """


def codes_in(question: str) -> list[str]:
    """Fix 2: the exact codes and IDs in the question (CODE pattern), upper-cased, each once."""


def lexical_leg(codes: list[str], doc_keys: list[str], top_k: int = FETCH_K) -> list[dict]:
    """Fix 2: chunks whose text contains any of the codes word for word, limited to doc_keys.

    e.g. WHERE doc_key IN UNNEST(@doc_keys) AND REGEXP_CONTAINS(text, @pattern), ranked by how
    many of the codes a chunk contains. Empty list when the question has no codes.
    """


def rrf(*ranked_lists: list[str]) -> list[str]:
    """Fix 3: fuse ranked lists of doc_keys; each list adds 1 / (RRF_K + rank) per document."""


def rerank(question: str, candidates: list[dict]) -> list[dict]:
    """Fix 4: reorder candidates with the Ranking API (config.RANKING_MODEL, pinned).

    If the Ranking API is down, keep only candidates that matched an exact code, and never
    cache that degraded result (a first-build lesson).
    """


def search(question: str, top_n: int = config.TOP_N) -> list[dict]:
    """The question -> the top_n documents, each with the chunks that matched and why.

    Steps: current_doc_keys -> embed the question (RETRIEVAL_QUERY) -> dense_leg -> (lexical_leg)
    -> group_by_document -> (rrf) -> (rerank) -> top_n.
    """
    _ = bigquery_client                      # the client every leg uses (common/clients.py)
