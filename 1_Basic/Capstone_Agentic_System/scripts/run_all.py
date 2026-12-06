"""Start the whole system in one terminal; Ctrl+C stops it and cleans up.

    source .venv/bin/activate && source lab.env
    python -m scripts.run_all                    # specialist + web app + adk web
    python -m scripts.run_all --keep-sessions    # on exit, keep output/sessions.db (past investigations)

Starts, in this order, each waited for until it answers:
    Fulfilment Specialist   http://127.0.0.1:8001/.well-known/agent-card.json
    web app                 http://127.0.0.1:8080          sign in, ask, Inspect shows the trace
    adk web (dev UI)        http://127.0.0.1:8000/dev-ui/  pick control_tower: events and Trace tab

Each service's output goes to output/logs/services/<name>.log. On Ctrl+C (or if one stops), all three
are stopped and scripts/cleanup.py frees the runtime files (logs, traces, sessions unless kept). An eval or
CLI run started separately is left running; `python -m scripts.cleanup` stops those too.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone

import httpx

from common import config
from scripts import cleanup

SERVICES = [  # (name, module, URL that answers when it's ready)
    ("specialist", "fulfilment_specialist.server", config.FULFILMENT_AGENT_CARD_URL),
    ("web", "web.server", f"http://{config.WEB_HOST}:{config.WEB_PORT}/api/runtime"),
    ("adk-web", "dev_ui", "http://127.0.0.1:8000/list-apps"),
]
READY_TIMEOUT_SECONDS = 90


def wait_ready(url: str, process: subprocess.Popen) -> bool:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            if httpx.get(url, timeout=2).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(1)
    return False


def data_age_note() -> str:
    manifest = json.loads((config.ROOT / "data" / "tables" / "manifest.json").read_text())
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(manifest["generated_at"].replace("Z", "+00:00")))
    minutes = age.total_seconds() / 60
    if minutes > config.ORDER_MAX_AGE_MINUTES:
        return (f"The data is {minutes / 60:.1f} h old: answers will say stale. Reload it first: "
                "python data/generate_data.py && python -m scripts.load_data")
    return f"Data generated {minutes:.0f} min ago (fresh for {config.ORDER_MAX_AGE_MINUTES} min)."


def main() -> None:
    parser = argparse.ArgumentParser(description="Start the specialist, the web app and adk web; Ctrl+C stops all.")
    parser.add_argument("--keep-sessions", action="store_true", help="keep output/sessions.db on exit")
    args = parser.parse_args()

    busy = cleanup.process_targets()
    if busy:
        sys.exit(f"Already running from this project: {sorted(busy)}. Stop them first: python -m scripts.cleanup")
    print(data_age_note(), flush=True)
    log_dir = config.OUTPUT_DIR / "logs" / "services"
    log_dir.mkdir(parents=True, exist_ok=True)

    started: list[tuple[str, subprocess.Popen]] = []
    try:
        for name, module, url in SERVICES:
            log = open(log_dir / f"{name}.log", "w")
            process = subprocess.Popen([sys.executable, "-W", "ignore", "-m", module], cwd=config.ROOT,
                                       stdout=log, stderr=subprocess.STDOUT)
            started.append((name, process))
            if not wait_ready(url, process):
                raise RuntimeError(f"{name} didn't start; see {log_dir / (name + '.log')}")
            print(f"  ready  {name:<10} {url.replace('/api/runtime', '').replace('/list-apps', '/dev-ui/')}", flush=True)
        print("\nAll running. Ctrl+C stops everything and cleans up.", flush=True)
        while all(p.poll() is None for _, p in started):
            time.sleep(1)
        stopped = [name for name, p in started if p.poll() is not None]
        print(f"\n{', '.join(stopped)} stopped on its own; see {log_dir}")
    except KeyboardInterrupt:
        print("\nStopping...")
    except RuntimeError as exc:
        print(f"\n{exc}")
    finally:
        cleanup.stop([p.pid for _, p in started])                  # only the services it started
        keep = (config.OUTPUT_DIR / "sessions.db",) if args.keep_sessions else ()
        keep += (config.OUTPUT_DIR / "evals",)                       # eval results are kept for docs/evaluation.md
        cleanup.run(keep=keep, stop_processes=False)


if __name__ == "__main__":
    main()
