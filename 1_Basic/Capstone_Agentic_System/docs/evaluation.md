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

## Search fixes, one at a time (2026-12-04)

`python -m evals.retrieval_eval --ablation`: `orchestrator/retrieval/search.py` with each fix added to the row above, top 5 documents.

| Configuration | hit@1 | hit@5 | MRR | Leaks | What changed |
|---|---|---|---|---|---|
| 0 baseline: vector, top 5 chunks | 0.80 | 0.90 | 0.850 | 0 | E04 rank 2, P02 missed |
| 1 + fetch 20, group by document | 0.80 | **1.00** | 0.900 | 0 | P02 found (rank 2): one postmortem can no longer fill every slot |
| 2 + lexical leg (RRF), ties share a rank | **0.90** | 1.00 | **0.950** | 0 | E04 rank 1: the exact code finds the runbook that defines it |
| 3 + rerank (min relevance 0.3) | 0.90 | 1.00 | 0.950 | 0 | P02 to rank 1, but P03 to rank 2 (a postmortem above RB-WH-005) |
| 3b rerank, no lexical leg | 0.90 | 1.00 | 0.950 | 0 | the same as 3 |

**A bug the ablation caught:** the first version of the lexical leg ranked chunks with the same score by `chunk_id`, so "PM-..." sorted before "RB-..." and an arbitrary postmortem got lexical rank 1. Fix 2 then **lowered** hit@1 to 0.70 (E01, E02). Equal scores now share a rank (`search.lexical_ranks`), so the dense leg decides between them; fix 2 then raised hit@1 to 0.90.

**Decisions:**
- **Keep fix 1 and fix 2:** each beats the row above.
- **Rerank: kept, but unproven on this set.** It doesn't beat row 2 here: it fixes P02 and breaks P03, and it makes the lexical leg redundant (3 = 3b). It stays for what these 10 questions don't measure: its relevance score lets search **abstain** when nothing in the documents answers the question (`MIN_RELEVANCE_SCORE`), and it costs ~0.3 s per question. Next: add questions whose answer is *not* in the documents, to measure abstaining, and revisit P03.

