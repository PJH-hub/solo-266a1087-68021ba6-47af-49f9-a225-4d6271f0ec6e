"""Container health probe: GET /healthz, exit 0 on success."""

from __future__ import annotations

import json
import os
import sys
import urllib.request

PORT = os.environ.get("PORT", "8080")
URL = f"http://127.0.0.1:{PORT}/healthz"


def main() -> int:
    try:
        with urllib.request.urlopen(URL, timeout=2) as response:
            status = response.status
            body = json.loads(response.read().decode("utf-8"))
        return 0 if status == 200 and body.get("ok") is True else 1
    except Exception as exc:  # noqa: BLE001 - any failure means unhealthy
        print(f"health probe failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
