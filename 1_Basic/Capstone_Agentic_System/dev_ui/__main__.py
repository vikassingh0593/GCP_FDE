"""python -m dev_ui  ->  adk web on http://127.0.0.1:8000 with the control_tower entry (training only).

The process becomes adk itself (exec), so stopping it stops adk web: nothing is left running.
"""

import os
import sys
from pathlib import Path

adk = os.path.join(os.path.dirname(sys.executable), "adk")
os.execv(adk, [adk, "web", str(Path(__file__).parent), "--host", "127.0.0.1",
               "--port", os.environ.get("ADK_WEB_PORT", "8000")])
