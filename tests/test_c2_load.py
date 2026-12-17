"""C2 acceptance 4: 50 requests per second for 10 seconds, every response under 100 ms.

In-process (ASGI transport, no network). The 500 requests are sent on a
schedule ten times faster than the spec's 50 per second (one every 2 ms), so
the test takes about a second while loading the app harder than required.
Each latency runs from the request's scheduled send time to its response.
"""

from __future__ import annotations

import asyncio
import json
import queue
import time

import httpx

from protect_visits.models import DetectionSignal
from protect_visits.worker.webhook import create_webhook_app
from test_c2_support import HOOK, NOW, config, directory, example_payload

RATE_PER_SECOND = 50
DURATION_SECONDS = 10
TOTAL = RATE_PER_SECOND * DURATION_SECONDS
SPEEDUP = 10
INTERVAL = 1 / (RATE_PER_SECOND * SPEEDUP)
LIMIT_SECONDS = 0.100


async def test_load_every_response_under_100ms() -> None:
    signals: queue.Queue[DetectionSignal] = queue.Queue()
    app = create_webhook_app(
        config(), signals.put_nowait, camera_resolver=directory(), clock=lambda: NOW
    )
    bodies = [json.dumps(example_payload(event_id=f"ev-{i}")).encode() for i in range(TOTAL)]
    headers = {"content-type": "application/json"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://worker") as client:
        # Warm up (first-request imports and route compilation are not load).
        assert (await client.get("/healthz")).status_code == 200

        start = time.perf_counter()

        async def one(i: int) -> tuple[int, float]:
            scheduled = start + i * INTERVAL
            await asyncio.sleep(max(0.0, scheduled - time.perf_counter()))
            resp = await client.post(HOOK, content=bodies[i], headers=headers)
            return resp.status_code, time.perf_counter() - scheduled

        results = await asyncio.gather(*(one(i) for i in range(TOTAL)))

    statuses = {status for status, _ in results}
    latencies = sorted(latency for _, latency in results)
    assert statuses == {204}
    assert latencies[-1] < LIMIT_SECONDS, f"slowest {latencies[-1] * 1000:.1f} ms"
    assert signals.qsize() == TOTAL
