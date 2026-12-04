"""Retrieval evaluation: does search find the right documents for the golden questions?

Run from Capstone_Agentic_System/, after `python -m scripts.ingest_docs`:

    python -m evals.retrieval_eval                       # cosine (what search uses)
    python -m evals.retrieval_eval --distance all        # compare COSINE, DOT_PRODUCT, EUCLIDEAN
    python -m evals.retrieval_eval --top-k 10
    python -m evals.retrieval_eval --ablation            # search: baseline, then each fix on top

The answer key is data/golden_questions.jsonl: the exact-ID and paraphrase cases (10), each with
the documents that must come back (expected_docs) and the ones that must never come back
(forbidden_docs, e.g. a superseded runbook version). Each question goes through the same
vector search as step 8 of ingest, limited to the register's current versions.

Metrics, over the questions:
  hit@1   the right document is first
  hit@k   the right document is in the top k
  MRR     mean of 1/rank (0 when not found): how high, on average
  leaks   questions that returned a forbidden document; must be 0

--ablation runs orchestrator/retrieval/search.py in four configurations, each adding one fix:
the baseline (vector only, top 5 chunks), + fetch 20 and group by document, + lexical leg (RRF),
+ rerank (with the relevance threshold). A fix is kept only if it beats the row above it.

An expected document without a version ("RB-CAR-003") matches any version; with one
("RB-ALLOC-002@v3") only that version. Results are a measurement, not a gate: write the
numbers down, and keep a change (distance, dimension, lexical leg, reranker) only if it
beats them.
"""

from __future__ import annotations

import argparse
import json

from common import config
from common.clients import bigquery_client
from common.utils import log
from scripts.ingest_docs import DISTANCE_TYPES, read_register, vector_search

CATEGORIES = ("exact_id", "paraphrase")         # the golden cases that test retrieval on its own


def load_cases() -> list[dict]:
    """The retrieval cases from the golden set, in file order."""
    with open(config.GOLDEN_QUESTIONS_FILE, encoding="utf-8") as f:
        cases = [json.loads(line) for line in f if line.strip()]
    return [case for case in cases if case["category"] in CATEGORIES]


def matches(doc_key: str, expected: str) -> bool:
    """'RB-ALLOC-002@v3' matches only that version; 'RB-CAR-003' matches any version of it."""
    return doc_key == expected if "@v" in expected else doc_key.split("@")[0] == expected


def documents(hits: list[dict]) -> list[str]:
    """Chunks -> documents, each once, in order of first appearance (several chunks share a document)."""
    return list(dict.fromkeys(hit["doc_key"] for hit in hits))


def score(case: dict, docs: list[str]) -> dict:
    """Rank of the first expected document (None if absent), and any forbidden document returned."""
    rank = next((i for i, doc in enumerate(docs, start=1)
                 if any(matches(doc, expected) for expected in case["expected_docs"])), None)
    leaked = [doc for doc in docs if any(matches(doc, f) for f in case.get("forbidden_docs") or [])]
    return {"id": case["id"], "category": case["category"], "rank": rank, "leaked": leaked, "docs": docs}


def summarize(results: list[dict]) -> dict:
    """hit@1, hit@k, MRR and leak count over all results."""
    n = len(results)
    return {
        "questions": n,
        "hit@1": sum(r["rank"] == 1 for r in results) / n,
        "hit@k": sum(r["rank"] is not None for r in results) / n,
        "mrr": sum(1 / r["rank"] for r in results if r["rank"]) / n,
        "leaks": sum(bool(r["leaked"]) for r in results),
    }


def evaluate(bq, cases: list[dict], current: list[str], vectors: dict[str, list[float]],
             distance_type: str, top_k: int) -> list[dict]:
    """Every case through vector search; the question vectors are embedded once, shared by all distances."""
    results = []
    for case in cases:
        hits = vector_search(bq, case["question"], current, top_k=top_k,
                             distance_type=distance_type, query_vector=vectors[case["id"]])
        results.append(score(case, documents(hits)))
    return results


ABLATION = [   # (name, search() switches): each row adds one fix to the row above
    ("0 baseline: vector, top 5 chunks", {"lexical": False, "use_rerank": False, "group": False}),
    ("1 + fetch 20, group by document", {"lexical": False, "use_rerank": False, "group": True}),
    ("2 + lexical leg (RRF)", {"lexical": True, "use_rerank": False, "group": True}),
    ("3 + rerank (min relevance)", {"lexical": True, "use_rerank": True, "group": True}),
]


def evaluate_search(cases: list[dict], vectors: dict[str, list[float]], switches: dict, top_n: int) -> list[dict]:
    """Every case through search.search() with one configuration; the question vectors are reused."""
    from orchestrator.retrieval import search

    results = []
    for case in cases:
        out = search.search(case["question"], top_n=top_n, query_vector=vectors[case["id"]], **switches)
        docs = list(dict.fromkeys(doc["doc_key"] for doc in out["documents"]))
        result = score(case, docs)
        result["note"] = "abstained" if out["abstained"] else ("degraded" if out["degraded"] else "")
        results.append(result)
    return results


def report(distance_type: str, top_k: int, results: list[dict]) -> dict:
    """One line per question, then the summary line. Returns the summary."""
    print(f"\n{distance_type}, top {top_k}")
    for r in results:
        mark = "LEAK" if r["leaked"] else ("ok" if r["rank"] == 1 else ("low" if r["rank"] else "MISS"))
        print(f"  {r['id']:4} {r['category']:10} rank {r['rank'] or '-':>2}  {mark:4}  {r['docs']}"
              + (f"  leaked {r['leaked']}" if r["leaked"] else "") + (f"  ({r['note']})" if r.get("note") else ""))
    s = summarize(results)
    log("ok" if s["leaks"] == 0 else "FAIL",
        f"{distance_type}: hit@1 {s['hit@1']:.2f}, hit@{top_k} {s['hit@k']:.2f}, MRR {s['mrr']:.3f}, "
        f"leaks {s['leaks']} ({s['questions']} questions)")
    return s


def main() -> None:
    from orchestrator.retrieval import embeddings

    parser = argparse.ArgumentParser(description="Score retrieval on the golden exact-ID and paraphrase questions.")
    parser.add_argument("--distance", default="COSINE", choices=[*DISTANCE_TYPES, "all"],
                        help="distance type for VECTOR_SEARCH, or 'all' to compare them (default COSINE)")
    parser.add_argument("--top-k", type=int, default=5, help="chunks (or documents, with --ablation) per question")
    parser.add_argument("--ablation", action="store_true",
                        help="run search.search(): the baseline, then each fix on top of the one before")
    args = parser.parse_args()

    bq = bigquery_client()
    print(f"project {config.PROJECT_ID} | table {config.table_id(config.BQ_DOC_CHUNKS_TABLE)} | "
          f"{config.EMBEDDING_MODEL} at {config.EMBEDDING_DIMENSION}")

    cases = load_cases()
    current = [row["doc_key"] for row in read_register(bq) if row["status"] == "current"]
    vectors = {case["id"]: embeddings.embed(case["question"], embeddings.QUERY) for case in cases}
    log("ok", f"{len(cases)} questions ({', '.join(CATEGORIES)}), {len(current)} current documents searched")

    summaries = {}
    if args.ablation:
        for name, switches in ABLATION:
            summaries[name] = report(name, args.top_k, evaluate_search(cases, vectors, switches, args.top_k))
    else:
        for distance_type in (DISTANCE_TYPES if args.distance == "all" else (args.distance,)):
            summaries[distance_type] = report(distance_type, args.top_k,
                                              evaluate(bq, cases, current, vectors, distance_type, args.top_k))

    if len(summaries) > 1:
        width = max(len(name) for name in summaries)
        print(f"\n{'':{width}} {'hit@1':>6} {'hit@' + str(args.top_k):>6} {'MRR':>6} {'leaks':>6}")
        for name, s in summaries.items():
            print(f"{name:{width}} {s['hit@1']:6.2f} {s['hit@k']:6.2f} {s['mrr']:6.3f} {s['leaks']:6}")


if __name__ == "__main__":
    main()
