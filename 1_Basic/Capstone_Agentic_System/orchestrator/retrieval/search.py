"""Search the runbooks and postmortems: the knowledge tool the orchestrator agent calls.

Built one fix at a time, each measured with `python -m evals.retrieval_eval --ablation`
against the baseline in docs/evaluation.md, and kept only if it beats it:

  1. Fetch more, group by document  - top FETCH_K chunks, then one entry per document in order of
                                      its best chunk, then the top N documents. One document can't
                                      fill every slot (P02).
  2. Lexical leg                    - exact codes and IDs in the question (PAY-H205, RB-CAR-003,
                                      WX-HOLD) matched word for word (E04). Codes only, never
                                      keywords: a keyword leg made the first build worse (Gate 4).
  3. Fusion (RRF)                   - merge the dense and lexical lists by position, so neither
                                      side needs comparable scores.
  4. Rerank                         - the Ranking API (pinned model) reads the question and each
                                      candidate together. Below MIN_RELEVANCE_SCORE a document is
                                      dropped: no evidence is better than weak evidence. If the
                                      API is down, only exact-code matches are kept (degraded).

Rules for every leg:
  - Only the register's current versions are searched (doc_key IN the current keys, an array
    parameter: VECTOR_SEARCH rejects a JOIN). A superseded runbook can never come back.
  - Cosine distance is computed by BigQuery, next to the data (docs/evaluation.md).
  - Errors are raised, never fail(): this runs inside the agent.
  - Every cloud call has a time limit (BigQuery 20 s through common/bq.py, Ranking API 15 s,
    embedding MODEL_TIMEOUT_SECONDS): a stalled request fails fast instead of waiting through the
    client's own retries for ten minutes. A slow ranker degrades search; it never hangs it.

dense_leg is also what ingest's step 8 probes and the retrieval evaluation use (one vector search).
"""

from __future__ import annotations

import re
import time

from common import bq, config
from common.clients import rank_client

FETCH_K = config.TOP_K        # chunks fetched per leg, before grouping (20)
RRF_K = 60                    # the usual RRF constant: a rank r adds 1 / (RRF_K + r)
REGISTER_TTL_SECONDS = 60     # how long the current-versions list is reused
RANK_TIMEOUT_SECONDS = 15     # per Ranking API call; past it, search degrades to exact-code matches
# An exact code or ID: PAY-H205, RB-CAR-003, WX-HOLD, ALLOC-E107, PM-2026-009. Case-sensitive on
# purpose: upper-casing the question would turn ordinary words like "re-route" into "codes".
CODE = re.compile(r"\b[A-Z]{2,}(?:-[A-Z0-9]+)+\b")
DISTANCE_TYPES = ("COSINE", "DOT_PRODUCT", "EUCLIDEAN")    # what BigQuery VECTOR_SEARCH supports
CHUNK_COLUMNS = ("chunk_id", "doc_key", "doc_id", "title", "section", "text")

_current: tuple[float, list[str]] | None = None      # (read at, doc_keys)


# -----------------------------------------------------------------------------
# What may be searched
# -----------------------------------------------------------------------------

def current_doc_keys() -> list[str]:
    """doc_keys of the register's current versions, read at question time (reused for 60 s).

    A runbook marked superseded disappears from search at once, before any re-ingest.
    """
    global _current
    if _current and time.monotonic() - _current[0] < REGISTER_TTL_SECONDS:
        return _current[1]
    table = config.table_id(config.BQ_DOCUMENT_REGISTER_TABLE)
    rows = bq.run_query(f"""
        SELECT CONCAT(doc_id, '@v', version) AS doc_key FROM `{table}`
        WHERE status = 'current' ORDER BY doc_key""", [], "search")
    keys = [row["doc_key"] for row in rows]
    if not keys:
        raise RuntimeError(f"{table} lists no current documents: nothing can be searched")
    _current = (time.monotonic(), keys)
    return keys


# -----------------------------------------------------------------------------
# The two legs
# -----------------------------------------------------------------------------

def dense_leg(query_vector: list[float], doc_keys: list[str] | None, top_k: int = FETCH_K,
              distance_type: str = "COSINE") -> list[dict]:
    """The top_k chunks closest to the question vector (computed by BigQuery), within doc_keys.

    doc_keys None searches every version (only ingest's superseded probe does that, to prove the
    filter is what keeps old versions out). The filter is an array parameter, not a JOIN:
    VECTOR_SEARCH rejects a JOIN in its base query.
    """
    if distance_type not in DISTANCE_TYPES:
        raise ValueError(f"distance_type must be one of {DISTANCE_TYPES}, got {distance_type!r}")
    table = config.table_id(config.BQ_DOC_CHUNKS_TABLE)
    columns = ", ".join(CHUNK_COLUMNS)
    where = "WHERE doc_key IN UNNEST(@doc_keys)" if doc_keys is not None else ""
    sql = f"""
        SELECT {", ".join(f"base.{c}" for c in CHUNK_COLUMNS)}, distance
        FROM VECTOR_SEARCH(
          (SELECT {columns}, embedding FROM `{table}` {where}),
          'embedding',
          (SELECT @query AS embedding),
          top_k => {int(top_k)},
          distance_type => '{distance_type}')
        ORDER BY distance"""
    params = [bq.array_param("query", "FLOAT64", query_vector)]
    if doc_keys is not None:
        params.append(bq.array_param("doc_keys", "STRING", doc_keys))
    return bq.run_query(sql, params, "search")


def codes_in(question: str) -> list[str]:
    """The exact codes and IDs in the question, each once, in order."""
    return list(dict.fromkeys(CODE.findall(question or "")))


def lexical_leg(codes: list[str], doc_keys: list[str], top_k: int = FETCH_K) -> list[dict]:
    """Chunks containing any of the codes word for word, within doc_keys; most matches first.

    Each code found in the chunk text counts 3; the document's own ID among the codes adds 5
    (asking about PM-2026-009 should rank PM-2026-009 itself first). No codes: an empty list.
    """
    if not codes:
        return []
    table = config.table_id(config.BQ_DOC_CHUNKS_TABLE)
    columns = ", ".join(CHUNK_COLUMNS)
    sql = f"""
        SELECT {columns}, score FROM (
          SELECT {columns},
            (SELECT COUNT(*) FROM UNNEST(@codes) AS code WHERE STRPOS(UPPER(text), code) > 0) * 3
            + IF(doc_id IN UNNEST(@codes), 5, 0) AS score
          FROM `{table}`
          WHERE doc_key IN UNNEST(@doc_keys))
        WHERE score > 0
        ORDER BY score DESC, chunk_id
        LIMIT {int(top_k)}"""
    return bq.run_query(sql, [bq.array_param("codes", "STRING", codes), bq.array_param("doc_keys", "STRING", doc_keys)],
                        "search")


# -----------------------------------------------------------------------------
# Combining and ordering
# -----------------------------------------------------------------------------

def lexical_ranks(rows: list[dict]) -> list[int]:
    """Ranks for the lexical leg where equal scores share a rank (1, 1, 1, 4, ...).

    Many chunks contain the same code with the same score; ranking them by position would let
    an arbitrary tie-break (chunk_id order: "PM-..." before "RB-...") decide which document the
    lexical leg promotes. Measured: that tie-break made hit@1 drop from 0.80 to 0.70.
    """
    return [1 + sum(other["score"] > row["score"] for other in rows) for row in rows]


def rrf(dense: list[dict], lexical: list[dict]) -> list[dict]:
    """Reciprocal rank fusion of the two chunk lists: each list adds 1 / (RRF_K + rank) per chunk.

    Ranks, not scores, so a cosine distance and a code count never have to be compared. Tied
    lexical scores share a rank, so the dense leg decides between them. Each chunk records
    which legs found it and where, e.g. ["dense#3", "lexical#1"].
    """
    fused: dict[str, dict] = {}
    legs = (("dense", dense, range(1, len(dense) + 1)), ("lexical", lexical, lexical_ranks(lexical)))
    for leg, rows, ranks in legs:
        for rank, row in zip(ranks, rows):
            item = fused.setdefault(row["chunk_id"], {**row, "rrf": 0.0, "legs": []})
            item["rrf"] += 1.0 / (RRF_K + rank)
            item["legs"].append(f"{leg}#{rank}")
    return sorted(fused.values(), key=lambda c: (-c["rrf"], c["chunk_id"]))


def rerank(question: str, candidates: list[dict]) -> list[dict]:
    """The candidates reordered by the Ranking API (config.RANKING_MODEL, pinned), each with "relevance" 0-1.

    The ranker reads the question and each chunk together, so it can tell which section
    answers the question, not just which document is about the topic.
    """
    from google.cloud import discoveryengine_v1 as discoveryengine

    if not candidates:
        return []
    client = rank_client()
    request = discoveryengine.RankRequest(
        ranking_config=client.ranking_config_path(project=config.PROJECT_ID, location="global",
                                                  ranking_config="default_ranking_config"),
        model=config.RANKING_MODEL,
        top_n=len(candidates),
        query=question,
        records=[discoveryengine.RankingRecord(id=c["chunk_id"], title=f"{c['title']} | {c['section']}",
                                               content=c["text"][:4000]) for c in candidates])
    response = client.rank(request=request, timeout=RANK_TIMEOUT_SECONDS)
    scores = {record.id: float(record.score) for record in response.records}
    ranked = [dict(c, relevance=round(scores[c["chunk_id"]], 4)) for c in candidates if c["chunk_id"] in scores]
    return sorted(ranked, key=lambda c: (-c["relevance"], c["chunk_id"]))


def group_by_document(chunks: list[dict]) -> list[dict]:
    """One entry per document, in order of its best (first) chunk; each keeps all its chunks in order.

    e.g. [{"doc_key": "RB-CAR-003@v4", "best_rank": 2, "chunks": [chunk, chunk]}, ...]
    """
    documents: dict[str, dict] = {}
    for rank, chunk in enumerate(chunks, start=1):
        doc = documents.setdefault(chunk["doc_key"], {
            "doc_key": chunk["doc_key"], "doc_id": chunk["doc_id"], "title": chunk["title"],
            "best_rank": rank, "relevance": chunk.get("relevance"), "chunks": []})
        doc["chunks"].append(chunk)
    return list(documents.values())


# -----------------------------------------------------------------------------
# The tool
# -----------------------------------------------------------------------------

def search(question: str, top_n: int = config.TOP_N, *, lexical: bool = True, use_rerank: bool = True,
           group: bool = True, min_relevance: float | None = config.MIN_RELEVANCE_SCORE,
           query_vector: list[float] | None = None) -> dict:
    """The question -> the top_n documents, each with the chunks that matched and how.

    Returns {"documents": [...], "codes": [...], "degraded": bool, "abstained": bool}.
    The switches exist for the evaluation's ablation (each fix on its own); the agent uses the
    defaults. query_vector skips embedding the question again (the evaluation reuses it).
    """
    from orchestrator.retrieval import embeddings

    keys = current_doc_keys()
    vector = query_vector if query_vector is not None else embeddings.embed(question, embeddings.QUERY)
    codes = codes_in(question) if lexical else []

    dense = dense_leg(vector, keys, FETCH_K if group else top_n)
    chunks = rrf(dense, lexical_leg(codes, keys)) if codes else rrf(dense, [])

    degraded = False
    if use_rerank:
        try:
            chunks = rerank(question, chunks[:FETCH_K])
        except Exception:                                   # Ranking API down: degrade, never guess
            degraded = True
            chunks = [c for c in chunks if any(leg.startswith("lexical") for leg in c["legs"])]

    documents = group_by_document(chunks) if group else [
        {"doc_key": c["doc_key"], "doc_id": c["doc_id"], "title": c["title"], "best_rank": i,
         "relevance": c.get("relevance"), "chunks": [c]} for i, c in enumerate(chunks, start=1)]

    abstained = False
    if use_rerank and not degraded and min_relevance is not None:
        kept = [d for d in documents if d["relevance"] is not None and d["relevance"] >= min_relevance]
        abstained = bool(documents) and not kept
        documents = kept

    return {"documents": documents[:top_n], "codes": codes, "degraded": degraded, "abstained": abstained}
