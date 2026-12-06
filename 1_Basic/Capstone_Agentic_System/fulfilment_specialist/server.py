"""Start the Fulfilment Specialist as its own service (terminal 1).

    source .venv/bin/activate && source lab.env
    python -m fulfilment_specialist.server

Check its Agent Card (terminal 2):
    curl -s "$FULFILMENT_AGENT_CARD_URL" | python -m json.tool

Stop it with Ctrl+C to see the orchestrator's partial answer ("fulfilment check unavailable").
"""

from __future__ import annotations

import uvicorn

from common import config


def main() -> None:
    from fulfilment_specialist.fulfilment_agent.agent import build_a2a_app

    print(f"Fulfilment Specialist on http://{config.FULFILMENT_AGENT_HOST}:{config.FULFILMENT_AGENT_PORT} "
          f"| card {config.FULFILMENT_AGENT_CARD_URL} | model {config.SPECIALIST_MODEL} (explanation only)")
    uvicorn.run(build_a2a_app(), host=config.FULFILMENT_AGENT_HOST, port=config.FULFILMENT_AGENT_PORT,
                log_level="warning")


if __name__ == "__main__":
    main()
