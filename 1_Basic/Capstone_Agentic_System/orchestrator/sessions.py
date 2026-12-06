"""The session service: where conversations live.

    local_sqlite   ADK DatabaseSessionService on a SQLite file (output/sessions.db): investigations
                   survive a restart of the web app; sessions are keyed by app, user and session ID, so
                   each analyst only ever sees their own
    vertex         VertexAiSessionService on an Agent Engine (the production step)

No memory service: order and inventory data must always be read live, and recalling old conclusions
would bring back similarity-as-causality.

Compaction (decided in step 7): off. ADK's summarizer calls the model past the harness (uncounted),
and an investigation is a few turns whose evidence must stay word for word. Revisit only if long
sessions hit the context limit, and then count the summarizer's calls in the harness.
"""

from __future__ import annotations

from common import config


def build_session_service():
    if config.SESSION_BACKEND == "vertex":
        from google.adk.sessions import VertexAiSessionService

        return VertexAiSessionService(project=config.PROJECT_ID, location=config.AGENT_ENGINE_LOCATION,
                                      agent_engine_id=config.VERTEX_AGENT_ENGINE_ID)
    from google.adk.sessions import DatabaseSessionService

    config.SESSION_DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    return DatabaseSessionService(db_url=f"sqlite+aiosqlite:///{config.SESSION_DB_FILE}")


def app_name() -> str:
    """Vertex sessions are keyed by the Agent Engine resource; local ones by our app name."""
    if config.SESSION_BACKEND == "vertex":
        return (f"projects/{config.PROJECT_ID}/locations/{config.AGENT_ENGINE_LOCATION}/"
                f"reasoningEngines/{config.VERTEX_AGENT_ENGINE_ID}")
    return config.APP_NAME
