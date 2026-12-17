"""C7 acceptance 1: the UPS scenario's webhooks, through the real webhook app, produce one
``ready`` visit with every output, using the fake gateway and real ffmpeg.

Simulated time: the scenario is scripted in the past (it ended 40 s before the
webhooks arrive), so the visit can close as soon as every detection is known,
with the spec's real timings (a 218 s visit) and no waiting.
"""

from __future__ import annotations

import json
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx

from protect_visits import db
from protect_visits.models import VisitState
from protect_visits.testing import FakeProtectGateway, ups_scenario
from protect_visits.timeutil import utc_now
from protect_visits.visitfile import read_visit_json
from protect_visits.worker.main import Worker
from test_c7_support import RecordingSender, c7_config, wait_for

UPS_IDS = ["ups-1", "ups-2", "ups-3", "ups-4", "ups-5", "ups-6"]


def _ffprobe(path: Path) -> dict[str, Any]:
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name,profile,pix_fmt,width,height:format=duration",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
    ).stdout
    data: dict[str, Any] = json.loads(out)
    return data


async def test_ups_webhooks_produce_one_ready_visit(tmp_path: Path) -> None:
    config = c7_config(tmp_path, PV_EXPORT_SETTLE_SECONDS="0.2")
    gateway = FakeProtectGateway(config, clip_width=160, clip_height=90, clip_fps=5)
    sender = RecordingSender()
    conn = db.open_db(config.paths.state_db)
    db.add_push_subscription(conn, "https://push.example.test/sub/1", "p256dh-key", "auth-key")

    worker = Worker(
        config,
        gateway,
        push_sender=sender,
        serve_http=False,
        tick_seconds=0.1,
        job_poll_seconds=0.1,
        connect_backoff=(0.1,),
    )
    await worker.start()
    transport = httpx.ASGITransport(app=worker.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://worker") as client:
        try:
            # Protect connected and the startup reconcile done (it found nothing yet).
            await wait_for(
                lambda: worker.link.ready() and worker.runner.last_reconcile_at is not None, 10
            )
            health = (await client.get("/healthz")).json()
            assert health["protect_connected"] is True
            assert health["status"] == "ok"
            assert health["jobs"]["total"] == 0

            # The UPS visit ended 40 s ago; Protect now has its events.
            base = utc_now() - timedelta(seconds=258)
            base = base.replace(microsecond=base.microsecond // 1000 * 1000)  # Protect: ms
            for detection in ups_scenario(base):
                gateway.add_detection(detection)
            hook = f"/hooks/protect/{config.webhook.secret}"
            for event_id in UPS_IDS:
                resp = await client.post(hook, json=gateway.webhook_payload(event_id))
                assert resp.status_code == 204

            def finished() -> bool:
                rows = db.list_visits(conn, limit=10)
                return (
                    len(rows) == 1
                    and rows[0].state is VisitState.READY
                    and db.list_jobs(conn) == []
                )

            await wait_for(finished, 90, interval=0.2)
            health = (await client.get("/healthz")).json()
        finally:
            worker.request_stop("test")
            assert await worker.wait() == 0

    # -- the catalog --------------------------------------------------------------------
    [row] = db.list_visits(conn, limit=10)
    visit = db.get_visit(conn, row.id)
    assert visit is not None
    assert visit.state is VisitState.READY and visit.error is None
    assert sorted(d.event_id for d in visit.detections) == UPS_IDS
    assert visit.start == base and visit.end == base + timedelta(seconds=218)
    assert sorted({p.plate for p in visit.plates}) == ["ABC123"]
    assert row.cameras == ["gate", "driveway", "circle", "porch"]
    assert set(gateway.get_event_calls) >= set(UPS_IDS)  # resolved from the webhooks
    assert worker.webhook_stats.webhooks_accepted == 6
    assert db.list_jobs(conn) == []

    # -- the directory --------------------------------------------------------------------
    assert row.dir is not None
    final = config.paths.data_dir / row.dir
    assert final.name == visit.id and final.is_dir()
    assert not final.with_name(visit.id + ".tmp").exists()
    assert sorted(p.name for p in final.parent.iterdir()) == [visit.id]
    names = sorted(p.name for p in final.iterdir())
    assert names == ["clips", "grid.mp4", "poster.jpg", "sequence.mp4", "visit.json"]
    clips = sorted(p.name for p in (final / "clips").iterdir())
    assert clips == ["circle.mp4", "driveway.mp4", "gate.mp4", "porch.mp4"]

    record = read_visit_json(final)
    assert record.visit == visit
    assert record.outputs is not None
    assert (record.outputs.grid, record.outputs.sequence, record.outputs.poster) == (
        "grid.mp4",
        "sequence.mp4",
        "poster.jpg",
    )
    assert record.window is not None
    assert record.window.start == base - timedelta(seconds=5)
    assert record.window.end == base + timedelta(seconds=223)
    assert [c.key for c in record.cameras] == ["gate", "driveway", "circle", "porch"]
    assert all(c.clip == f"clips/{c.key}.mp4" and c.error is None for c in record.cameras)
    plan = [e.camera_key for e in record.sequence_plan]
    assert plan == ["gate", "driveway", "circle", "porch", "circle", "driveway", "gate"]
    assert record.rendered_at is not None
    raw = json.loads((final / "visit.json").read_text())
    assert raw["schema"] == 1 and raw["state"] == "ready"

    grid = _ffprobe(final / "grid.mp4")
    assert abs(float(grid["format"]["duration"]) - 228.0) <= 0.5
    [stream] = grid["streams"]
    assert (stream["width"], stream["height"], stream["pix_fmt"]) == (320, 180, "yuv420p")
    assert stream["codec_name"] == "h264"
    assert float(_ffprobe(final / "sequence.mp4")["format"]["duration"]) > 10
    [poster] = _ffprobe(final / "poster.jpg")["streams"]
    assert poster["width"] == 640

    # -- exactly one push send attempt -------------------------------------------------------
    assert len(sender.requests) == 1
    payload = json.loads(sender.requests[0].data)
    assert payload["url"] == f"/visits/{visit.id}"
    assert payload["tag"] == visit.id

    # -- health while finished ---------------------------------------------------------------
    assert health["jobs"]["counts"] == {"export": 0, "render": 0, "notify": 0}
    assert health["jobs"]["visits_ready"] == 1
    assert health["jobs"]["notifications"] == 1
    assert health["last_webhook_at"] is not None
    assert health["last_reconcile_at"] is not None
    assert health["queue_depth"] == 0
    assert health["fake_protect"] is False
    conn.close()
