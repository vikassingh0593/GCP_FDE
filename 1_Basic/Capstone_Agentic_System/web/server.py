"""Start the web app (terminal 2; start the Fulfilment Specialist first in terminal 1).

    source .venv/bin/activate && source lab.env
    python -m web.server

Open http://127.0.0.1:8080
"""

from __future__ import annotations

import uvicorn

from common import config


def main() -> None:
    print(f"Control tower on http://{config.WEB_HOST}:{config.WEB_PORT} | orchestrator {config.ORCHESTRATOR_MODEL} "
          f"| sessions {config.SESSION_BACKEND} ({config.SESSION_DB_FILE.name}) | specialist "
          f"{config.FULFILMENT_AGENT_CARD_URL}")
    uvicorn.run("web.api:api", host=config.WEB_HOST, port=config.WEB_PORT, log_level="warning")


if __name__ == "__main__":
    main()
