"""C7: the Protect link, the worker's wiring and /healthz, and fake mode."""

from __future__ import annotations

import asyncio
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from protect_visits import db
from protect_visits.config import Config, ConfigError
from protect_visits.protect.cameras import CameraMappingError
from protect_visits.protect.gateway import ProtectError
from protect_visits.testing import FakeProtectGateway, ScriptedPlate, ups_scenario
from protect_visits.timeutil import parse_iso
from protect_visits.worker import fake
from protect_visits.worker.main import Worker, build_gateway
from protect_visits.worker.protect_link import ProtectLink
from protect_visits.worker.webhook import CameraDirectory
from test_c7_support import c7_config, wait_for

T0 = datetime(2026, 12, 17, 15, 0, 0, tzinfo=UTC)


class FlakyGateway(FakeProtectGateway):
    """``connect`` fails ``failures`` times (with ``error``), then works."""

    def __init__(self, config: Config, failures: int, error: Exception | None = None) -> None:
        super().__init__(config)
        self.failures = failures
        self.error = error or ProtectError("connection refused")
        self.list_failures = 0

    async def connect(self) -> None:
        if self.failures > 0:
            self.failures -= 1
            self.connect_calls += 1
            raise self.error
        await super().connect()

    async def list_cameras(self):  # type: ignore[no-untyped-def]
        if self.list_failures > 0:
            self.list_failures -= 1
            raise ProtectError("bootstrap timed out")
        return await super().list_cameras()


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return c7_config(tmp_path)


# -- Protect link --------------------------------------------------------------------------


async def test_link_retries_connect_with_backoff_then_feeds_the_directory(
    config: Config,
) -> None:
    gateway = FlakyGateway(config, failures=3)
    directory = CameraDirectory(config)
    link = ProtectLink(gateway, directory, backoff=(1, 2), check_seconds=300)
    assert directory.resolve("cam-gate") is None
    delays = [await link.step() for _ in range(4)]
    assert delays == [1, 2, 2, 300]
    assert gateway.connect_calls == 4
    assert link.ready() and link.connected
    resolved = directory.resolve("cam-gate")
    assert resolved is not None and resolved.camera.key == "gate"
    status = link.status()
    assert status["ok"] is True and status["consecutive_failures"] == 0
    assert status["last_error"] == "ProtectError: connection refused"


async def test_link_check_failure_marks_protect_unreachable(config: Config) -> None:
    gateway = FlakyGateway(config, failures=0)
    link = ProtectLink(gateway, CameraDirectory(config), backoff=(5,), check_seconds=300)
    assert await link.step() == 300
    gateway.list_failures = 1
    assert await link.step() == 5
    assert link.connected and not link.ready()
    assert await link.step() == 300
    assert link.ready()
    assert gateway.connect_calls == 1  # connected once; later only checks


async def test_link_keeps_retrying_a_camera_mapping_error(config: Config) -> None:
    gateway = FlakyGateway(
        config, failures=2, error=CameraMappingError("camera 'gate': no Protect camera named")
    )
    link = ProtectLink(gateway, CameraDirectory(config), backoff=(0.01,))
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            link.stop()
        await asyncio.sleep(0)

    link._sleep = sleep
    await asyncio.wait_for(link.run(), 5)
    assert link.ready()
    assert sleeps[:2] == [0.01, 0.01]


# -- the worker --------------------------------------------------------------------------


async def test_health_reports_degraded_until_protect_connects(config: Config) -> None:
    gateway = FlakyGateway(config, failures=10**6)
    worker = Worker(config, gateway, serve_http=False, connect_backoff=(0.05,))
    await worker.start()
    transport = httpx.ASGITransport(app=worker.app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://w") as client:
            await wait_for(lambda: gateway.connect_calls >= 2, 5)
            resp = await client.get("/healthz")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "degraded"
            assert data["protect_connected"] is False
            assert data["protect"]["ok"] is False
            assert "connection refused" in data["protect"]["last_error"]
            assert data["queue_depth"] == 0
            assert data["jobs"]["counts"] == {"export": 0, "render": 0, "notify": 0}
            assert data["runner"]["running"] is True
            assert data["webhook"]["accepted"] == 0
            assert data["last_webhook_at"] is None
            assert "fake" not in data and data["fake_protect"] is False

            # Webhooks are still accepted; with no camera list the triggers are dropped.
            payload = gateway.webhook_payload(gateway.add_detection(ups_scenario(T0)[0]))
            hook = f"/hooks/protect/{config.webhook.secret}"
            assert (await client.post(hook, json=payload)).status_code == 204
            data = (await client.get("/healthz")).json()
            assert data["webhook"]["dropped"] == 1 and data["last_webhook_at"] is not None
    finally:
        worker.request_stop("test")
        assert await asyncio.wait_for(worker.wait(), 10) == 0


async def test_worker_exits_1_when_the_webhook_port_is_taken(config: Config) -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        worker = Worker(
            config, FakeProtectGateway(config), host="127.0.0.1", port=port, job_poll_seconds=0.05
        )
        code = await asyncio.wait_for(worker.run(), 15)
    assert code == 1
    assert worker.jobs.status()["running"] is False


async def test_worker_serves_http_and_stops_gracefully(config: Config) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    worker = Worker(config, FakeProtectGateway(config), host="127.0.0.1", port=port)
    task = asyncio.create_task(worker.run())
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:

            async def healthy() -> bool:
                try:
                    return (await client.get("/healthz")).status_code == 200
                except httpx.TransportError:
                    return False

            for _ in range(100):
                if await healthy():
                    break
                await asyncio.sleep(0.05)
            data = (await client.get("/healthz")).json()
            assert data["version"] and "jobs" in data
            bad = await client.post("/hooks/protect/wrong-secret", json={})
            assert bad.status_code == 404
    finally:
        worker.request_stop("test")
        assert await asyncio.wait_for(task, 15) == 0
    conn = db.open_db(config.paths.state_db)
    assert db.list_jobs(conn) == []
    conn.close()


# -- fake mode -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [("1", True), ("true", True), ("YES", True), ("", False), ("0", False), ("no", False)],
)
def test_fake_mode_flag(value: str, expected: bool) -> None:
    assert fake.fake_mode_enabled({"PV_FAKE_PROTECT": value}) is expected
    assert fake.fake_mode_enabled({}) is False


def test_fake_mode_flag_rejects_nonsense() -> None:
    with pytest.raises(ConfigError, match="PV_FAKE_PROTECT"):
        fake.fake_mode_enabled({"PV_FAKE_PROTECT": "maybe"})


def test_scale_scenario_scales_times_and_plate_offsets() -> None:
    scaled = fake.scale_scenario(ups_scenario(T0), T0, 0.1)
    assert [(d.start - T0).total_seconds() for d in scaled] == [0, 0.6, 1.4, 3, 20.5, 21]
    assert scaled[2].end == T0 + timedelta(seconds=20)
    plate = scaled[1].plates[0]
    assert isinstance(plate, ScriptedPlate) and plate.at_offset_seconds == pytest.approx(0.3)
    assert plate.raw == "abc-123"


def test_build_fake_setup_defaults(config: Config) -> None:
    setup = fake.build_fake_setup(config, {}, now=T0)
    assert setup.scenario == "ups" and setup.time_scale == 0.1
    assert setup.base == T0 + timedelta(seconds=5)
    assert setup.gateway.clip_width == 320 and setup.gateway.clip_fps == 5
    info = setup.info()
    hooks = info["webhooks"]
    assert isinstance(hooks, list) and [h["event_id"] for h in hooks] == [
        "ups-1",
        "ups-2",
        "ups-3",
        "ups-4",
        "ups-5",
        "ups-6",
    ]
    first = hooks[0]
    assert parse_iso(first["post_after"]) == T0 + timedelta(seconds=5)
    trigger = first["payload"]["alarm"]["triggers"][0]
    assert trigger == {
        "device": "cam-gate",
        "key": "vehicle",
        "eventId": "ups-1",
        "zones": {"line": [], "loiter": [], "zone": [1]},
    }


def test_build_fake_setup_from_env(config: Config) -> None:
    env = {
        "PV_FAKE_SCENARIO": "single",
        "PV_FAKE_TIME_SCALE": "0.5",
        "PV_FAKE_START_DELAY_SECONDS": "-60",
        "PV_FAKE_CLIP_WIDTH": "160",
        "PV_FAKE_CLIP_HEIGHT": "90",
        "PV_FAKE_CLIP_FPS": "4",
    }
    setup = fake.build_fake_setup(config, env, now=T0)
    [d] = setup.detections
    assert d.start == T0 - timedelta(seconds=60)
    assert d.end == T0 - timedelta(seconds=55)
    assert (setup.gateway.clip_width, setup.gateway.clip_height) == (160, 90)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"PV_FAKE_SCENARIO": "zoo"}, "unknown scenario"),
        ({"PV_FAKE_TIME_SCALE": "0"}, "PV_FAKE_TIME_SCALE"),
        ({"PV_FAKE_TIME_SCALE": "fast"}, "PV_FAKE_TIME_SCALE"),
        ({"PV_FAKE_START_DELAY_SECONDS": "nan"}, "PV_FAKE_START_DELAY_SECONDS"),
        ({"PV_FAKE_CLIP_FPS": "0"}, "PV_FAKE_CLIP_FPS"),
    ],
)
def test_build_fake_setup_rejects_bad_env(
    config: Config, env: dict[str, str], message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        fake.build_fake_setup(config, env, now=T0)


def test_ups_scenario_needs_its_cameras(tmp_path: Path) -> None:
    config = c7_config(tmp_path, PV_CAMERAS="gate:Gate")
    with pytest.raises(ConfigError, match="driveway"):
        fake.build_fake_setup(config, {}, now=T0)
    assert fake.build_fake_setup(config, {"PV_FAKE_SCENARIO": "single"}, now=T0)


def test_build_gateway_selects_fake_only_when_asked(config: Config) -> None:
    gateway, info = build_gateway(config, {"PV_FAKE_PROTECT": "1"})
    assert isinstance(gateway, FakeProtectGateway) and info is not None
    gateway, info = build_gateway(config, {})
    assert not isinstance(gateway, FakeProtectGateway) and info is None
    assert type(gateway).__name__ == "UiprotectGateway"


async def test_fake_worker_health_shows_the_scenario(config: Config) -> None:
    gateway, info = build_gateway(config, {"PV_FAKE_PROTECT": "1"})
    worker = Worker(config, gateway, fake_info=info, serve_http=False)
    await worker.start()
    try:
        transport = httpx.ASGITransport(app=worker.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://w") as client:
            data = (await client.get("/healthz")).json()
        assert data["fake_protect"] is True
        assert data["fake"]["scenario"] == "ups" and len(data["fake"]["webhooks"]) == 6
    finally:
        worker.request_stop("test")
        assert await asyncio.wait_for(worker.wait(), 10) == 0
