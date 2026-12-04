"""Every cloud client, created once per process, from config.

One place for project and location, so a change is one edit; one client per process (a
client loads credentials and opens connections, too slow to repeat per call). Gemini is
keyed by location: embeddings run in EMBEDDING_LOCATION, the agents in GOOGLE_CLOUD_LOCATION.

Inside tests (RCT_OFFLINE=1, set by tests/conftest.py) every function here refuses to
create a client, so an offline test can never reach the cloud by accident.

Errors are raised, never fail(): agents, tools and search use this module too, and a
running service must not exit the process. Scripts decide for themselves.
"""

from __future__ import annotations

import os

from common import config

_genai_clients: dict[str, object] = {}       # location -> Gemini client
_bigquery = None
_storage = None
_rank = None


def _refuse_offline(what: str) -> None:
    """Offline tests get a clear error instead of a real cloud call."""
    if os.environ.get("RCT_OFFLINE") == "1":
        raise RuntimeError(f"{what} client requested in an offline test; use a fake instead")


def genai_client(location: str):
    """The Gemini client (Vertex AI) for one location, e.g. config.EMBEDDING_LOCATION."""
    if location not in _genai_clients:
        _refuse_offline("Gemini")
        from google import genai

        _genai_clients[location] = genai.Client(vertexai=True, project=config.PROJECT_ID, location=location)
    return _genai_clients[location]


def bigquery_client():
    """The BigQuery client for the project, in config.BIGQUERY_LOCATION."""
    global _bigquery
    if _bigquery is None:
        _refuse_offline("BigQuery")
        from google.cloud import bigquery

        _bigquery = bigquery.Client(project=config.PROJECT_ID, location=config.BIGQUERY_LOCATION)
    return _bigquery


def storage_client():
    """The Cloud Storage client for the project."""
    global _storage
    if _storage is None:
        _refuse_offline("Cloud Storage")
        from google.cloud import storage

        _storage = storage.Client(project=config.PROJECT_ID)
    return _storage


def rank_client():
    """The Vertex AI Ranking API client (Discovery Engine), used by search to rerank candidates."""
    global _rank
    if _rank is None:
        _refuse_offline("Ranking API")
        from google.cloud import discoveryengine_v1 as discoveryengine

        _rank = discoveryengine.RankServiceClient()
    return _rank
