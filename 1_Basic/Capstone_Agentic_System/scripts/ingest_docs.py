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
  2. Processor  - to do: get or create the Document AI Layout Parser processor.
  3. Bucket     - to do: every registered PDF is in the bucket.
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

def main() -> None:
    from google.cloud import bigquery

    print(f"project {config.PROJECT_ID} | dataset {config.BQ_DATASET} | bucket gs://{config.GCS_BUCKET}\n")
    bq = bigquery.Client(project=config.PROJECT_ID, location=config.BIGQUERY_LOCATION)

    log("step", "1. register")
    register = read_register(bq)
    check_register(register)
    log("ok", f"register: {len(register)} documents "
              f"({sum(r['status'] == 'current' for r in register)} current, "
              f"{sum(r['media'] == 'pdf_scan' for r in register)} scanned)")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("\nInterrupted. Re-run the script: every step is safe to repeat.")
