"""Container health check: python3 -m app.health (HealthCmd in the Quadlet unit).

Exits 0 if the manager answers /api/health with 200 (aria2 running, background loop
turning), 1 otherwise. After a few failures Podman kills the container and systemd
starts it again (HealthOnFailure=kill + Restart=always).
"""

import os
import sys
import urllib.request


def main() -> int:
    port = os.environ.get("MANAGER_PORT", "8091")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=10):
            return 0
    except Exception as exc:  # noqa: BLE001 – any failure means unhealthy
        print(f"unhealthy: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
