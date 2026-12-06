import sys
from pathlib import Path

# adk web puts only dev_ui/ on the import path; the agent needs the project root (common/, orchestrator/).
_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from . import agent  # noqa: E402,F401  (adk web finds app / root_agent here)

__all__ = ["agent"]
