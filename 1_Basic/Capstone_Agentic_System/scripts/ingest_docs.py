"""Turn the runbook and postmortem PDFs into the searchable doc_chunks table.

Run from Capstone_Agentic_System/, after `python -m scripts.load_data`:

    python -m scripts.ingest_docs

Steps:
  1. Register   - read document_register from BigQuery (loaded by load_data).
                  It is the work list (only registered documents are ingested)
                  and the source of every chunk's labels (doc_id, version,
                  status, type, dates). Metadata never comes from the PDF.
                  Checked before anything is parsed: required fields, allowed
                  values, unique keys, exactly one current version per document.
  2. Processor  - the Document AI Layout Parser processor: found by its saved ID,
                  then by display name, created only if neither works (a rerun
                  never makes a second one). Checked: a Layout Parser, enabled,
                  and the pinned version still offered. Its ID is saved to
                  output/ so later runs reuse it.
  3. Bucket     - every registered PDF is in the bucket, non-empty and a PDF
                  (one listing, matched by load_data's object names). Its gs://
                  address, MD5 (the parse cache key) and generation are kept
                  for steps 4 and 5. Unregistered objects are logged, not used.
  4. Parse      - the pinned Layout Parser reads each PDF from the bucket (OCR for
                  the scan) and returns its text with headings, in rough chunks.
                  Results are cached in output/parsed/, keyed by the file's MD5
                  and the parse settings, so a rerun parses (and pays for) only
                  new or changed files. A quality gate then checks every result
                  (chunks, enough text, its own ID in its text) before anything
                  else is paid for or the index is replaced.
  5. Chunks     - each parsed document becomes one chunk per section: the info
                  table above the title dropped, split at every heading of
                  level 2 or deeper, each chunk carrying its parent headings
                  (so "### Fix" under "## Root cause" is "Root cause > Fix")
                  and the document title. Labels come from the register,
                  never the PDF; provenance (uri, MD5, generation, parser
                  version) is kept. Pure Python, from the cached parses.
  6. Embed      - each chunk's text becomes a vector (gemini-embedding-001, 768
                  dimensions, task type RETRIEVAL_DOCUMENT) through the shared
                  orchestrator/retrieval/embeddings.py, the same code search
                  uses for questions. Vectors are cached in output/cache/
                  embeddings/ by text + model + dimension + task type, so a
                  rerun embeds only new or changed chunks. Every vector is
                  checked (present, right length, not all zeros).
  7. Save       - every chunk becomes one row of doc_chunks (fixed schema: text,
                  register labels, provenance, the vector as REPEATED FLOAT64),
                  loaded with WRITE_TRUNCATE: one job that fully succeeds or
                  fully fails, so search never sees half an index.
  8. Verify     - the table holds exactly what was written (row count, chunks per
                  document, every vector the right length), then probe searches
                  with BigQuery VECTOR_SEARCH, filtered to the register's current
                  versions as search will be: a paraphrase, an exact code, the
                  scanned (OCR) document, and the superseded runbook version
                  never coming back.

Both versions of a document are ingested (current and superseded): search keeps
only the register's current versions at question time, and the superseded one
in the index is what proves that filter works.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timezone

from common import config
from common.utils import fail, log
from scripts.load_data import REGISTER_REQUIRED, REGISTER_STATUSES   # one definition of a valid register

# Every register column, named: a column added to the table later can't quietly change the rows.
REGISTER_COLUMNS = (
    "doc_id", "version", "status", "doc_type", "title", "file_path", "media",
    "exception_type", "owner", "effective_date", "supersedes", "superseded_by", "superseded_date",
    "incident_date", "warehouse_id", "carrier", "region", "root_cause_category", "severity", "duration_hours",
)
DOC_TYPES = {"runbook", "postmortem"}
MEDIA = {"pdf_text", "pdf_scan"}          # pdf_scan has no text layer: the parse needs OCR
VERSION_REF = re.compile(r"(?P<doc_id>\S+) v(?P<version>\d+)")
LAYOUT_PARSER_TYPE = "LAYOUT_PARSER_PROCESSOR"
# Below this, a "successful" parse is treated as empty. Measured 2026-11-29: the shortest real
# document has 856 characters; the PDF's info table alone has ~145-180 (and holds the doc ID).
MIN_TEXT_CHARS = 400
TABLE_LINE = re.compile(r"^\s*\|")          # a Markdown table row: the PDF's information table
HEADING = re.compile(r"^(#{2,}) (.+)$")      # a section heading of level 2 or deeper: "## ...", "### ..."

# Labels copied from the register onto every chunk (search filters on them). Never read from the PDF text.
EMBED_DIR = config.CACHE_DIR / "embeddings"     # one small JSON file per vector

# doc_chunks, column by column: (name, type, mode, description). The table is replaced as a whole.
CHUNKS_SCHEMA = [
    ("chunk_id", "STRING", "REQUIRED", "doc_key#n: one row per section"),
    ("chunk_index", "INT64", "REQUIRED", "Section order in the document, from 1"),
    ("section", "STRING", "REQUIRED", "Section label with its parent headings, e.g. 'Root cause > Fix'"),
    ("text", "STRING", "REQUIRED", "Title + section headings + section text: what was embedded"),
    ("chars", "INT64", "REQUIRED", "Length of text"),
    ("doc_key", "STRING", "REQUIRED", "doc_id@vversion: search keeps only the register's current keys"),
    ("doc_id", "STRING", "REQUIRED", "From the register"),
    ("version", "STRING", "REQUIRED", "From the register"),
    ("status", "STRING", "REQUIRED", "Register status at ingest time (a snapshot: search reads the register)"),
    ("doc_type", "STRING", "REQUIRED", "runbook | postmortem"),
    ("title", "STRING", "REQUIRED", "From the register"),
    ("exception_type", "STRING", "NULLABLE", "From the register"),
    ("owner", "STRING", "NULLABLE", "From the register (runbooks)"),
    ("effective_date", "DATE", "NULLABLE", "From the register (runbooks)"),
    ("incident_date", "DATE", "NULLABLE", "From the register (postmortems)"),
    ("warehouse_id", "STRING", "NULLABLE", "From the register"),
    ("carrier", "STRING", "NULLABLE", "From the register"),
    ("region", "STRING", "NULLABLE", "From the register (postmortems)"),
    ("root_cause_category", "STRING", "NULLABLE", "From the register (postmortems)"),
    ("severity", "STRING", "NULLABLE", "From the register (postmortems)"),
    ("source_uri", "STRING", "REQUIRED", "gs:// path of the parsed PDF"),
    ("source_md5", "STRING", "REQUIRED", "MD5 (base64, as Cloud Storage reports it) of the parsed PDF"),
    ("source_generation", "INT64", "REQUIRED", "Cloud Storage generation of the parsed PDF"),
    ("processor_version", "STRING", "REQUIRED", "Document AI Layout Parser version"),
    ("embedding_model", "STRING", "REQUIRED", "Model that made the vector"),
    ("embedding_dimension", "INT64", "REQUIRED", "Length of the vector"),
    ("embedding", "FLOAT64", "REPEATED", "RETRIEVAL_DOCUMENT vector"),
    ("ingested_at", "TIMESTAMP", "REQUIRED", "When this run wrote the table"),
]

# Step 8 probes: (name, question, expected doc_key in the top PROBE_TOP_K).
PROBE_TOP_K = 5
PROBES = [
    ("paraphrase", "Stock is on the shelf but held for other customers' orders. What do we do?", "RB-ALLOC-002@v3"),
    ("exact code", "WX-HOLD", "RB-CAR-003@v4"),
    ("OCR (scanned PDF)", "risk rule update put repeat cash-on-delivery customers on credit hold", "PM-2025-052@v1"),
]
# The superseded version must never come back once search keeps only the register's current versions.
SUPERSEDED_PROBE = ("superseded never returned", "can the warehouse lead release reservations older than 24 hours",
                    "RB-ALLOC-002@v2")

CHUNK_LABELS = ("doc_key", "doc_id", "version", "status", "doc_type", "title", "exception_type", "owner",
                "effective_date", "incident_date", "warehouse_id", "carrier", "region",
                "root_cause_category", "severity")


# -----------------------------------------------------------------------------
# 1. Register
# -----------------------------------------------------------------------------

def read_register(bq) -> list[dict]:
    """Every registered document version (current and superseded), one dict per row.

    The register is the work list and the source of every chunk's labels:
    nothing is ingested that it doesn't list, and no label comes from the PDF.
    """
    from google.api_core.exceptions import NotFound

    table = config.table_id(config.BQ_DOCUMENT_REGISTER_TABLE)
    sql = (f"SELECT {', '.join(REGISTER_COLUMNS)} FROM `{table}` "
           "ORDER BY doc_id, SAFE_CAST(version AS INT64)")
    try:
        rows = [dict(row) for row in bq.query(sql).result()]
    except NotFound:
        fail(f"{table} not found. Run: python -m scripts.load_data")
    if not rows:
        fail(f"{table} is empty. Run: python -m scripts.load_data")
    for row in rows:
        row["doc_key"] = f"{row['doc_id']}@v{row['version']}"
    return rows


def check_register(rows: list[dict]) -> None:
    """Stop before any parsing if the register can't be trusted. Lists every problem at once.

    Pure Python, no cloud: the register is checked as data, so a broken copy is enough to test it.
    """
    problems = []

    # Each row on its own.
    for row in rows:
        key = row.get("doc_key") or f"{row.get('doc_id')}@v{row.get('version')}"
        missing = [c for c in REGISTER_REQUIRED if not str(row.get(c) or "").strip()]
        if missing:
            problems.append(f"{key}: missing {', '.join(missing)}")
        if row.get("status") not in REGISTER_STATUSES:
            problems.append(f"{key}: status {row.get('status')!r} is not one of {sorted(REGISTER_STATUSES)}")
        if row.get("doc_type") not in DOC_TYPES:
            problems.append(f"{key}: doc_type {row.get('doc_type')!r} is not one of {sorted(DOC_TYPES)}")
        if row.get("media") not in MEDIA:
            problems.append(f"{key}: media {row.get('media')!r} is not one of {sorted(MEDIA)}")
        path = str(row.get("file_path") or "")
        if path and (not path.lower().endswith(".pdf") or ".." in path or path.startswith("/")):
            problems.append(f"{key}: file_path {path!r} must be a .pdf under data/docs/ (no '..', not absolute)")

    # The register as a whole.
    keys = [r.get("doc_key") for r in rows]
    for key in sorted({k for k in keys if keys.count(k) > 1}):
        problems.append(f"{key}: listed {keys.count(key)} times")

    versions = {}                                    # doc_id -> {version: status}
    for row in rows:
        versions.setdefault(row.get("doc_id"), {})[str(row.get("version"))] = row.get("status")
    for doc_id, by_version in sorted(versions.items(), key=lambda item: str(item[0])):
        current = sorted(v for v, status in by_version.items() if status == "current")
        if len(current) != 1:
            problems.append(f"{doc_id}: {len(current)} current versions {current}, expected exactly 1")

    # A superseded row names its successor as "<doc_id> v<version>", e.g. "RB-ALLOC-002 v3".
    for row in rows:
        if row.get("status") != "superseded":
            continue
        successor = str(row.get("superseded_by") or "").strip()
        match = VERSION_REF.fullmatch(successor)
        if not successor:
            problems.append(f"{row.get('doc_key')}: superseded, but superseded_by is empty")
        elif not match or match["doc_id"] != row.get("doc_id"):
            problems.append(f"{row.get('doc_key')}: superseded_by {successor!r} should read "
                            f"'{row.get('doc_id')} v<version>'")
        elif match["version"] not in versions.get(row.get("doc_id"), {}):
            problems.append(f"{row.get('doc_key')}: superseded_by {successor!r}, "
                            f"but that version is not in the register")

    if problems:
        fail(f"document_register has {len(problems)} problem(s):\n  - " + "\n  - ".join(problems))


# -----------------------------------------------------------------------------
# 2. Processor
# -----------------------------------------------------------------------------

def docai_client():
    """Document AI client for the processor's region (us or eu); the default address won't find it."""
    from google.cloud import documentai

    return documentai.DocumentProcessorServiceClient(
        client_options={"api_endpoint": f"{config.DOCUMENT_AI_LOCATION}-documentai.googleapis.com"})


def ensure_processor(client) -> str:
    """Full name of the pinned Layout Parser version, after finding or creating the processor.

    Three ways, in order, stopping at the first that works: the saved ID, the
    display name, then create. So a rerun never makes a second processor, and a
    stale saved ID (processor deleted, file from another project) falls back to
    the name instead of failing later inside the parse calls.
    """
    from google.api_core.exceptions import NotFound
    from google.cloud import documentai

    parent = client.common_location_path(config.PROJECT_ID, config.DOCUMENT_AI_LOCATION)
    id_file = config.DOCUMENT_AI_PROCESSOR_ID_FILE
    id_file.parent.mkdir(parents=True, exist_ok=True)
    processor = None

    # a. The saved ID: one call instead of listing every processor in the project.
    if id_file.exists():
        saved_id = id_file.read_text(encoding="utf-8").strip()
        if saved_id:
            try:
                processor = client.get_processor(name=client.processor_path(
                    config.PROJECT_ID, config.DOCUMENT_AI_LOCATION, saved_id))
                log("reuse", f"Document AI processor {saved_id}")
            except NotFound:
                log("warn", f"saved processor ID {saved_id} no longer exists; looking it up by name")

    # b. By display name, exactly: the project holds other teams' Layout Parsers too.
    if processor is None:
        for existing in client.list_processors(parent=parent):
            if existing.display_name == config.DOCUMENT_AI_PROCESSOR_NAME:
                processor = existing
                log("found", f"Document AI processor {existing.name.rsplit('/', 1)[-1]} "
                             f"({config.DOCUMENT_AI_PROCESSOR_NAME})")
                break

    # c. Create it: free; pages are billed only when parsed (step 4).
    if processor is None:
        processor = client.create_processor(
            parent=parent,
            processor=documentai.Processor(display_name=config.DOCUMENT_AI_PROCESSOR_NAME,
                                           type_=LAYOUT_PARSER_TYPE))
        log("create", f"Document AI processor {processor.name.rsplit('/', 1)[-1]} "
                      f"({config.DOCUMENT_AI_PROCESSOR_NAME})")

    # d. Usable? A same-named processor of another type, or a disabled one, would fail every parse.
    processor_id = processor.name.rsplit("/", 1)[-1]
    if processor.type_ != LAYOUT_PARSER_TYPE:
        fail(f"processor {processor_id} ({processor.display_name}) is a {processor.type_}, "
             f"not a {LAYOUT_PARSER_TYPE}. Set a new DOCUMENT_AI_PROCESSOR_NAME in lab.env.")
    if processor.state != documentai.Processor.State.ENABLED:
        fail(f"processor {processor_id} ({processor.display_name}) is {processor.state.name}, not ENABLED. "
             "Enable it in the Document AI console, then run again.")

    # e. Remember it, only once it passed the checks.
    id_file.write_text(processor_id, encoding="utf-8")

    # f. The pinned parser version: versions retire and change their output, so check it now,
    #    not after 13 failed parses.
    version_name = client.processor_version_path(
        config.PROJECT_ID, config.DOCUMENT_AI_LOCATION, processor_id, config.DOCUMENT_AI_PROCESSOR_VERSION)
    try:
        client.get_processor_version(name=version_name)
    except NotFound:
        offered = sorted(v.name.rsplit("/", 1)[-1] for v in client.list_processor_versions(parent=processor.name))
        fail(f"Layout Parser version {config.DOCUMENT_AI_PROCESSOR_VERSION} is not offered.\n"
             f"  Offered: {', '.join(offered) or 'none'}\n"
             "  Set DOCUMENT_AI_PROCESSOR_VERSION in lab.env to one of them.")
    log("ok", f"processor {processor_id}, version {config.DOCUMENT_AI_PROCESSOR_VERSION}")

    # g. Step 4 parses with this exact version.
    return version_name


# -----------------------------------------------------------------------------
# 3. Bucket
# -----------------------------------------------------------------------------

def find_sources(gcs, register: list[dict]) -> dict[str, dict]:
    """Every registered PDF is in the bucket, non-empty and a PDF. Returns its source details by doc_key.

    Checked before anything is parsed, so a missing file stops the run here, by name,
    not as a parse error in step 4. The MD5 is the parse cache key (step 4); the MD5
    and generation are each chunk's provenance (step 5).
    """
    problems = []
    sources = {}

    # a. List the bucket once: every object under the docs prefix, as {object name: blob}.
    #    gcs.list_blobs(config.GCS_BUCKET, prefix=f"{config.GCS_DOCS_PREFIX}/")
    in_bucket = {b.name: b for b in gcs.list_blobs(config.GCS_BUCKET, prefix=f"{config.GCS_DOCS_PREFIX}/")}

    # b. For each register row: its object name (same rule as load_data's upload),
    #    then look it up in the listing.
    #    config.gcs_doc_path(config.DOCS_DIR / row["file_path"])  ->  in_bucket.get(name)
    for row in register:
        name = config.gcs_doc_path(config.DOCS_DIR / row["file_path"])
        blob = in_bucket.get(name)                 # None: not in the bucket
        uri = config.gcs_uri(name)

        # c. Problems for this row (append, don't stop yet), then `continue` to the next row:
        #    - not in the bucket   (blob is None)
        #    - empty               (blob.size is 0)
        #    - not a PDF           (blob.content_type != "application/pdf")
        #    Each message starts with row["doc_key"] and shows uri.
        if blob is None:
            problems.append(f"{row['doc_key']}: {uri} is not in the bucket. Run: python -m scripts.load_data")
            continue
        if not blob.size:
            problems.append(f"{row['doc_key']}: {uri} is empty (0 bytes)")
            continue
        if blob.content_type != "application/pdf":
            problems.append(f"{row['doc_key']}: {uri} is {blob.content_type!r}, not application/pdf")
            continue

        # d. Otherwise keep its source details under row["doc_key"]:
        #    uri, md5 (blob.md5_hash), generation (blob.generation), size (blob.size)
        sources[row["doc_key"]] = {
            "uri": uri,
            "md5": blob.md5_hash,
            "generation": blob.generation,
            "size": blob.size,
        }

    # e. Objects in the bucket that the register doesn't list: not an error,
    #    just log("skip", ...) each one, so they're visible.
    expected = {config.gcs_doc_path(config.DOCS_DIR / r["file_path"]) for r in register}
    for name in sorted(set(in_bucket) - expected):
        log("skip", f"{config.gcs_uri(name)} is not in the register; not ingested")

    # f. Any problems -> fail(...) once, with all of them (same pattern as check_register).
    if problems:
        fail(f"{len(problems)} registered document(s) can't be read from the bucket:\n  - "
             + "\n  - ".join(problems))

    # g. log("ok", ...) one summary line (how many PDFs, total size), then return sources.
    total_size = sum(s["size"] for s in sources.values())
    log("ok", f"{len(sources)} PDFs in gs://{config.GCS_BUCKET}/{config.GCS_DOCS_PREFIX}/ "
              f"({total_size / 1024:.0f} KB)")
    return sources


# -----------------------------------------------------------------------------
# 4. Parse
# -----------------------------------------------------------------------------

def parse_options():
    """Layout Parser settings: chunk size (a maximum, not a target) and headings kept on each chunk.

    Every setting here must also be in cache_path's settings text.
    """
    from google.cloud import documentai

    return documentai.ProcessOptions(layout_config=documentai.ProcessOptions.LayoutConfig(
        chunking_config=documentai.ProcessOptions.LayoutConfig.ChunkingConfig(
            chunk_size=config.CHUNK_SIZE, include_ancestor_headings=config.INCLUDE_ANCESTOR_HEADINGS)))


def cache_path(row: dict, source: dict):
    """output/parsed/<doc_id>_v<version>__<key>.json, where the key covers everything that changes the result.

    Same file + same settings -> same path -> parsed once, read back after that.
    """
    # a. Everything that changes the parse result. Keep it in step with parse_options():
    #    a setting added there and not here would let a rerun read an old, different parse.
    settings = f"{config.DOCUMENT_AI_PROCESSOR_VERSION}|{config.CHUNK_SIZE}|{config.INCLUDE_ANCESTOR_HEADINGS}"

    # b. The file's content (MD5 from step 3) + the settings, as a short code that is safe in a file name.
    key = hashlib.sha256(f"{source['md5']}|{settings}".encode("utf-8")).hexdigest()[:16]

    # c. doc_id and version first, so you can tell the files apart in output/parsed/.
    return config.PARSED_DIR / f"{row['doc_id']}_v{row['version']}__{key}.json"


def parse_one(client, version_name: str, uri: str) -> dict:
    """One online Document AI call for one PDF in the bucket; returns the result as plain JSON (a dict)."""
    from google.cloud import documentai

    request = documentai.ProcessRequest(
        name=version_name,
        gcs_document=documentai.GcsDocument(gcs_uri=uri, mime_type="application/pdf"),
        process_options=parse_options())
    document = client.process_document(request=request, timeout=120).document
    return json.loads(documentai.Document.to_json(document))   # keys come back camelCase


def read_cached(path) -> dict | None:
    """The saved parse record at path, or None if there is none.

    One of the two places that know where the cache lives (local disk for now).
    Moving the cache to the bucket later changes only these two functions.
    """
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def write_cached(path, record: dict) -> None:
    """Save a parse record at path (local disk for now; see read_cached)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


def parse_all(client, version_name: str, register: list[dict], sources: dict) -> dict[str, dict]:
    """Every registered PDF parsed (or read from the cache). Returns {doc_key: raw Document AI JSON}.

    The first paid step: each parse is billed per page. The cache makes a rerun free:
    the cache file's name covers the file's MD5 and the parse settings (cache_path),
    so a changed PDF or a changed setting is parsed again, and nothing else is.
    """
    from google.api_core.exceptions import InvalidArgument

    parsed = {}

    for row in register:
        key = row["doc_key"]
        source = sources[key]
        path = cache_path(row, source)

        # a. Cached: same file, same settings -> read it back, no Document AI call.
        cached = read_cached(path)
        if cached is not None:
            parsed[key] = cached["document"]
            log("cache", f"{key:18} parse reused ({path.name})")
            continue

        # b. Parse. A file Document AI rejects (broken PDF, too many pages for an online call)
        #    stops the run with its name; other errors (timeout, quota) stop it too, and the
        #    next run skips everything already cached.
        started = time.monotonic()
        try:
            raw = parse_one(client, version_name, source["uri"])
        except InvalidArgument as exc:
            fail(f"Document AI rejected {key} ({source['uri']}): {str(exc)[:200]}")
        seconds = time.monotonic() - started

        # c. Save it with a note of what it is, so each cache file explains itself.
        write_cached(path, {
            "meta": {
                "doc_key": key, "uri": source["uri"], "md5": source["md5"], "generation": source["generation"],
                "processor_version": config.DOCUMENT_AI_PROCESSOR_VERSION,
                "chunk_size": config.CHUNK_SIZE,
                "include_ancestor_headings": config.INCLUDE_ANCESTOR_HEADINGS,
                "parsed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "seconds": round(seconds, 1),
            },
            "document": raw,
        })

        # d. Keep it for steps 5-7 in this run.
        parsed[key] = raw
        chunks = len(raw.get("chunkedDocument", {}).get("chunks", []))
        log("parse", f"{key:18} {chunks:2} chunk(s) in {seconds:.1f}s"
                     f"{'  (OCR)' if row['media'] == 'pdf_scan' else ''}")

    return parsed


def chunk_texts(raw: dict) -> list[str]:
    """The text of each chunk in one Document AI result (camelCase keys, as saved in the cache). Step 5 reuses it."""
    return [chunk.get("content", "") for chunk in raw.get("chunkedDocument", {}).get("chunks", [])]


def quality_gate(register: list[dict], parsed: dict[str, dict]) -> None:
    """Stop before step 6 (embeddings, paid) and step 7 (replaces doc_chunks) if parsing didn't really work.

    Document AI reports success even when OCR read nothing or the wrong file sits under the
    right name, so the result itself is checked. Lists every problem at once.
    """
    problems = []
    total_chunks = 0

    for row in register:
        key = row["doc_key"]

        # a. A result exists at all (parse_all should guarantee it; cheap to check).
        if key not in parsed:
            problems.append(f"{key}: no parse result")
            continue

        # b. It has chunks.
        texts = chunk_texts(parsed[key])
        total_chunks += len(texts)
        if not texts:
            problems.append(f"{key}: the parse returned no chunks")
            continue

        # c. Enough real text: a blank OCR result or an empty page still comes back as "success".
        text = "\n".join(texts).strip()
        if len(text) < MIN_TEXT_CHARS:
            problems.append(f"{key}: only {len(text)} characters of text (expected at least {MIN_TEXT_CHARS})")
            continue

        # d. Its own ID is in its text (every runbook and postmortem prints it in the title):
        #    proves OCR really read the scan, and that this is the file the register means.
        if row["doc_id"] not in text:
            scan = " (scan: OCR may have failed)" if row["media"] == "pdf_scan" else ""
            problems.append(f"{key}: {row['doc_id']} not found in its own text{scan}; "
                            "OCR didn't read it, or this is the wrong file")

    # e. Stop once, with everything that's wrong.
    if problems:
        fail(f"{len(problems)} parsed document(s) failed the quality gate:\n  - " + "\n  - ".join(problems))

    # f. All good.
    log("ok", f"{len(register)} documents parsed, {total_chunks} chunks, every document's own ID found")


# -----------------------------------------------------------------------------
# 5. Chunks
# -----------------------------------------------------------------------------

def clean_text(text: str) -> str:
    """The parser's text without the information table, and without runs of blank lines.

    Only table lines ABOVE the "# title" are dropped: the PDF's information table always sits
    there (and repeats the register, sometimes garbled). A table in the body is real content
    and stays. With no title line, nothing is dropped.
    """
    lines = text.splitlines()

    # a. Drop the information table: table rows before the first "# " title line.
    title_at = next((i for i, line in enumerate(lines) if line.startswith("# ")), 0)
    lines = [line for i, line in enumerate(lines) if not (i < title_at and TABLE_LINE.match(line))]

    # b. Squeeze 3+ newlines down to one blank line, then trim the ends.
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def split_sections(text: str, fallback_title: str) -> tuple[str, list[tuple[str, str]]]:
    """(title line, [(section label, section text), ...]) from one cleaned document.

    Splits at every heading of level 2 or deeper, and keeps the headings above each piece:
    a "### Credit hold" under "## Checks" becomes the section "Checks > Credit hold", whose
    text starts with "## Checks" then "### Credit hold". So a subsection never loses its
    context, and a heading the parser got one level wrong (PM-2026-004's "### Fix") still
    gets its own section.

    The title is the first line starting with "# " (one #); if there is none, "# " + fallback_title.
    Text before the first heading is the section "Introduction". No headings at all -> one section.
    A heading with no text of its own (directly followed by a deeper heading) is not a section;
    it appears as the parent of the ones below it.
    """
    lines = text.splitlines()
    title = next((line for line in lines if line.startswith("# ")), None)
    if title is None:
        title = f"# {fallback_title}"
    else:
        lines.remove(title)                          # the title goes on top of every chunk later, not in a section

    sections: list[tuple[str, str]] = []
    stack: list[tuple[int, str]] = []                # open headings, outermost first: (level, heading line)
    body: list[str] = []                             # lines of the piece being collected

    def save() -> None:
        """Close the current piece: keep it if it has text of its own."""
        if not "\n".join(body).strip():
            return
        if not stack:                                # text before any heading
            sections.append(("Introduction", "\n".join(body).strip()))
            return
        label = " > ".join(HEADING.match(line).group(2).strip() for _, line in stack)
        sections.append((label, "\n".join([line for _, line in stack] + body).strip()))

    for line in lines:
        match = HEADING.match(line)
        if not match:
            body.append(line)
            continue
        save()                                       # the previous piece ends where this heading starts
        body = []
        level = len(match.group(1))
        while stack and stack[-1][0] >= level:       # close open headings at this level or deeper
            stack.pop()
        stack.append((level, line))
    save()                                           # the last piece

    # No headings at all: one section, named after the title.
    if len(sections) == 1 and sections[0][0] == "Introduction":
        sections = [(title[2:].strip(), sections[0][1])]
    return title, sections


def build_chunks(register: list[dict], sources: dict, parsed: dict) -> list[dict]:
    """One row per section, for every registered document: text + labels from the register + provenance.

    Pure Python: works from the cached parses, so changing the split rule never re-parses.
    Each chunk's text starts with the document title, then its section's headings, then the
    section itself, so a chunk read on its own still says which document and section it is.
    """
    chunks = []
    for row in register:
        key = row["doc_key"]
        source = sources[key]

        # a. The parser's text, without the information table.
        text = clean_text("\n".join(chunk_texts(parsed[key])))

        # b. Title + sections (each with its parent headings); the register's title if the parser lost it.
        title, sections = split_sections(text, row["title"])

        # c. One chunk per section.
        for index, (label, section_text) in enumerate(sections, start=1):
            chunk_text = f"{title}\n\n{section_text}"
            chunks.append({
                "chunk_id": f"{key}#{index}",
                "chunk_index": index,
                "section": label,                                   # e.g. "Checks" or "Root cause > Fix"
                "text": chunk_text,
                "chars": len(chunk_text),
                **{name: row.get(name) for name in CHUNK_LABELS},   # from the register, never the PDF
                # provenance: which exact file and parser produced it
                "source_uri": source["uri"],
                "source_md5": source["md5"],
                "source_generation": source["generation"],
                "processor_version": config.DOCUMENT_AI_PROCESSOR_VERSION,
            })
    return chunks


def summarize_chunks(register: list[dict], chunks: list[dict]) -> None:
    """Step 5's check: every registered document produced at least one chunk, with unique IDs.

    Logs one line per document (its sections) and the total. A document with no chunks
    would silently drop out of search once step 7 replaces doc_chunks, so it stops the run.
    """
    problems = []

    # a. Chunks per document, in register order.
    by_doc: dict[str, list[dict]] = {row["doc_key"]: [] for row in register}
    for chunk in chunks:
        by_doc.setdefault(chunk["doc_key"], []).append(chunk)

    # b. Every registered document has chunks; no chunk belongs to an unregistered one.
    for key, doc_chunks in by_doc.items():
        if not doc_chunks:
            problems.append(f"{key}: no chunks (no text left after cleaning, or no sections found)")
    registered = {row["doc_key"] for row in register}
    for key in sorted(set(by_doc) - registered):
        problems.append(f"{key}: chunks for a document that isn't in the register")

    # c. Chunk IDs are unique (they become the table's key in step 7).
    ids = [chunk["chunk_id"] for chunk in chunks]
    for chunk_id in sorted({i for i in ids if ids.count(i) > 1}):
        problems.append(f"{chunk_id}: chunk ID used {ids.count(chunk_id)} times")

    if problems:
        fail(f"{len(problems)} problem(s) building chunks:\n  - " + "\n  - ".join(problems))

    # d. One line per document, then the total.
    for key, doc_chunks in by_doc.items():
        log("chunks", f"{key:18} {len(doc_chunks)}  {', '.join(c['section'] for c in doc_chunks)}")
    sizes = [chunk["chars"] for chunk in chunks]
    log("ok", f"{len(chunks)} chunks from {len(by_doc)} documents "
              f"({min(sizes)}-{max(sizes)} characters each)")


# -----------------------------------------------------------------------------
# 6. Embed
# -----------------------------------------------------------------------------

def embedding_cache_path(text: str):
    """output/cache/embeddings/<key>.json: the key covers everything that changes the vector."""
    from orchestrator.retrieval import embeddings

    # The text itself is the content here, like the MD5 was for the parse.
    settings = f"{config.EMBEDDING_MODEL}|{config.EMBEDDING_DIMENSION}|{embeddings.DOCUMENT}"
    key = hashlib.sha256(f"{settings}|{text}".encode("utf-8")).hexdigest()[:24]
    return EMBED_DIR / f"{key}.json"


def embed_chunks(chunks: list[dict]) -> None:
    """Add "embedding", "embedding_model" and "embedding_dimension" to every chunk (in place).

    Cached by text + model + dimension + task type: a rerun embeds nothing unless a chunk changed.
    """
    from orchestrator.retrieval import embeddings

    new, reused = 0, 0
    for chunk in chunks:
        path = embedding_cache_path(chunk["text"])

        # a. Cached: read the vector back, no call.
        if path.exists():
            with open(path, "r", encoding="utf-8") as f:
                vector = json.load(f)
            reused += 1

        # b. Otherwise embed it (a failure stops the run, naming the chunk) and save it.
        else:
            try:
                vector = embeddings.embed(chunk["text"], embeddings.DOCUMENT)
            except Exception as exc:
                fail(f"could not embed {chunk['chunk_id']}: {exc}")
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(vector, f)
            new += 1

        # c. Attach it, with the model and dimension it was made with (search compares like with like).
        chunk["embedding"] = vector
        chunk["embedding_model"] = config.EMBEDDING_MODEL
        chunk["embedding_dimension"] = config.EMBEDDING_DIMENSION

    # d. One summary line.
    log("ok", f"{len(chunks)} chunks embedded ({new} new, {reused} from the cache), "
              f"{config.EMBEDDING_MODEL} at {config.EMBEDDING_DIMENSION} dimensions")


def check_embeddings(chunks: list[dict]) -> None:
    """Every chunk has a vector of the right length, with real numbers (before step 7 saves them)."""
    problems = []
    for chunk in chunks:
        vector = chunk.get("embedding")
        if vector is None:
            problems.append(f"{chunk['chunk_id']}: missing embedding")
        elif len(vector) != config.EMBEDDING_DIMENSION:
            problems.append(f"{chunk['chunk_id']}: embedding has {len(vector)} values, "
                            f"expected {config.EMBEDDING_DIMENSION}")
        elif all(v == 0 for v in vector):
            problems.append(f"{chunk['chunk_id']}: embedding is all zeros")

    if problems:
        fail(f"{len(problems)} chunk(s) have a bad embedding:\n  - " + "\n  - ".join(problems))


# -----------------------------------------------------------------------------
# 7. Save
# -----------------------------------------------------------------------------

def chunk_rows(chunks: list[dict]) -> list[dict]:
    """The chunks as table rows: only the schema's columns, dates as text, one shared ingest time.

    Pure Python, so the rows can be checked before anything is written.
    """
    columns = [name for name, *_ in CHUNKS_SCHEMA]
    ingested_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = []
    for chunk in chunks:
        row = {name: chunk.get(name) for name in columns if name != "ingested_at"}
        for name in ("effective_date", "incident_date"):
            if hasattr(row[name], "isoformat"):            # a date from BigQuery -> "2026-02-15"
                row[name] = row[name].isoformat()
        row["ingested_at"] = ingested_at
        rows.append(row)
    return rows


def save_chunks(bq, rows: list[dict]) -> str:
    """Replace doc_chunks with these rows in one load job (WRITE_TRUNCATE). Returns the table id.

    One job that fully succeeds or fully fails: search never sees a half-written index, and
    a failed load leaves the previous index in place.
    """
    from google.cloud import bigquery

    table = config.table_id(config.BQ_DOC_CHUNKS_TABLE)
    job = bq.load_table_from_json(rows, table, job_config=bigquery.LoadJobConfig(
        schema=[bigquery.SchemaField(n, t, mode=m, description=d) for n, t, m, d in CHUNKS_SCHEMA],
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        destination_table_description="Runbook and postmortem chunks with embeddings (scripts/ingest_docs.py). "
                                      "Search keeps only the register's current doc_keys at question time."))
    job.result()                                           # wait; raises if BigQuery rejected the load
    log("load", f"{table}: {job.output_rows} rows (job {job.job_id})")
    return table


# -----------------------------------------------------------------------------
# 8. Verify
# -----------------------------------------------------------------------------

DISTANCE_TYPES = ("COSINE", "DOT_PRODUCT", "EUCLIDEAN")    # what BigQuery VECTOR_SEARCH supports


def vector_search(bq, question: str, doc_keys: list[str] | None = None, top_k: int = PROBE_TOP_K,
                  distance_type: str = "COSINE", query_vector: list[float] | None = None) -> list[dict]:
    """The top_k chunks closest to a question, with BigQuery VECTOR_SEARCH (cosine by default).

    doc_keys limits the search to those documents (e.g. the register's current versions); None
    searches everything. The filter is an array parameter, not a JOIN: VECTOR_SEARCH rejects a
    JOIN in its base query. query_vector skips embedding the question again (evaluations compare
    several distance types on the same question).
    """
    from google.cloud import bigquery
    from orchestrator.retrieval import embeddings

    if distance_type not in DISTANCE_TYPES:
        raise ValueError(f"distance_type must be one of {DISTANCE_TYPES}, got {distance_type!r}")
    table = config.table_id(config.BQ_DOC_CHUNKS_TABLE)
    where = "WHERE doc_key IN UNNEST(@doc_keys)" if doc_keys is not None else ""
    sql = f"""
        SELECT base.chunk_id, base.doc_key, base.section, distance
        FROM VECTOR_SEARCH(
          (SELECT chunk_id, doc_key, section, embedding FROM `{table}` {where}),
          'embedding',
          (SELECT @query AS embedding),
          top_k => {int(top_k)},
          distance_type => '{distance_type}')
        ORDER BY distance"""
    vector = query_vector if query_vector is not None else embeddings.embed(question, embeddings.QUERY)
    params = [bigquery.ArrayQueryParameter("query", "FLOAT64", vector)]
    if doc_keys is not None:
        params.append(bigquery.ArrayQueryParameter("doc_keys", "STRING", doc_keys))
    return [dict(r) for r in bq.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params)).result()]


def verify(bq, register: list[dict], rows: list[dict]) -> None:
    """The table holds what was written, and search finds what it should. Lists every problem at once."""
    from google.cloud import bigquery

    problems = []
    table = config.table_id(config.BQ_DOC_CHUNKS_TABLE)

    # a. Row count, chunks per document and vector lengths, as BigQuery sees them.
    stored = {r["doc_key"]: dict(r) for r in bq.query(f"""
        SELECT doc_key, COUNT(*) AS chunks,
               MIN(ARRAY_LENGTH(embedding)) AS min_dim, MAX(ARRAY_LENGTH(embedding)) AS max_dim
        FROM `{table}` GROUP BY doc_key""").result()}
    total = sum(s["chunks"] for s in stored.values())
    log("ok" if total == len(rows) else "FAIL", f"{config.BQ_DOC_CHUNKS_TABLE}: {total} rows (wrote {len(rows)})")
    if total != len(rows):
        problems.append(f"the table has {total} rows, {len(rows)} were written")

    written: dict[str, int] = {}
    for row in rows:
        written[row["doc_key"]] = written.get(row["doc_key"], 0) + 1
    for doc in register:
        key = doc["doc_key"]
        got = stored.get(key, {}).get("chunks", 0)
        if got != written.get(key, 0):
            problems.append(f"{key}: {got} chunks in the table, {written.get(key, 0)} written")
    bad_dims = sorted(k for k, s in stored.items()
                      if s["min_dim"] != config.EMBEDDING_DIMENSION or s["max_dim"] != config.EMBEDDING_DIMENSION)
    if bad_dims:
        problems.append(f"vectors of the wrong length for: {', '.join(bad_dims)}")
    if not problems:
        log("ok", f"every registered document has its chunks ({len(register)}), "
                  f"every vector has {config.EMBEDDING_DIMENSION} numbers")

    # b. Probe searches, limited to the register's current versions, as search will be.
    current = [doc["doc_key"] for doc in register if doc["status"] == "current"]
    for name, question, expected in PROBES:
        found = [hit["doc_key"] for hit in vector_search(bq, question, current)]
        rank = found.index(expected) + 1 if expected in found else None
        log("ok" if rank else "FAIL", f"probe {name:18} -> {expected} at rank {rank or '-'}  {found}")
        if not rank:
            problems.append(f"probe '{name}' didn't return {expected} in the top {PROBE_TOP_K}")

    # c. The superseded version: never returned with the filter. Without the filter it should
    #    show up, which proves the filter is what keeps it out (not luck).
    name, question, superseded = SUPERSEDED_PROBE
    filtered = [hit["doc_key"] for hit in vector_search(bq, question, current)]
    unfiltered = [hit["doc_key"] for hit in vector_search(bq, question, None)]
    if superseded in filtered:
        problems.append(f"superseded {superseded} came back although search keeps only current versions")
    log("FAIL" if superseded in filtered else "ok",
        f"probe {name:18} -> {superseded} {'RETURNED' if superseded in filtered else 'not returned'}"
        f" (without the filter: {'returned' if superseded in unfiltered else 'not in the top ' + str(PROBE_TOP_K)})")

    if problems:
        fail(f"{len(problems)} verification problem(s):\n  - " + "\n  - ".join(problems))


# -----------------------------------------------------------------------------

def main() -> None:
    from google.cloud import bigquery, storage

    started = time.monotonic()
    print(f"project {config.PROJECT_ID} | dataset {config.BQ_DATASET} | bucket gs://{config.GCS_BUCKET}\n")
    bq = bigquery.Client(project=config.PROJECT_ID, location=config.BIGQUERY_LOCATION)
    gcs = storage.Client(project=config.PROJECT_ID)

    log("step", "1. register")
    register = read_register(bq)
    check_register(register)
    log("ok", f"register: {len(register)} documents "
              f"({sum(r['status'] == 'current' for r in register)} current, "
              f"{sum(r['media'] == 'pdf_scan' for r in register)} scanned)")

    log("step", "2. processor")
    docai = docai_client()
    version_name = ensure_processor(docai)        # step 4 parses with this exact version

    log("step", "3. bucket")
    sources = find_sources(gcs, register)        # steps 4 and 5 read uri, md5, generation from it

    log("step", "4. parse")
    parsed = parse_all(docai, version_name, register, sources)     # {doc_key: Document AI result}
    quality_gate(register, parsed)                                 # before anything else is paid for

    log("step", "5. chunks")
    chunks = build_chunks(register, sources, parsed)               # one per section; steps 6-7 use them
    summarize_chunks(register, chunks)

    log("step", "6. embed")
    embed_chunks(chunks)                                           # adds the vectors to the chunks
    check_embeddings(chunks)                                       # before step 7 saves anything

    log("step", "7. save")
    rows = chunk_rows(chunks)
    save_chunks(bq, rows)                                          # replaces doc_chunks in one job

    log("step", "8. verify")
    verify(bq, register, rows)

    print(f"\nINGEST COMPLETE in {time.monotonic() - started:.1f}s: {len(rows)} chunks from "
          f"{len(register)} documents in {config.table_id(config.BQ_DOC_CHUNKS_TABLE)}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("\nInterrupted. Re-run the script: every step is safe to repeat.")
