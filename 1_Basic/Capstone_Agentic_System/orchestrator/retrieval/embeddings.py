"""Embeddings with gemini-embedding-001 on Vertex AI, shared by ingest (chunks) and search (questions).

One model and one dimension for both sides, from config: vectors from different models or
dimensions can't be compared. Chunks use RETRIEVAL_DOCUMENT, questions RETRIEVAL_QUERY: the
model places a question near the passage that answers it only when each side says which it is.

Errors are raised, never fail(): this module also runs inside the agent later, and a running
service must not exit the process. The caller (e.g. scripts/ingest_docs.py) decides what to do.

The Gemini client comes from common/clients.py (one per process, per location). Each call has
a time limit (MODEL_TIMEOUT_SECONDS): a stalled request raises instead of waiting.
"""

from __future__ import annotations

from common import config
from common.clients import genai_client

DOCUMENT = "RETRIEVAL_DOCUMENT"     # task type for chunks (ingest)
QUERY = "RETRIEVAL_QUERY"           # task type for questions (search, later)


def embed(text: str, task_type: str) -> list[float]:
    """One text -> its vector (config.EMBEDDING_DIMENSION numbers). Raises on a problem, never fail()."""
    from google.genai import types

    response = genai_client(config.EMBEDDING_LOCATION).models.embed_content(
        model=config.EMBEDDING_MODEL,
        contents=text,
        config=types.EmbedContentConfig(
            task_type=task_type,
            output_dimensionality=config.EMBEDDING_DIMENSION,
            http_options=types.HttpOptions(timeout=config.MODEL_TIMEOUT_SECONDS * 1000)))   # milliseconds
    vector = list(response.embeddings[0].values)
    if len(vector) != config.EMBEDDING_DIMENSION:                   # never store a wrong-size vector
        raise ValueError(f"embedding vector has {len(vector)} values, expected {config.EMBEDDING_DIMENSION}")
    return vector
