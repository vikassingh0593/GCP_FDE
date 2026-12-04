"""orchestrator/retrieval/search.py and evals/retrieval_eval.py: the pure parts, no cloud.

The legs and the reranker call BigQuery and the Ranking API; their effect is measured by
`python -m evals.retrieval_eval --ablation`. Here: code extraction, tie-aware lexical ranks,
fusion, grouping by document, and the evaluation's matching and scoring.
"""

from __future__ import annotations

from evals.retrieval_eval import matches, score, summarize
from orchestrator.retrieval.search import codes_in, group_by_document, lexical_ranks, rrf


def chunk(chunk_id: str, doc_key: str, **extra) -> dict:
    return {"chunk_id": chunk_id, "doc_key": doc_key, "doc_id": doc_key.split("@")[0], "title": "t",
            "section": "s", "text": "x", **extra}


def test_codes_in_finds_codes_and_ids_once_and_ignores_ordinary_words():
    question = "What does PAY-H205 mean? See RB-CAR-003, WX-HOLD and PAY-H205 again; can we re-route?"
    assert codes_in(question) == ["PAY-H205", "RB-CAR-003", "WX-HOLD"]      # "re-route" is not a code
    assert codes_in("parcel stuck because of heavy rain") == []


def test_lexical_ranks_give_equal_scores_the_same_rank():
    rows = [{"score": 8}, {"score": 3}, {"score": 3}, {"score": 3}, {"score": 1}]
    assert lexical_ranks(rows) == [1, 2, 2, 2, 5]


def test_rrf_lets_the_dense_leg_decide_between_lexical_ties():
    # Both chunks contain the code (tied lexical score); the lexical list happens to put the
    # postmortem first (alphabetical). The dense leg ranks the runbook first, so it must win.
    dense = [chunk("RB-ALLOC-002@v3#2", "RB-ALLOC-002@v3"), chunk("PM-2026-017@v1#1", "PM-2026-017@v1")]
    lexical = [chunk("PM-2026-017@v1#1", "PM-2026-017@v1", score=3), chunk("RB-ALLOC-002@v3#2", "RB-ALLOC-002@v3", score=3)]
    fused = rrf(dense, lexical)
    assert [c["chunk_id"] for c in fused] == ["RB-ALLOC-002@v3#2", "PM-2026-017@v1#1"]
    assert fused[0]["legs"] == ["dense#1", "lexical#1"]


def test_rrf_with_one_leg_keeps_its_order():
    dense = [chunk("a#1", "A@v1"), chunk("b#1", "B@v1")]
    assert [c["chunk_id"] for c in rrf(dense, [])] == ["a#1", "b#1"]


def test_group_by_document_keeps_one_entry_per_document_in_best_chunk_order():
    chunks = [chunk("PM-1@v1#1", "PM-1@v1"), chunk("PM-1@v1#2", "PM-1@v1"), chunk("RB-1@v4#3", "RB-1@v4"),
              chunk("PM-1@v1#3", "PM-1@v1")]
    docs = group_by_document(chunks)
    assert [d["doc_key"] for d in docs] == ["PM-1@v1", "RB-1@v4"]                # P02: the runbook gets a slot
    assert [d["best_rank"] for d in docs] == [1, 3]
    assert len(docs[0]["chunks"]) == 3


def test_matches_uses_the_version_only_when_the_answer_key_gives_one():
    assert matches("RB-CAR-003@v4", "RB-CAR-003")
    assert matches("RB-ALLOC-002@v3", "RB-ALLOC-002@v3")
    assert not matches("RB-ALLOC-002@v2", "RB-ALLOC-002@v3")


def test_score_and_summarize_rank_leaks_and_metrics():
    case = {"id": "P05", "category": "paraphrase", "expected_docs": ["RB-ALLOC-002@v3"],
            "forbidden_docs": ["RB-ALLOC-002@v2"]}
    hit = score(case, ["RB-WH-005@v3", "RB-ALLOC-002@v3"])
    leak = score(case, ["RB-ALLOC-002@v2"])
    assert hit["rank"] == 2 and hit["leaked"] == []
    assert leak["rank"] is None and leak["leaked"] == ["RB-ALLOC-002@v2"]
    s = summarize([hit, leak])
    assert s["hit@1"] == 0 and s["hit@k"] == 0.5 and s["mrr"] == 0.25 and s["leaks"] == 1
