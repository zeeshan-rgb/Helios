"""Dashboard-only harness for headless UI checks: serves the real HTTP server + UI on Helios's port
with the provider brain, WITHOUT the voice daemon, orb, tray, scheduler or warm-up (no gateway or
MCP servers are started). Refuses to run while the real Helios is up. Ctrl+C to stop.

    .venv\\Scripts\\python.exe tools\\ui_harness.py
"""

from __future__ import annotations

import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from helios import conf, db, server  # noqa: E402
from helios.permissions import PendingRegistry  # noqa: E402
from helios.provider_brain import ProviderBrain  # noqa: E402


def main() -> int:
    try:
        urllib.request.urlopen(conf.BASE_URL + "/health", timeout=2)
        print("Helios is running - stop it first (this harness uses the same port).")
        return 1
    except Exception:
        pass
    db.init()
    hub = server.Hub()
    perms = PendingRegistry()
    brain = ProviderBrain(emit=hub.publish, perms=perms)     # never warmed: no gateway / MCP start
    httpd = server.start(brain, perms, hub)
    print(f"UI harness on {conf.BASE_URL} (Ctrl+C to stop)", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    httpd.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
