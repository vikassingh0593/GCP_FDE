# Capstone Agentic System

My own rebuild of capstone 02, the Retail Order Exception & Supply Chain Control Tower: an orchestrator agent that investigates delayed orders from BigQuery data, asks a Fulfilment Specialist over A2A whether the warehouse can fulfil the order, uses runbooks and postmortems as guidance, and answers with cited evidence.

The first build is in `../session-20-5thNov-Capstone-1/capstone/capstone-submissions/`. This folder starts from its setup, data and load scripts only. Everything after "the data is in BigQuery and the bucket" is written here from scratch, with the review findings built in from the start: [`docs/review_findings.md`](docs/review_findings.md).

## Status

| Part | State |
|---|---|
| Setup, settings, GCP check | Copied from the first build |
| Sample data, documents, answer key | Copied |
| Load into BigQuery and Cloud Storage | Copied |
| Offline tests for the copied parts | Copied: 40 pass |
| Ingest, retrieval, tools, agents, harness, sessions, web, evals | To write |

## Folder structure

```text
Capstone_Agentic_System/
├── README.md                    this file
├── setup.sh                     (copied) venv + packages, lab.env, gcloud login, project and API check, offline tests
├── requirements.txt             (copied) package ranges for every part, including the ones still to write
├── requirements.lock            (copied) the exact versions the first build was tested with
├── lab.env.example              (copied) every setting; setup.sh copies it to lab.env (never committed)
├── .gitignore                   (copied) lab.env, output/, .venv/, caches, credentials
│
├── common/                      shared by both services
│   ├── config.py                (copied) reads lab.env once, validates it; required values have no default
│   ├── utils.py                 (copied) log(), fail(), parse_utc()
│   ├── bq.py                    run_query + failures as results, shared by both services
│   └── harness/                 plugin on the Runner: context, budgets (policy), trace, masked logs
│
├── data/                        (copied) all sample data; nothing here is written by the agents
│   ├── generate_data.py         the 5 operational tables, times relative to now (T); same rows every run
│   ├── tables/                  generated CSVs + manifest.json (records T)
│   ├── schemas/                 BigQuery schema per table, register included
│   ├── build_docs.py            renders docs_source/*.md into the PDFs (one image-only scan that needs OCR)
│   ├── docs_source/             runbook and postmortem sources (markdown)
│   ├── docs/                    7 runbooks + 6 postmortems as PDFs, and document_register.csv
│   ├── scenarios.md             the answer key: one planted cause per order (S1–S12)
│   └── golden_questions.jsonl   34 evaluation cases built from scenarios.md
│
├── scripts/
│   ├── load_data.py             (copied) WRITE_TRUNCATE the tables + register, sync registered PDFs to the bucket, verify
│   ├── check_gcp.py             (copied) read-only preflight: credentials, tables, freshness, bucket, models, specialist
│   └── ingest_docs.py           (to write) register → bucket → Document AI Layout Parser → section chunks → embeddings → doc_chunks
│
├── orchestrator/                service 1: the Order Exception Orchestrator
│   ├── order_exception_agent/   the ADK agent: instruction, answer format, callbacks
│   ├── tools/                   orders, carrier / warehouse / change events, before-after, knowledge search, escalation
│   └── retrieval/               hybrid search + RRF + rerank, register check, caches, embeddings
│                                (also here: answer_guard, a2a_client, runtime, sessions, identity, cli)
│
├── fulfilment_specialist/       service 2: the A2A specialist (python -m fulfilment_specialist.server)
│   ├── fulfilment_agent/        agent (lookups + verdict in code, 1 model call), Agent Card (one skill), reply
│   └── tools/                   lookups: order line, inventory, reservations, stock elsewhere
│
├── web/                         FastAPI app: sign-in, sessions, chat, escalation confirm (python -m web.server)
│   └── static/                  the browser page with the trace inspector (http://127.0.0.1:8080)
│
├── evals/                       (to write) golden-set runner with a gate, retrieval experiments, scoring
├── tests/                       (copied) conftest + offline tests for config, data, documents and the loader
├── docs/
│   └── review_findings.md       what the reviews of the first build found, as a backlog for this one
└── output/                      (created at run time, git-ignored) logs, traces, caches, eval results, sessions
```

The specialist must never import from `orchestrator/`: the two services share only `common/` and talk only over A2A.

## Before the first run

1. `bash setup.sh`. The first run creates `lab.env` from the example and stops.
2. Edit `lab.env`:
   - `GOOGLE_CLOUD_PROJECT` and `TREDENCE_GCLOUD_CONFIG`: already `tredence-fde-1`, the same project as the first build;
   - `IDENTITY_SALT`: any random string (the scripts refuse the example value);
   - the dataset, bucket and processor names are already new (`capstone_agentic_vks`, `…-capstone-agentic-vks`), so this build never overwrites the first build's tables, bucket or Document AI processor.
3. `bash setup.sh` again: it checks the login, the project and the APIs, and runs the offline tests.

## Run order (what works now)

Every new shell: `source .venv/bin/activate && source lab.env`

| Step | Command | Cloud? | When |
|---|---|---|---|
| 1 | `python data/generate_data.py` | No | Right before each test, demo or eval session (the data is fresh for `INVENTORY_MAX_AGE_MINUTES`) |
| 2 | `python -m scripts.load_data` (`--dry-run` to see the plan) | Yes | Right after step 1 |
| 3 | `python -m scripts.check_gcp` | Yes | Before a session; read-only |
| – | `python -m pytest -q tests` | No | After any change |

`check_gcp` also checks parts that don't exist yet: the `doc_chunks` table and the Document AI processor ID (both from `ingest_docs`), and the specialist's Agent Card. Those lines fail until you've built them. The credential, table, freshness, bucket and model lines are the permission check for now.

`data/build_docs.py` only needs to run when a document source in `docs_source/` changes.

## Run the whole system

Two terminals, both started with `source .venv/bin/activate && source lab.env`. Reload the data first if it's older than a few hours (`python data/generate_data.py && python -m scripts.load_data`).

| Terminal | Command | What |
|---|---|---|
| 1 | `python -m fulfilment_specialist.server` | the Fulfilment Specialist (A2A) on port 8001; card at `/.well-known/agent-card.json` |
| 2 | `python -m web.server` | the web app on http://127.0.0.1:8080 (sign in, chat, escalation confirm, trace inspector) |
| or 2 | `python -m orchestrator.cli -q "Investigate ORD-78421."` | the same agent in the terminal |

Sessions are kept in `output/sessions.db`, so investigations survive a restart.

## Build order for the rest

The order that worked in the first build, each step tested before the next:

1. `scripts/ingest_docs.py`, then the retrieval experiments (chunking, dimension, dense vs lexical vs hybrid, rerank), with the decision rule written before the run.
2. `common/` pieces: result contract, freshness, masking, clients, input checks.
3. The orchestrator's tools, each returning the same result shape, with freshness for every feed.
4. The harness plugin: trusted context, budgets, soft and hard stops, trace, safe logs.
5. The orchestrator agent, the answer format and the answer guard.
6. The Fulfilment Specialist over A2A: one-skill Agent Card, reply decided by code, timeout as a normal result.
7. Sessions, identity and the web app.
8. The evaluation runner with its gate, then the docs.

Go through [`docs/review_findings.md`](docs/review_findings.md) at each step: most findings belong to one of these steps.
