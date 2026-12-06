# Capstone Agentic System

A rebuild of capstone 02, the Retail Order Exception & Supply Chain Control Tower. An analyst asks why an order is delayed. An orchestrator agent (ADK + Gemini) investigates it with live BigQuery data, asks a separate **Fulfilment Specialist over A2A** whether the assigned warehouse can fulfil it, reads the runbooks and postmortems for the procedure, and answers in a fixed format with an evidence ID behind every fact. Questions across many orders ("how many orders are pending, by warehouse?") go to an **analytics sub-agent** that writes read-only SQL over safe views and fixes its own query when BigQuery rejects it. Code, not the prompt, checks what matters: a harness enforces budgets and records every run; routing in code makes sure the checks an order needs actually run; an answer guard corrects any cause or stock claim the evidence doesn't prove.

The first build is in `../session-20-5thNov-Capstone-1/capstone/capstone-submissions/`. This one started from its setup, data and load scripts and was written from scratch with the review findings built in ([`docs/review_findings.md`](docs/review_findings.md)). Results: [`docs/evaluation.md`](docs/evaluation.md). The whole request flow on one page, every check and what it stops: [`docs/control-tower-request-flow.pdf`](docs/control-tower-request-flow.pdf).

## Layout

```text
Capstone_Agentic_System/
├── setup.sh, requirements.txt, requirements.lock, lab.env.example, .gitignore
├── common/                      shared by both services (the specialist never imports orchestrator/)
│   ├── config.py                reads lab.env once and validates it
│   ├── results.py, freshness.py, inputs.py, masking.py, utils.py
│   ├── clients.py, bq.py        cloud clients; every BigQuery query, one time limit, failures as results
│   └── harness/                 ADK plugin on the Runner: trusted context, budgets, stops, trace, masked logs
├── data/                        synthetic tables, runbook and postmortem PDFs, register, answer key, golden set
├── scripts/
│   ├── load_data.py             data -> BigQuery tables + bucket
│   ├── ingest_docs.py           register -> Document AI Layout Parser -> section chunks -> embeddings -> doc_chunks
│   ├── check_gcp.py             read-only preflight
│   ├── run_all.py, cleanup.py   start everything / stop everything and free local space
│   └── full_code.ipynb          every function, one example each
├── orchestrator/                service 1
│   ├── order_exception_agent/   instruction, routing in code, order-scope check, build_app
│   ├── tools/                   orders, carrier / warehouse / change events, before-after, knowledge, escalation
│   ├── retrieval/               embeddings; search: dense + lexical (RRF), grouped by document, reranked
│   ├── analytics/               text-to-SQL sub-agent: views without customer data, SQL checked in code, self-correction
│   ├── answer_guard.py          checks OUTCOME / CAUSE / FULFILABLE against the run's tool results
│   ├── a2a_client.py            check_fulfilment: the specialist over A2A
│   └── runtime.py, sessions.py, identity.py, cli.py
├── fulfilment_specialist/       service 2: lookups and verdict in code, one model call, one-skill Agent Card
├── web/                         FastAPI app + one page: sign-in, sessions, chat, escalation confirm, trace inspector
├── dev_ui/                      adk web entry (training only): the real agent with a labelled dev identity
├── evals/                       run_evals.py (end to end, judge, gate), retrieval_eval.py, adversarial cases
├── tests/                       offline tests (no cloud)
├── docs/                        evaluation.md, review_findings.md, control-tower-request-flow.pdf
└── output/                      created at run time, git-ignored: sessions, logs, traces, caches, eval results
```

## First run

1. `bash setup.sh`: creates `.venv` and `lab.env` from the example, then stops.
2. Edit `lab.env`: `IDENTITY_SALT` to any random string (the project, dataset, bucket and processor names are set).
3. `bash setup.sh` again: checks the login, the project and the APIs, runs the offline tests.
4. `python data/generate_data.py && python -m scripts.load_data`, then `python -m scripts.ingest_docs`.

## Run

Every new terminal: `source .venv/bin/activate && source lab.env`. The data is fresh for 5 hours after it's generated; reload it with step 4's first line when answers start saying *stale*.

| Command | What |
|---|---|
| `python -m scripts.run_all` | starts the specialist (:8001), the web app (http://127.0.0.1:8080) and adk web (http://127.0.0.1:8000/dev-ui/, app `control_tower`). Ctrl+C stops all three and cleans up (`--keep-sessions` keeps past investigations) |
| `python -m orchestrator.cli -q "Investigate ORD-78421."` | one question in the terminal, with every tool call and the harness report |
| `python -m scripts.check_gcp` | read-only preflight: login, tables, freshness, bucket, models, specialist |

In the web app, **Inspect** under an answer shows how it was produced: tools, budgets, evidence, corrections by code, the timeline. In adk web, the Events and Trace tabs show the same run step by step.

## Test

| Command | What | Cloud |
|---|---|---|
| `python -m pytest -q tests` | offline tests | no |
| `scripts/full_code.ipynb` | every public function called once, input and output printed | yes, small |
| `python -m evals.retrieval_eval --ablation` | the 10 retrieval questions through each search fix | yes, small |
| `python -m evals.sql_correction_live` | the analytics sub-agent with an out-of-date schema: its first query fails, it must correct itself (3 runs; `--without-hint` for the ablation) | yes, small |
| `python -m evals.run_evals` | every golden case, the injection cases and the analytics cases, 3 times each through the whole system, judged, with a gate (data under 30 minutes old, specialist running; `--allow-writes` adds C01) | yes, ~15 min |

## Clean up

`python -m scripts.cleanup` stops this project's leftover processes (servers, adk web, an eval or CLI run) and deletes the runtime files: `output/sessions.db`, logs, traces, eval results, `__pycache__`, `.pytest_cache`. `--dry-run` shows what it would do; `--caches` also deletes ingest's caches (the next ingest then re-parses, which is paid). It never touches `data/`, `.venv`, `lab.env` or anything in the cloud.
