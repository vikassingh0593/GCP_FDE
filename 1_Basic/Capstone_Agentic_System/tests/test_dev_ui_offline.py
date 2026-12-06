"""The adk web entry gets a labelled developer identity; the real app stays fail-closed."""

from __future__ import annotations

import asyncio

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from common import config
from tests.test_harness_offline import ScriptedLlm

ANSWER = "OUTCOME: retrieval_answer\nCAUSE: none\nFULFILABLE: not_applicable\nANSWER: hi"


def ask_without_context(app) -> str:
    async def go():
        svc = InMemorySessionService()
        runner = Runner(app=app, session_service=svc)
        session = await svc.create_session(app_name=app.name, user_id="user")
        texts = []
        async for e in runner.run_async(user_id="user", session_id=session.id,
                                        new_message=types.Content(role="user", parts=[types.Part(text="hello")])):
            if e.content and e.content.parts:
                texts += [p.text for p in e.content.parts if p.text]
        return texts[-1]
    return asyncio.run(go())


def test_the_dev_entry_runs_with_a_labelled_dev_identity(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "TRACES_DIR", tmp_path / "traces")
    from dev_ui.control_tower import agent as dev

    dev.app.root_agent.model = ScriptedLlm(model="s", script=[ANSWER])
    assert ask_without_context(dev.app).startswith("OUTCOME: retrieval_answer")
    row = list(dev.HARNESS.finished.values())[-1]
    assert row["user"] == "dev-ui-user" and row["environment"] == "dev-ui"


def test_the_real_app_still_refuses_a_request_without_context(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LOGS_DIR", tmp_path / "logs")
    from orchestrator.order_exception_agent.agent import build_app

    app, _ = build_app()
    app.root_agent.model = ScriptedLlm(model="s", script=[ANSWER])
    assert ask_without_context(app).startswith("HARNESS_STOP")
