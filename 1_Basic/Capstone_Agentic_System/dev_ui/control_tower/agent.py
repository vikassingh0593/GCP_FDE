"""The orchestrator in ADK's developer UI (`adk web`), for watching a question travel step by step.

    python -m dev_ui            (or: adk web dev_ui --port 8000), then open http://127.0.0.1:8000

`adk web` sends no trusted context (no correlation ID, no user), so the real app's harness refuses it:
that is fail-closed, on purpose. This entry adds ONE plugin in front of the harness that fills in a
clearly labelled developer context (user "dev-ui-<adk user>", environment "dev-ui") when none was
sent. Everything else is the real thing: the same agent, instruction, tools, answer guard, harness
budgets and the Fulfilment Specialist over A2A.

Training only: it refuses to load unless LAB_ENVIRONMENT is "training". The web app (web/) and the
CLI never use it, so they stay fail-closed.
"""

from __future__ import annotations

from google.adk.agents.run_config import RunConfig
from google.adk.apps import App
from google.adk.plugins.base_plugin import BasePlugin

from common import config
from common.harness.context import RequestContext, from_metadata, new_correlation_id
from orchestrator.order_exception_agent.agent import build_app

if config.LAB_ENVIRONMENT != "training":
    raise RuntimeError("dev_ui is for training only: it gives adk web a developer identity")


class DevContextPlugin(BasePlugin):
    """Before the harness: no trusted context -> a labelled developer one (never in the real app)."""

    def __init__(self):
        super().__init__(name="dev_context")

    async def before_run_callback(self, *, invocation_context):
        run_config = invocation_context.run_config or RunConfig()
        if from_metadata(run_config.custom_metadata) is None:
            ctx = RequestContext(correlation_id=new_correlation_id(), user=f"dev-ui-{invocation_context.user_id}",
                                 session_id=invocation_context.session.id, environment="dev-ui")
            run_config.custom_metadata = {**(run_config.custom_metadata or {}), **ctx.to_metadata()}
            invocation_context.run_config = run_config
        return None


_real, HARNESS = build_app()
# The folder name is the app name adk web uses; plugins run in order, so the dev context comes first.
app = App(name="control_tower", root_agent=_real.root_agent, plugins=[DevContextPlugin(), *_real.plugins])
root_agent = app.root_agent
