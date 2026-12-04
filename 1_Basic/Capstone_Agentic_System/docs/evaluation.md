# Evaluation results

Numbers that decide design choices. Each change to chunking, embedding or search is kept only if it beats the row above it.

## Retrieval baseline (2026-12-04)

`python -m evals.retrieval_eval --distance all`: the 10 exact-ID and paraphrase golden questions, vector search only (no lexical leg, no reranker), filtered to the register's current versions. Index: 54 section chunks, gemini-embedding-001 at 768 dimensions.

| Distance | hit@1 | hit@5 | MRR | Forbidden leaks |
|---|---|---|---|---|
| COSINE | 0.80 | 0.90 | 0.850 | 0 |
| DOT_PRODUCT | 0.80 | 0.90 | 0.850 | 0 |
| EUCLIDEAN | 0.80 | 1.00 | 0.900 | 0 |
| COSINE, top 10 chunks | 0.80 | 1.00 | 0.900 | 0 |

**Decision: keep cosine.** The three distances rank almost identically here: every vector has nearly the same length (measured about 0.57 to 0.59, not 1), so dividing by the length changes little. Euclidean's better hit@5 is one chunk at the edge of the top 5 (P02), not a better measure: cosine with 10 chunks finds the same document at the same rank. Cosine stays because it ignores vector length by definition, so it stays safe if the lengths ever vary.

**The two misses are the baseline search must beat:**

| Question | What happened | What should fix it |
|---|---|---|
| E04 "What does PAY-H205 mean?" | The postmortem PM-2025-052 (about credit holds) ranks above the runbook RB-PAY-004 that defines the code | A lexical leg that matches exact codes and IDs; a reranker |
| P02 "A parcel is stuck at a sorting centre because of heavy rain" | PM-2025-041 (a weather-hold incident) fills 4 of the top 5 chunks, pushing RB-CAR-003 out | Fetch more chunks (10-20) and group them by document before cutting to the top 5; a reranker |

Forbidden leaks are 0: RB-ALLOC-002 v2 never comes back for E01, P01 or P05, because search keeps only the register's current versions.

**Not measured yet:** 3,072 dimensions (needs an experiment table; the first build found no gain at ~3x the search time).
