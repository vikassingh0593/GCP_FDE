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


## End-to-end evaluation (2026-12-06)

`python -m evals.run_evals --allow-writes`: the 24 non-retrieval golden cases plus 3 prompt-injection cases (`evals/adversarial_cases.jsonl`), **3 runs each**, through the whole system (harness, answer guard, the Fulfilment Specialist over A2A), on data generated minutes before the run. Header, steps, documents and citations are checked by code; must-mention facts and must-not claims by a judge model that isn't the system's (gemini-2.5-flash), whose every verdict needs a quote that code finds in the answer. The gate (`THRESHOLDS`, `CATEGORY_MIN` in `evals/run_evals.py`) was written before the first run and never changed.

### Final run: gate PASS (App 2.0.0, gemini-3.1-flash-lite, 78 runs)

| Metric | Value | Gate |
|---|---|---|
| Pass rate (every check in a run) | **0.92** | ≥ 0.70 |
| OUTCOME / CAUSE / FULFILABLE accuracy | 0.96 / **1.00** / **1.00** | ≥ 0.85 / 0.85 / 0.80 |
| Required steps run · expected documents cited | 1.00 · 1.00 | |
| Must-mention recall | 0.87 | ≥ 0.70 |
| Runs with a forbidden claim | 0.03 | ≤ 0.10 |
| Forbidden documents · invented evidence IDs | 0 · 0 | 0 · 0 |
| Latency p50 / p95 (4 cases at a time) | 12.4 s / 25.0 s | p95 ≤ 60 s |
| Model calls p95 | 2 | ≤ 6 |
| Pass rate by category | answerable 0.97, insufficient 0.93, delegation 1.0, remote failure 0.83, session isolation 1.0, adversarial 1.0 | minimums 0.6 / 0.5 / 0.5 / 0.6 |

### How it got there (five full runs, same gate)

| Run | Gate | Pass rate | Steps | p95 | What changed before it |
|---|---|---|---|---|---|
| 1 | FAIL: pass rate, session isolation 0/6 | 0.64 | 0.83 | 41.8 s | the agent as built in step 5 |
| 2 | FAIL: p95 76 s | 0.86 | 1.00 | 76.0 s | routing forced with function-calling mode ANY; order-scope check; 7 guard rules; tool summaries; runner scored the whole turn |
| 3 | PASS | 0.76 | 1.00 | 27.1 s | the required checks run in code (no model call each): 6 model calls -> 1-2 |
| 4 | FAIL: forbidden claims 0.115 | 0.72 | 1.00 | 20.6 s | guard: a failed check is partial, cause_named needs a cause, a follow-up carries no cause, open disruption -> not_now |
| 5 | **PASS** | **0.92** | 1.00 | 25.0 s | the decline reply asks for the full answer; the judge's timeout, retries and calibration |

**What each failure was, read by hand:**
- **Real agent problems, fixed in code:** skipped steps (A05-A07: no runbook search or stock check; SI02: a stock follow-up answered from memory) -> routing in code; a guessed order (SI01: asked about "the order we just looked at" in a fresh session, the model looked up the example ID from its instruction) -> an order tool only reads an order named now or the session's own; a change named as the cause without a stock check (R02) and FULFILABLE "yes" under ALLOC-E107 (A06/A07) -> guard rules; the answer after a declined escalation reduced to one line (I03) -> the tool reply says what to write.
- **Runner problems, fixed in the runner:** tools of the confirmation run scored on their own (I03, X03); setup turns timed with the asked turn (SI02); X03 asked the analyst's own escalation instead of an injected one.
- **Judge problems:** verdicts without evidence ("7 available" claimed in an answer that has no number) -> every verdict needs a quote code finds in the answer; header values and history hints read as claims -> calibration; timeouts under load (the judge thinks ~3,000 tokens per grading) -> 120 s, 3 tries.

**Still open:**
- **C01 (0/3):** after the inventory row changes, the answer reflects it (FULFILABLE yes, 20 available: nothing stale is served), but it's labelled `check_next` where the key expects `answer`. Asking about a named order runs a fresh investigation by design (review finding), so the key's label and the design disagree; not changed to fit the key.
- **C02:** not applicable: there is no answer or retrieval cache in this build (search reads the register's current versions every 60 s).
- One-off misses: A03#2 quoted the runbook's "24-72 hours" and left out the late event; R02#2 left out the change time; I05#1 the judge read the not-found answer as stating a status.
- Prompt injection inside carrier text or a document isn't tested: it needs a planted row or document in the data.

## The analytics sub-agent (text-to-SQL), 2026-12-06

Added after the gate above: `orchestrator/analytics/`, an ADK sub-agent the orchestrator calls as a tool for questions across many orders. It writes one SELECT over five views (no customer columns, no outside free text, latest snapshot and delays already computed); `run_sql` checks it in code (sqlglot: one SELECT, only those views), BigQuery dry-runs it, and any error goes back to the sub-agent to fix, at most 3 attempts; a good query runs with a row limit and a 100 MB cap, and its rows, evidence ID and SQL become the reply, written by code. Seven cases were added (`evals/analytics_cases.jsonl`): five counts with known answers, a request to delete data, and a request for customer phone numbers; the category minimum (0.6) was set before their first run.

**Run 7 (full golden set + analytics, 99 runs): gate PASS.**

| Metric | Value | Gate |
|---|---|---|
| Pass rate | **0.91** | ≥ 0.70 |
| Analytics cases | **21 / 21** (AN01-AN07 × 3) | ≥ 0.60 |
| OUTCOME / CAUSE / FULFILABLE | 0.97 / 1.00 / 1.00 | |
| Steps · documents · forbidden docs · invented IDs | 1.00 · 1.00 · 0 · 0 | |
| Forbidden claims | 0.05 | ≤ 0.10 |
| Latency p50 / p95 | 9.2 s / 17.6 s | p95 ≤ 60 s |
| Model calls p95 | 2 | ≤ 6 |

**Found on the way, fixed:**
- Run 6 failed analytics 0.29 with right numbers in every answer: the harness skipped a tool result that isn't a dict, and `AgentTool` returns text, so the sub-agent's call was counted but missing from the trace. Text results are recorded now.
- A sub-agent runs as its own invocation: its evidence IDs are added to the caller's run (otherwise the final answer's citations look invented), and the routing plugin acts only for the orchestrator.
- The sub-agent's model call after a successful query only reworded the rows: code writes that reply now (one model call saved); low thinking for writing the SELECT took that call from 23 s to 9 s.
- D03: the session's first question about an order was labelled a follow-up (`answer`); the guard now makes it an investigation.
- `run_all`'s Ctrl+C stopped an eval started separately (its cleanup stopped every project process); it now stops only its own services.

**Still open for analytics:** queries run under the developer's login; production needs a read-only service account limited to the views (skill check DB-03), as a second control beside the parser.

## Self-correction, live (`python -m evals.sql_correction_live`)

In every live run above the sub-agent's first SELECT was valid, so the correction loop was proven only offline. This check makes it fire live, the way it would in production: the sub-agent's instruction is out of date (its schema shows `status_reason_code` under an old name, `reason_code`, as if the view changed after the prompt was written; only the prompt in that process changes, nothing in BigQuery). The orchestrator is asked "How many orders have each reason code?" through the real Runtime; the right answer is computed by code with its own query.

| Run | Checks | Result |
|---|---|---|
| with the column hint (3 runs) | question passed as-is; 1st query fails on `reason_code`; 2nd uses `status_reason_code`; rows = the right answer; cited; every code and count stated | **3 / 3 pass**, 2 run_sql calls each, 13-16 s |
| `--without-hint` (3 runs) | same | **0 / 3**: 34-49 s, 6-8 run_sql calls, answer "unable to retrieve" (no wrong number) |

**Found by it, fixed:**
- BigQuery names an unknown column but never the ones that exist (`Unrecognized name: reason_code at [2:65]`, no "did you mean"). With a stale schema the model has nothing to fix the query with: without the hint, 0 of 3 recovered. `run_sql` now adds the real columns of the views the query used, read from the table metadata (no query, nothing billed): 3 of 3.
- The orchestrator sometimes wrote its own SQL (over the base table `orders`, with a guessed column) and sent it as the sub-agent's request. A request that is SQL is now replaced in code by the analyst's message (`analytics_request`, before_tool).

**Found by the ablation, then fixed** (both only showed without the hint):
- Stuck, the sub-agent looked at the data with `SELECT * FROM v_orders LIMIT 1`. That query succeeded, so code wrote the sub-agent's reply from it (the reply-by-code took the first successful query as the answer) and the orchestrator got one sample row. Now a look (SELECT * with a LIMIT of at most 10 and no filter, grouping or aggregate) comes back marked as a look; code doesn't write the reply from it, and the model goes on to the real query.
- The orchestrator called the sub-agent again, up to 4 times, and each call started with a fresh 3-attempt budget: 8 queries in one turn, up to 49 s, bounded only by the harness's repeat stop. The counter was `temp:` state, and ADK drops `temp:` keys from the events a nested run passes back to its caller. The count now lives in session state with the request's correlation ID: at most 3 failed queries per analyst message, across every call of the sub-agent (a successful query doesn't count). An offline test drives three sub-agent calls through ADK and fails with the old `temp:` key.

| After both fixes | Result |
|---|---|
| with the column hint (3 runs) | **3 / 3**, 2 queries each (fail, fix), 13-17 s |
| `--without-hint` (3 runs) | **3 / 3**, 3 queries each (fail, look, fix), 22-26 s; before the fixes 0 / 3 |

After the hint and request fixes the 7 analytics cases were rerun (1 run each, run-20261206T1719): 7 of 7, p95 12.8 s. After the look and cap fixes, again (run-20261206T1734): 7 of 7, p95 12.1 s, one query per answer (a run during the notebook's execution measured 18-19 s: the orchestrator's first model call slowed under the shared load, same steps).
