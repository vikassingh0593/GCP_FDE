"""Turn the runbook and postmortem PDFs into the searchable doc_chunks table.

Run from Capstone_Agentic_System/, after `python -m scripts.load_data`:

    python -m scripts.ingest_docs

Steps (built one at a time; the ones marked "to do" aren't written yet):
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
  4. Parse      - to do: Layout Parser reads each PDF (OCR for the scan).
  5. Chunks     - to do: one chunk per section, labelled from the register.
  6. Embed      - to do: RETRIEVAL_DOCUMENT embeddings.
  7. Save       - to do: WRITE_TRUNCATE into doc_chunks.
  8. Verify     - to do: counts per document and probe searches.

Both versions of a document are ingested (current and superseded): search keeps
only the register's current versions at question time, and the superseded one
in the index is what proves that filter works.
"""

from __future__ import annotations

import re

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

    parent =client.common_location_path(config.PROJECT_ID, config.DOCUMENT_AI_LOCATION)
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

def main() -> None:
    from google.cloud import bigquery, storage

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

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("\nInterrupted. Re-run the script: every step is safe to repeat.")
