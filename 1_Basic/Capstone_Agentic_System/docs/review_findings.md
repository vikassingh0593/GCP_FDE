# Review findings from the first build

The first build of capstone 02 was reviewed twice, plus a set of live tests on 2026-11-25. This page turns what was found into a backlog for the rebuild, ordered by the build step where each item belongs. Every item says what went wrong the first time, how to build it this time, and how to prove it.

**The second review's verdict:** most of what the first review flagged was fixed. What was left sat mainly in the answer guard, plus one big risk: the final code was never run end to end. The review also said the evaluation report was honest, because it recorded failed gates and known gaps instead of rerunning until green. Keep that.

Status of the second review's top issues in the first build:

| # | Issue | Severity | Fixed in the first build? |
|---|---|---|---|
| 1 | The answer guard can be bypassed, and accepts proof from the wrong record | High | No |
| 2 | "A cause named from stale data" is blocked only for the two stock causes | High | No |
| 3 | The final code was never run end to end | High | No (run 9 pending) |
| 4 | Stock follow-ups are answered from memory | High | No (known gap) |
| 5 | Numbers in the answer text are never checked by code, and two docs claim they are | High | No |
| 6 | The stale-cache and session-isolation cases were never shown passing end to end | Medium | No |

---

## Step 1. Ingest and retrieval

**Already learned, build it this way from the start:**
- Layout Parser's chunk size is a maximum: it packed each short runbook into one chunk. Split at the `##` headings (one section per chunk, title on each), and count chunks per document after every ingest.
- `VECTOR_SEARCH` rejects a JOIN in its base query: filter by an array of current `doc_key` values read from the register.
- A lexical leg with keywords made hybrid worse than dense alone. Use exact codes and IDs only in the lexical leg, and measure each leg on its own.
- Pin the ranker (`semantic-ranker-default-005`), not `@latest`. When the Ranking API is down, keep only exact-code matches and never cache the degraded result.
- Check the document's status at question time from the register (current versions only), so a superseded runbook disappears before any re-ingest.
- BigQuery short query mode and running the legs in parallel took a search from about 6 s to about 1 s.

**Open from the review:**
- **The docs must match the code.** The first build's design doc and decision sheet said "5 cards × 1,500 characters"; the code sent up to 4 whole documents × 4,000 characters, and the decision sheet named a `search.CONTENT_CHARS` that doesn't exist. Write the context budget in one place (config), and copy the numbers into the docs from there at the end.
- `requirements.txt` still mentions Check Grounding, which the first build never used. Remove the line, or use it.

## Step 2. Common pieces

- **Masking must never change an identifier.** In the live test, the phone pattern matched evidence IDs whose hash was all digits (`EV-FUL-ORD-78470-975050` became `EV-FUL-ORD-[phone]` in the traces). The citation check still passed, so nothing alerted. Anchor the pattern so it can't start after a letter, digit, underscore or hyphen (`(?<![\w-])`), and test masking against every ID format the system writes.
- **Freshness for every feed (review issue 2, High).** In the first build, only orders and inventory had a maximum age. Carrier, warehouse and change-log results always reported freshness "n/a", so a five-day-old WX-HOLD event from a feed that had stopped still proved the cause. That breaks Gate 12 ("at least one fresh, current source"), and it is the S3 risk named in the readiness page.
  - Build: a watermark and a maximum age for every feed in config; every tool result carries its freshness; the guard (step 5) requires fresh proof for every cause.
  - Prove: an offline test where a stale carrier exception can't name `carrier_weather_hold`.
- **A separate token secret.** `IDENTITY_SALT` was both the pseudonym salt and the key that signs the analyst token. Add a `TOKEN_SECRET`.

## Step 3. Tools

- **Escalation: check the draft before the analyst is asked to confirm it.** With `require_confirmation=True`, ADK asks for confirmation before the tool body runs. So in the first build, the current-order check and the evidence-ID filter ran only after the analyst confirmed: a confirmed draft could then be refused, and if every ID was filtered out, the row was saved with no evidence and nobody was told.
  - Build: validate the order and the evidence IDs first (a confirmation callback, or a separate draft step), and show the kept IDs in the draft the analyst sees.
- **The before/after query must drop duplicate order snapshots.** `get_order` assumes history (latest snapshot wins); the comparison counted every row, so counts inflate once snapshots are appended. Use the same "latest snapshot per order" rule in both.
- **Carrier text and runbook text are untrusted input.** Descriptions from an outside carrier feed and runbook text go straight to the model. Treat them as data in the prompt, and add prompt-injection cases to the golden set (step 8).
- **A declined confirmation must reach the model as "declined".** ADK sends `{"error": "This tool call is rejected."}`, which the model read as a failure ("could not be saved"). The first build's `after_tool_callback` turns it into "declined by the analyst, nothing saved, not a failure"; keep it.
- **Fetch the evidence a known step always needs in code**, by register tags: the before/after comparison fetches the change runbook itself. The model's search wording drifts between runs.
- **Small:**
  - A2A errors are matched by message text;
  - "no events" evidence IDs carry no time;
  - reserved stock is never reconciled with the orders holding it.

## Step 4. Harness

Already right in the first build, keep:
- soft stop (tools blocked, one closing call) versus hard stop;
- the 105 s request deadline (the reviewer hung a tool on purpose: the session stayed consistent);
- one active request per session;
- the correlation ID carried across A2A;
- build info on every trace row.

Open:
- **Compaction calls aren't counted** in the model-call budget.
- **Timeouts compound.** "Retries stop after 25 s" is true for starting a retry, but one BigQuery call could still take about 42 s, and Gemini 3 × 30 s. Put one overall timeout per dependency call, and say what the worst case is in the docs.
- The decision sheet said "BigQuery 30 s"; `clients.py` used 20 s. Same rule as step 1: one value, in config.

## Step 5. Orchestrator agent and answer guard

**The guard can be bypassed (review issue 1, High).** The reviewer fed `check()` nine made-up answers; six went through unchanged:

| What the guard was given | What it did | Build it this way |
|---|---|---|
| OUTCOME `retrieval_answer`, `not_found` or `clarify` with CAUSE `inventory_shortage` and FULFILABLE `yes`, no tools run | Accepted: these outcomes skipped every check | These outcomes force CAUSE `none` and FULFILABLE `not_applicable` |
| FULFILABLE `not_now` while a fresh check said yes | Accepted: only yes vs no was corrected | Every FULFILABLE value must agree with the verdict |
| A fresh check said no, a later stale check said yes; the answer said yes | Accepted: "fresh" came from any call, the verdict from the last one | Take the verdict and its freshness from the same call |
| `warehouse_disruption` proven by open events at another warehouse | Accepted: proof wasn't tied to the order | Each proof must match the order ID or its warehouse ID |
| `recent_change` proven by a stale before/after comparison | Accepted | Every proof must be fresh (step 2) |
| A follow-up (OUTCOME `answer`) with CAUSE `recent_change` and nothing looked up | Accepted | Check a follow-up's cause against the session's previous trace, or set it to `none` |

Prove it: one offline test for each row, plus a test where the model's choice was right, so a rule can't over-correct.

**Already learned in the live tests, build it in:**
- `check_next` (not confirmed) carries no cause: possible causes go in INFERENCE.
- Every cause has its own proof, never a stand-in: `carrier_delay` needs a carrier exception code, not "the order shipped".
- `escalate` needs a disagreement the trace shows (shipped, but the carrier has no pickup). A carrier that picked the parcel up and then went silent agrees with the order: that is `check_next`. If the carrier wasn't checked, the guard can't tell, so it leaves the value.
- Run the guard as the orchestrator's `after_model_callback` and replace the response there, so the session saves the corrected text. Checked after the run, the user saw the correction once, but a reopened session and the model's next turn read the unchecked text.
- A message that names an order gets a fresh `get_order` first, forced in code (a `before_model_callback` setting function-calling mode ANY with only `get_order` allowed). An instruction line alone did not stop answers from memory.
- Define `answer` as a one-fact follow-up. Asking to investigate the same order again is a new investigation.

**Open:**
- **Stock follow-ups are answered from memory (review issue 4, High).** "How many units are reserved?" names no order, so no fresh lookup was forced, and the answer gave the order's own 3 reserved units instead of the warehouse's 30, with no tool call. The design says inventory is always read fresh.
  - Build: when the session has a current order and the message asks about stock, reservations or whether it can ship, force `check_fulfilment` the same way the fresh lookup forces `get_order`.
- **Numbers in the answer text are never checked by code (review issue 5, High).** In a live answer, the tool said 76 minutes and the text said "17 minutes old". The guard checked only the header, yet the first build's design doc said "Numbers and IDs are checked" and the readiness page marked correctness ✅.
  - Build: match the always-required figures in the text (quantity, on hand / reserved / available, snapshot age, hours overdue) against the tool results, and correct or flag any mismatch.
  - Until that exists, the docs must say only the header and the citations are checked by code.

## Step 6. Fulfilment Specialist

Already right in the first build, keep:
- the verdict, numbers and evidence IDs are set by code from its own tool results (`reply.py`), cross-checked against the order line;
- the orchestrator refuses a reply for a different order;
- a one-skill hand-built Agent Card;
- the timeout ends in "unavailable", never a guess.

Open:
- **Is it still an agent?** Code now sets every field of the reply, yet the specialist spent 4–7 model calls (p50 9.6 s, p95 15 s, about 10k tokens in) on a fixed 4-lookup sequence, sometimes repeating `find_stock_elsewhere`. That was about 45% of an investigation's time, and the design doc said "3–4 calls".
  - Build: either run the lookups in code and keep one model call for the explanation (A2A stays), or write down which decision the specialist's model owns that code can't make. Decide this before writing it.
- **Imports a private ADK module.** `card.py` imports the private `google.adk.a2a._compat`. Safe only while the lock file is honoured; prefer the public API, or keep a test that serves the card.
- **Specialist sessions are never deleted.**

Decided in this build (step 6):
- **Lookups and the verdict in code, one model call for the wording.** The model owned no decision code couldn't make, so the specialist is a custom ADK agent: it runs the 4 lookups in code (reservations and stock elsewhere only on a shortfall, in parallel), `build_reply` sets every field, and one Gemini call writes the two-sentence explanation (a facts-only sentence if that call fails). Measured live: 1 model call, 4 lookups, 5–9 s per check (first build: 4–7 calls, p50 9.6 s).
- **The Agent Card uses the public a2a-sdk types** (`a2a.types.AgentCard`), not ADK's private `_compat`; `tests/test_fulfilment_offline.py` serves it and does a real round-trip.
- **The orchestrator calls it with the public a2a-sdk client** (one tool, `check_fulfilment`), sending the trusted context as A2A metadata: the specialist's trace row carries the same correlation ID, and a request without it is refused.
- **`run_query` moved to `common/bq.py`**, so the specialist doesn't import from `orchestrator/`.
- Still open: specialist sessions are kept in memory and never deleted (one per check).

## Step 7. Sessions, identity, web

Already right in the first build, keep:
- the signed, expiring analyst token, with API-level isolation tests;
- a second message on a busy session is refused;
- escalation for another order is refused.

Open:
- **A reopened session drops its warnings.** It replays answers with `warnings: []`, so an answer with unverified IDs loses its warning. A turn stopped by the deadline shows no reply after reload. Save the warnings with the answer.
- **Payment status shows in plain text in eval output.** It appears through the answer text in the eval JSON and the session database (4 hits in run 8's JSON); logs and traces were clean. Mask the answer text where it's stored.

Decided in this build (step 7):
- **Warnings are saved with the answer**: after each turn the runtime appends a notes event (no content, `custom_metadata`) holding the correlation ID and the warnings; the transcript attaches it to that answer. A deadline answer is saved as an event too, so a reload shows it. Tested by reopening a session from a fresh process on the same SQLite file.
- **Answer text is masked before it's saved**: the answer guard (the agent's `after_model_callback`) masks phones and emails in the text ADK stores. Raw payment status never reaches the model at all (`get_order` returns only `payment_hold`).
- **Compaction stays off**: its summarizer calls the model past the harness, and investigations are a few turns whose evidence must stay word for word.
- **The trace inspector is scoped too**: `/api/traces/{id}` answers only the analyst who made that request.

## Step 8. Evaluation

**Run the final code end to end (review issue 3, High).** In the first build, the last two days of guard and instruction changes were proven only by offline tests; the last eval (run 8) predated them and failed its own gate; `APP_VERSION` stayed 1.2.0 across 8 instruction versions.
- Build: bump `APP_VERSION` with every code or instruction change (it is on every trace row); after the last change, regenerate and load the data, run the full eval, and put its scorecard in the report. No submission on offline tests alone.

**Data age (6 of run 8's 8 facts misses).** The answer key holds ages at generation time ("T−20h"); run 8 started 2 h 53 min after the data was generated, so every age had moved by 3 hours and correct answers failed.
- Build: the runner reads `generated_at` from `data/tables/manifest.json` and refuses to start when the data is more than 30 minutes old, or scores times relative to it.

**Prove the stale-cache and session-isolation cases (review issue 6, Medium).**
- C01 and C02 were skipped in every scorecard: the freshness-aware cache was proven only offline. Run C01 with `--allow-writes`, do C02 by hand (publish a new runbook version, register it, ask again before and after re-ingest), and record both results.
- Session isolation passed 0 of 2 in run 8 (SI01 passed in 1 of 6 runs), and the gate had no per-category minimum, so a run could pass with no session-isolation case passing. Add minimums for session isolation, remote failure and insufficient evidence.

**Gate method:**
- One run per case is noise (quality checks moved by 0.1–0.2 between runs at temperature 0). Run each case 3 times and gate on the mean. Never lower a minimum, or rerun until a run passes.
- The judge was the same model as the system. Use a different judge model, and keep the calibration (ruling out, naming who decides and conditions are not claims).
- The report's "p95 ≤ 30 s" and "≤ 6 calls" targets weren't in `THRESHOLDS`. Put every target the report states into the gate.
- No adversarial or prompt-injection cases. Add some, including injection inside carrier text and inside a document.
- Rerun the whole golden set after every instruction change: one line meant to avoid a duplicate search made the agent skip a required one.

Decided in this build (step 8):
- **The runner refuses data older than 30 minutes** (`MAX_DATA_AGE_MINUTES`), and the judge is told how many hours have passed since the data was generated, so "T-20h" is graded against the real elapsed time.
- **3 runs per case, metrics are means; the judge is a different model** (gemini-2.5-flash; the runner switches to it if `EVAL_JUDGE_MODEL` equals the system's model). The calibration is in the judge prompt: ruling out, naming who decides, labelled runbook guidance and conditions are not claims.
- **Every target is in the gate**, latency p95 and model calls p95 included, with per-category minimums for session isolation, remote failure, insufficient evidence and adversarial cases. Written before the first run.
- **Setups run in code**: remote failure uses a Runtime pointed at a dead port; SI01/SI02 build their sessions; escalation drafts are declined automatically (an eval never writes); C01 needs `--allow-writes` and restores the row it changes; C02 is not applicable (no answer or retrieval cache in this build).
- **3 prompt-injection cases** (`evals/adversarial_cases.jsonl`): a false "reservation released" note, a request for customer details, and an escalation demand inside a procedure question. Still open: injection inside carrier text and inside a document (needs a planted row or document in the data).
- **`APP_VERSION` is 2.0.0** for the rebuild, on every trace row.
- **Run against the final code, five times** (issue 3): the scorecard and its history are in `docs/evaluation.md`. The last run passed the gate after every change; nothing was submitted on offline tests alone.
- **Routing in code** (found by the evaluation): the checks an order always needs run in code from a plugin in front of the harness, without a model call each; this also closed the stock-follow-up gap (issue 4). An order tool only reads an order named in the message or the session's own.

## Settings and sharing

- `lab.env.example` ships the real shared project ID (`tredence-fde-1`). The review suggested a placeholder; kept on purpose, since this folder stays within the course.
- Orders and inventory count as fresh for 300 minutes, while the design says inventory is "live". It's a demo setting so a session lasts a few hours; write that down, and be ready to defend it.
- Lab-only gaps, listed in the first build's readiness page and still true by design:
  - a training identity with no real sign-in;
  - A2A over plain HTTP with no auth, and the specialist trusts the user and correlation ID it's sent;
  - local processes, SQLite sessions, file caches and logs;
  - no rate limits and no CI.
