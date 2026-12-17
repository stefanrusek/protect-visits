"""Smoke test (CI only): wait until the web API lists one ``ready`` visit.

Run inside the ``web`` container (web publishes no ports):

    docker compose exec -T web python - < .github/smoke/wait_ready.py

Exits 0 when ``GET /api/visits`` lists exactly one visit and it is ``ready``
(the fake UPS scenario), 1 on a ``failed`` visit, more than one visit, or no
ready visit within ``SMOKE_TIMEOUT`` seconds (default 120).
"""

import json
import os
import sys
import time
import urllib.request

URL = "http://127.0.0.1:8000/api/visits"
TIMEOUT = float(os.environ.get("SMOKE_TIMEOUT", "120"))


def main() -> int:
    deadline = time.monotonic() + TIMEOUT
    last = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(URL, timeout=5) as resp:
                data = json.load(resp)
        except OSError as exc:
            print(f"web API not answering yet: {exc}", flush=True)
            time.sleep(2)
            continue
        visits = data.get("visits") or []
        states = [v.get("state") for v in visits]
        if states != last:
            print(f"visits: {states}", flush=True)
            last = states
        if "failed" in states or len(visits) > 1:
            print(json.dumps(data, indent=2))
            return 1
        if states == ["ready"]:
            print(json.dumps(visits[0], indent=2))
            return 0
        time.sleep(2)
    print(f"no ready visit within {TIMEOUT:.0f} s")
    return 1


if __name__ == "__main__":
    sys.exit(main())
