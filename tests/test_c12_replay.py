"""C12: replay a past window (runner, grouper, worker endpoint, CLI, and end to end).

Acceptance (spec C12):
1. Replaying the UPS window after the live run feeds nothing; replaying it into a
   fresh catalog makes one ``replayed`` visit with the live run's detections, a
   ready grid and sequence, and a push titled "Replay: ...".
2. The same replay twice feeds nothing the second time.
3. 409 while a visit is open; 404 on a wrong secret; a window over 6 hours,
   ``--to`` not after ``--from`` and an unknown camera are refused clearly.
4. ``--dry-run`` feeds nothing and lists what a real run would feed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from c0_samples import make_config, make_record, make_visit
from protect_visits import cli, db
from protect_visits.config import Config
from protect_visits.grouper import Grouper
from protect_visits.models import Detection, DetectionSignal, VisitState
from protect_visits.push import format_visit_payload
from protect_visits.replay import ReplayRequest, parse_local_time
from protect_visits.testing import FakeClock, FakeProtectGateway, ScriptedDetection, ups_scenario
from protect_visits.timeutil import to_iso_z, utc_now
from protect_visits.visitfile import read_visit_json, write_visit_json
from protect_visits.worker.main import Worker
from protect_visits.worker.runner import STATE_KEY, ReplayBusyError, VisitRunner
from protect_visits.worker.webhook import (
    CameraDirectory,
    ReplayRefusedError,
    WebhookPathRedactor,
    create_webhook_app,
)
from test_c3_runner import Harness, stored_visits
from test_c7_support import RecordingSender, c7_config, wait_for
from test_c9_support import NOW as WEB_NOW
from test_c9_support import build_client, open_config, seed_visit

UPS_IDS = ["ups-1", "ups-2", "ups-3", "ups-4", "ups-5", "ups-6"]
BASE = datetime(2026, 12, 16, 19, 5, 0, tzinfo=UTC)  # 14:05 in New York
NOW = BASE + timedelta(days=1)
NY = ZoneInfo("America/New_York")


async def no_sleep(_seconds: float) -> None:
    await asyncio.sleep(0)


@pytest.fixture
def config() -> Config:
    return make_config()


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.open_db(tmp_path / "catalog.sqlite")
    yield c
    c.close()


def window(start_offset: float = -60, end_offset: float = 300) -> tuple[datetime, datetime]:
    return BASE + timedelta(seconds=start_offset), BASE + timedelta(seconds=end_offset)


class Rig:
    """A runner whose Protect holds yesterday's UPS visit; the clock is ``NOW``."""

    def __init__(
        self,
        config: Config,
        conn: sqlite3.Connection,
        extra: list[ScriptedDetection] | None = None,
    ) -> None:
        self.config = config
        self.conn = conn
        self.clock = FakeClock(NOW)
        self.gateway = FakeProtectGateway(
            config, [*ups_scenario(BASE), *(extra or [])], clock=self.clock
        )
        self.queue: asyncio.Queue[DetectionSignal] = asyncio.Queue()
        self.runner = self.new_runner()

    def new_runner(self) -> VisitRunner:
        return VisitRunner(
            self.config, self.gateway, self.conn, self.queue, clock=self.clock, sleep=no_sleep
        )

    async def ticks(self, seconds: int = 3) -> None:
        for _ in range(seconds):
            self.clock.advance(1)
            await self.runner.tick()


def expected(gateway: FakeProtectGateway) -> list[Detection]:
    return [gateway.expected_detection(e) for e in UPS_IDS]


# -- the runner ----------------------------------------------------------------------------


async def test_replay_after_the_live_run_feeds_nothing(
    config: Config, conn: sqlite3.Connection
) -> None:
    clock = FakeClock(BASE)
    h = Harness(config, conn, ups_scenario(BASE), clock=clock)
    await h.runner.start()
    await h.run(0, 260)
    [live] = stored_visits(conn)
    assert not live.replayed

    result = await h.runner.replay(*window())
    assert result.detections == [] and result.skipped == 6 and not result.dry_run
    for _ in range(5):
        clock.advance(1)
        await h.runner.tick()
    assert [v.id for v in stored_visits(conn)] == [live.id]


async def test_replay_into_a_fresh_catalog_makes_one_replayed_visit(
    config: Config, conn: sqlite3.Connection
) -> None:
    rig = Rig(config, conn)
    await rig.runner.start()
    await rig.runner.reconcile()  # the normal 20-minute lookback does not see yesterday
    assert rig.runner.status()["open_visit_id"] is None

    result = await rig.runner.replay(*window())
    assert [d.event_id for d in result.detections] == UPS_IDS  # in start order
    assert result.skipped == 0
    assert rig.runner.grouper.open_visit is not None
    assert sorted(json.loads(db.get_grouper_state(conn, STATE_KEY) or "{}")["replayed"]) == UPS_IDS

    calls = len(rig.gateway.list_events_calls)
    await rig.ticks(1)  # its quiet period is long over: the next tick closes it
    assert len(rig.gateway.list_events_calls) == calls  # no pre-close list from yesterday
    [visit] = stored_visits(conn)
    assert visit.replayed is True
    assert visit.state is VisitState.CLOSED
    assert visit.detections == expected(rig.gateway)
    assert visit.start == BASE and visit.end == BASE + timedelta(seconds=218)
    assert sorted({p.plate for p in visit.plates}) == ["ABC123"]
    row = db.get_visit_row(conn, visit.id)
    assert row is not None and row.replayed is True
    assert row.cameras == ["gate", "driveway", "circle", "porch"]
    assert db.get_job(conn, visit.id) is not None
    assert "replayed" not in json.loads(db.get_grouper_state(conn, STATE_KEY) or "{}")


async def test_same_detections_as_the_live_run(config: Config, tmp_path: Path) -> None:
    live_conn = db.open_db(tmp_path / "live.sqlite")
    replay_conn = db.open_db(tmp_path / "replay.sqlite")
    try:
        h = Harness(config, live_conn, ups_scenario(BASE), clock=FakeClock(BASE))
        await h.runner.start()
        await h.run(0, 260)
        [live] = stored_visits(live_conn)

        rig = Rig(config, replay_conn)
        await rig.runner.start()
        await rig.runner.replay(*window())
        await rig.ticks(1)
        [replayed] = stored_visits(replay_conn)
        assert replayed.detections == live.detections
        assert (replayed.start, replayed.end, replayed.capped) == (live.start, live.end, False)
        assert replayed.plates == live.plates
        assert (replayed.replayed, live.replayed) == (True, False)
    finally:
        live_conn.close()
        replay_conn.close()


async def test_replaying_twice_feeds_nothing_the_second_time(
    config: Config, conn: sqlite3.Connection
) -> None:
    rig = Rig(config, conn)
    await rig.runner.start()
    first = await rig.runner.replay(*window())
    assert len(first.detections) == 6
    await rig.ticks(1)
    second = await rig.runner.replay(*window())
    assert second.detections == [] and second.skipped == 6
    await rig.ticks(3)
    assert len(stored_visits(conn)) == 1


async def test_replay_refused_while_a_visit_is_open(
    config: Config, conn: sqlite3.Connection
) -> None:
    live = ScriptedDetection("gate", NOW - timedelta(seconds=2), None, event_id="live-1")
    rig = Rig(config, conn, [live])
    await rig.runner.start()
    await rig.runner.handle_signal(rig.gateway.signal_for("live-1"))
    assert rig.runner.grouper.open_visit is not None
    with pytest.raises(ReplayBusyError):
        await rig.runner.replay(*window())
    with pytest.raises(ReplayBusyError):
        await rig.runner.replay(*window(), dry_run=True)
    assert not any(rig.runner.grouper.knows(e) for e in UPS_IDS)


async def test_replay_refused_while_its_own_visit_is_still_open(
    config: Config, conn: sqlite3.Connection
) -> None:
    rig = Rig(config, conn)
    await rig.runner.start()
    await rig.runner.replay(*window())
    with pytest.raises(ReplayBusyError):
        await rig.runner.replay(*window())


async def test_dry_run_feeds_nothing_and_lists_what_a_real_run_feeds(
    config: Config, conn: sqlite3.Connection
) -> None:
    rig = Rig(config, conn)
    await rig.runner.start()
    state_before = db.get_grouper_state(conn, STATE_KEY)
    dry = await rig.runner.replay(*window(), dry_run=True)
    assert dry.dry_run is True
    assert [d.event_id for d in dry.detections] == UPS_IDS
    assert rig.runner.grouper.open_visit is None
    assert not any(rig.runner.grouper.knows(e) for e in UPS_IDS)
    assert db.get_grouper_state(conn, STATE_KEY) == state_before
    await rig.ticks(3)
    assert stored_visits(conn) == []

    real = await rig.runner.replay(*window())
    assert real.detections == dry.detections and real.skipped == dry.skipped


async def test_camera_filter_and_unknown_camera(config: Config, conn: sqlite3.Connection) -> None:
    rig = Rig(config, conn)
    await rig.runner.start()
    result = await rig.runner.replay(*window(), ["gate", "porch"], dry_run=True)
    assert [d.event_id for d in result.detections] == ["ups-1", "ups-4", "ups-6"]
    with pytest.raises(ValueError, match="nope"):
        await rig.runner.replay(*window(), ["gate", "nope"])


async def test_replay_mark_survives_a_restart_before_the_visit_closes(
    config: Config, conn: sqlite3.Connection
) -> None:
    rig = Rig(config, conn)
    await rig.runner.start()
    await rig.runner.replay(*window())
    assert rig.runner.grouper.open_visit is not None

    rig.runner = rig.new_runner()  # the worker restarts: state comes back from the catalog
    await rig.runner.start()
    assert rig.runner.grouper.open_visit is not None
    await rig.ticks(1)
    [visit] = stored_visits(conn)
    assert visit.replayed is True
    assert [d.event_id for d in visit.detections] == UPS_IDS


async def test_a_recent_unassigned_detection_does_not_join_a_replayed_visit(
    config: Config, conn: sqlite3.Connection
) -> None:
    porch = ScriptedDetection(
        "porch", NOW - timedelta(seconds=120), NOW - timedelta(seconds=90), ("person",), "porch-1"
    )
    rig = Rig(config, conn, [porch])
    await rig.runner.start()
    await rig.runner.reconcile()
    assert rig.runner.grouper.knows("porch-1") and rig.runner.grouper.open_visit is None

    result = await rig.runner.replay(*window())
    assert [d.event_id for d in result.detections] == UPS_IDS
    await rig.ticks(1)
    [visit] = stored_visits(conn)
    assert [d.event_id for d in visit.detections] == UPS_IDS
    assert visit.end == BASE + timedelta(seconds=218)


async def test_a_live_detection_after_a_replay_closes_the_replayed_visit_first(
    config: Config, conn: sqlite3.Connection
) -> None:
    gate = ScriptedDetection("gate", NOW, NOW + timedelta(seconds=8), event_id="live-1")
    rig = Rig(config, conn, [gate])
    await rig.runner.start()
    await rig.runner.replay(*window())
    await rig.runner.handle_signal(rig.gateway.signal_for("live-1"))  # before any tick
    stored = await rig.runner.tick()
    assert [v.replayed for v in stored] == [True]
    assert [d.event_id for d in stored[0].detections] == UPS_IDS
    open_visit = rig.runner.grouper.open_visit
    assert open_visit is not None and open_visit.detection_count == 1


def test_grouper_feed_past_ignores_a_live_cap_block(config: Config) -> None:
    grouper = Grouper(config)
    start = NOW - timedelta(minutes=20)
    parked = Detection(
        event_id="parked", camera_key="driveway", types=["vehicle"], start=start, end=None
    )
    grouper.on_detection(parked, start)
    [capped] = grouper.tick(start + timedelta(minutes=15))
    assert capped.capped

    past = [
        Detection(
            event_id=d.event_id or "",
            camera_key=d.camera_key,
            types=list(d.types),
            start=d.start,
            end=d.end,
        )
        for d in ups_scenario(BASE)
    ]
    blocked = past[0].model_copy(
        update={"event_id": "blocked", "start": BASE - timedelta(hours=1), "end": None}
    )
    grouper.on_detection(blocked, NOW)  # an ordinary feed is blocked by the cap (rule 5)
    assert grouper.open_visit is None

    grouper.feed_past(past, NOW)
    [visit] = grouper.tick(NOW)
    assert [d.event_id for d in visit.detections] == UPS_IDS

    # the live block is still there for later detections
    before_cap = parked.model_copy(
        update={"event_id": "late", "start": start + timedelta(minutes=10)}
    )
    grouper.on_detection(before_cap, NOW)
    assert grouper.open_visit is None


# -- the worker endpoint ---------------------------------------------------------------------


def replay_body(**overrides: Any) -> dict[str, Any]:
    start, end = window()
    body: dict[str, Any] = {
        "from": to_iso_z(start),
        "to": to_iso_z(end),
        "cameras": None,
        "dry_run": False,
    }
    body.update(overrides)
    return body


def stub_app(
    config: Config, handler: Callable[[ReplayRequest], Any] | None
) -> tuple[TestClient, list[ReplayRequest]]:
    seen: list[ReplayRequest] = []
    replay = None
    if handler is not None:
        fn = handler

        async def replay(req: ReplayRequest) -> dict[str, object]:
            seen.append(req)
            result: dict[str, object] = fn(req)
            return result

    app = create_webhook_app(
        config, lambda _s: None, camera_resolver=CameraDirectory(config), replay=replay
    )
    return TestClient(app), seen


def test_endpoint_checks_the_secret_and_the_window(config: Config) -> None:
    client, seen = stub_app(config, lambda req: {"ok": True})
    good = f"/admin/replay/{config.webhook.secret}"
    assert client.post("/admin/replay/wrong-secret", json=replay_body()).status_code == 404
    assert client.get(good).status_code == 404  # other methods never reveal the route
    response = client.post(good, json=replay_body(cameras=["gate"], dry_run=True))
    assert response.status_code == 200 and response.json() == {"ok": True}
    [req] = seen
    assert (req.start, req.end, req.cameras, req.dry_run) == (*window(), ["gate"], True)

    def refused(body: dict[str, Any] | str) -> str:
        if isinstance(body, str):
            r = client.post(good, content=body, headers={"content-type": "application/json"})
        else:
            r = client.post(good, json=body)
        assert r.status_code == 400, r.text
        detail: str = r.json()["detail"]
        return detail

    start, _ = window()
    assert "after" in refused(replay_body(to=to_iso_z(start)))
    seven = to_iso_z(start + timedelta(hours=6, seconds=1))
    assert "6 hours" in refused(replay_body(to=seven))
    assert "nope" in refused(replay_body(cameras=["gate", "nope"]))
    assert "at least one" in refused(replay_body(cameras=[]))
    assert "Malformed" in refused("{")
    assert "from" in refused({"to": to_iso_z(start)})
    assert "from" in refused(replay_body(**{"from": "2026-12-16T14:05:00"}))  # naive: refused
    assert len(seen) == 1
    six = to_iso_z(start + timedelta(hours=6))
    assert client.post(good, json=replay_body(to=six)).status_code == 200


def test_endpoint_passes_on_a_refusal_and_needs_a_handler(config: Config) -> None:
    def busy(_req: ReplayRequest) -> dict[str, object]:
        raise ReplayRefusedError(409, "A visit is open right now")

    client, _ = stub_app(config, busy)
    good = f"/admin/replay/{config.webhook.secret}"
    r = client.post(good, json=replay_body())
    assert r.status_code == 409 and r.json() == {"detail": "A visit is open right now"}

    unwired, _ = stub_app(config, None)
    assert unwired.post(good, json=replay_body()).status_code == 503
    assert unwired.post("/admin/replay/wrong", json=replay_body()).status_code == 404


def test_replay_path_is_redacted_in_the_access_log() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5", "POST", "/admin/replay/s3cret-value", "1.1", 200),
        None,
    )
    WebhookPathRedactor().filter(record)
    assert "s3cret" not in record.getMessage()
    assert "/admin/replay/***" in record.getMessage()


async def test_worker_answers_409_while_a_visit_is_open_and_lists_detections(
    tmp_path: Path,
) -> None:
    config = c7_config(tmp_path)
    clock = FakeClock(NOW)
    live = ScriptedDetection("gate", NOW - timedelta(seconds=2), None, event_id="live-1")
    gateway = FakeProtectGateway(config, [*ups_scenario(BASE), live], clock=clock)
    worker = Worker(config, gateway, serve_http=False, clock=clock)
    await worker.runner.start()
    transport = httpx.ASGITransport(app=worker.app)
    url = f"/admin/replay/{config.webhook.secret}"
    async with httpx.AsyncClient(transport=transport, base_url="http://worker") as client:
        dry = await client.post(url, json=replay_body(dry_run=True))
        assert dry.status_code == 200
        answer = dry.json()
        assert answer["dry_run"] is True and answer["fed"] == 0 and answer["skipped"] == 0
        assert [d["event_id"] for d in answer["detections"]] == UPS_IDS
        first = answer["detections"][0]
        assert first == {
            "camera_key": "gate",
            "start": to_iso_z(BASE),
            "local_start": "2026-12-16 14:05:00",
            "types": ["vehicle"],
            "event_id": "ups-1",
        }

        await worker.runner.handle_signal(gateway.signal_for("live-1"))
        busy = await client.post(url, json=replay_body())
        assert busy.status_code == 409
        assert "Try again in a minute" in busy.json()["detail"]
        bad = await client.post(url, json=replay_body(cameras=["nope"]))
        assert bad.status_code == 400
    assert not any(worker.runner.grouper.knows(e) for e in UPS_IDS)
    worker.runner.conn.close()


# -- the CLI -----------------------------------------------------------------------------------


def test_parse_local_time() -> None:
    expect = datetime(2026, 12, 16, 19, 5, tzinfo=UTC)
    assert parse_local_time("2026-12-16 14:05", NY) == expect
    assert parse_local_time("2026-12-16T14:05", NY) == expect
    assert parse_local_time(" 2026-12-16 14:05:30 ", NY) == expect + timedelta(seconds=30)
    assert parse_local_time("2026-07-01 14:05", NY) == datetime(2026, 7, 1, 18, 5, tzinfo=UTC)
    for bad in ("yesterday", "2026-12-16", "2026-12-16 25:00", "14:05", "2026-12-16 14:05Z"):
        with pytest.raises(ValueError, match="not a time like"):
            parse_local_time(bad, NY)


class FakeWorker:
    """Answers the CLI's request like the worker would (an ``httpx.MockTransport``)."""

    def __init__(self, status: int = 200, body: dict[str, Any] | None = None) -> None:
        self.status = status
        self.body = body or {}
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)


@pytest.fixture
def run_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], config: Config
) -> Callable[..., tuple[int, str, str, FakeWorker]]:
    monkeypatch.setattr(cli, "load_config", lambda _path: config)

    def run(*args: str, worker: FakeWorker | None = None) -> tuple[int, str, str, FakeWorker]:
        fake = worker or FakeWorker()
        monkeypatch.setattr(
            cli, "_replay_client", lambda: httpx.Client(transport=httpx.MockTransport(fake.handler))
        )
        code = cli.main(["replay", *args])
        out = capsys.readouterr()
        return code, out.out, out.err, fake

    return run


def answer(dry_run: bool = False, skipped: int = 0) -> dict[str, Any]:
    return {
        "dry_run": dry_run,
        "fed": 0 if dry_run else 2,
        "skipped": skipped,
        "timezone": "America/New_York",
        "detections": [
            {
                "camera_key": "gate",
                "start": "2026-12-16T19:05:00.000000Z",
                "local_start": "2026-12-16 14:05:00",
                "types": ["vehicle"],
                "event_id": "ev-1",
            },
            {
                "camera_key": "driveway",
                "start": "2026-12-16T19:05:06.000000Z",
                "local_start": "2026-12-16 14:05:06",
                "types": ["vehicle", "licensePlate"],
                "event_id": "ev-2",
            },
        ],
    }


def test_cli_posts_the_window_in_utc_and_prints_the_answer(
    run_cli: Callable[..., tuple[int, str, str, FakeWorker]], config: Config
) -> None:
    code, out, err, fake = run_cli(
        "--from",
        "2026-12-16 14:05",
        "--to",
        "2026-12-16T14:20:30",
        "--camera",
        "gate",
        "--camera",
        "driveway",
        worker=FakeWorker(body=answer(skipped=1)),
    )
    assert (code, err) == (0, "")
    [request] = fake.requests
    assert str(request.url) == f"http://127.0.0.1:8080/admin/replay/{config.webhook.secret}"
    assert json.loads(request.content) == {
        "from": "2026-12-16T19:05:00.000000Z",
        "to": "2026-12-16T19:20:30.000000Z",
        "cameras": ["gate", "driveway"],
        "dry_run": False,
    }
    assert "Replaying 2026-12-16 14:05:00 to 2026-12-16 14:20:30 (America/New_York)" in out
    assert "Fed 2 detection(s) (1 already known):" in out
    assert "2026-12-16 14:05:06  driveway   vehicle,licensePlate   ev-2" in out
    assert "marked Replay" in out


def test_cli_dry_run_and_nothing_new(
    run_cli: Callable[..., tuple[int, str, str, FakeWorker]],
) -> None:
    code, out, _, fake = run_cli(
        "--from",
        "2026-12-16 14:05",
        "--to",
        "2026-12-16 14:20",
        "--dry-run",
        worker=FakeWorker(body=answer(dry_run=True)),
    )
    assert code == 0
    body = json.loads(fake.requests[0].content)
    assert body["dry_run"] is True and body["cameras"] is None
    assert "Dry run: would feed 2 detection(s) (0 already known); nothing was fed." in out
    assert "ev-1" in out and "marked Replay" not in out

    nothing = {**answer(), "fed": 0, "skipped": 6, "detections": []}
    code, out, _, _ = run_cli(
        "--from", "2026-12-16 14:05", "--to", "2026-12-16 14:20", worker=FakeWorker(body=nothing)
    )
    assert code == 0
    assert "Nothing new to feed (6 detection(s) in the window already known)." in out


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--from", "2026-12-16 14:05", "--to", "2026-12-16 14:05"), "--to must be after --from"),
        (("--from", "2026-12-16 14:05", "--to", "2026-12-16 13:00"), "--to must be after --from"),
        (("--from", "2026-12-16 08:00", "--to", "2026-12-16 14:01"), "longer than 6 hours"),
        (("--from", "yesterday", "--to", "2026-12-16 14:05"), "--from: 'yesterday' is not"),
        (("--from", "2026-12-16 14:05", "--to", "soon"), "--to: 'soon' is not"),
        (
            ("--from", "2026-12-16 14:05", "--to", "2026-12-16 14:20", "--camera", "nope"),
            "unknown camera key(s): nope (configured: gate, driveway, circle, porch, garage)",
        ),
    ],
)
def test_cli_refuses_bad_arguments_before_any_request(
    run_cli: Callable[..., tuple[int, str, str, FakeWorker]],
    args: tuple[str, ...],
    message: str,
) -> None:
    code, _, err, fake = run_cli(*args)
    assert code == 2
    assert message in err
    assert fake.requests == []


def test_cli_six_hours_exactly_is_allowed(
    run_cli: Callable[..., tuple[int, str, str, FakeWorker]],
) -> None:
    code, _, _, fake = run_cli(
        "--from", "2026-12-16 08:00", "--to", "2026-12-16 14:00", worker=FakeWorker(body=answer())
    )
    assert code == 0 and len(fake.requests) == 1


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (409, {"detail": "A visit is open right now. Try again in a minute."}, "refused (409)"),
        (404, {"detail": "Not Found"}, "webhook secret does not match"),
        (502, {"detail": "Could not list Protect's events: boom"}, "boom"),
    ],
)
def test_cli_reports_a_refusal_with_exit_1(
    run_cli: Callable[..., tuple[int, str, str, FakeWorker]],
    status: int,
    body: dict[str, Any],
    message: str,
) -> None:
    code, _, err, _ = run_cli(
        "--from",
        "2026-12-16 14:05",
        "--to",
        "2026-12-16 14:20",
        worker=FakeWorker(status, body),
    )
    assert code == 1
    assert message in err


def test_cli_reports_an_unreachable_worker(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], config: Config
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(cli, "load_config", lambda _path: config)
    monkeypatch.setattr(
        cli, "_replay_client", lambda: httpx.Client(transport=httpx.MockTransport(refuse))
    )
    code = cli.main(["replay", "--from", "2026-12-16 14:05", "--to", "2026-12-16 14:20"])
    assert code == 1
    err = capsys.readouterr().err
    assert "could not reach the worker on port 8080" in err
    assert config.webhook.secret not in err


def test_replay_help_lists_the_options(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["replay", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for option in ("--from", "--to", "--camera", "--dry-run"):
        assert option in out


# -- end to end: the CLI against a running worker, real ffmpeg ------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


async def test_replay_end_to_end_into_a_fresh_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    port = _free_port()
    base_config = c7_config(tmp_path, PV_EXPORT_SETTLE_SECONDS="0.2")
    config = base_config.model_copy(
        update={"webhook": base_config.webhook.model_copy(update={"listen": f"127.0.0.1:{port}"})}
    )
    gateway = FakeProtectGateway(config, clip_width=160, clip_height=90, clip_fps=5)
    base = (utc_now() - timedelta(days=1)).replace(microsecond=0)
    for detection in ups_scenario(base):
        gateway.add_detection(detection)
    sender = RecordingSender()
    conn = db.open_db(config.paths.state_db)
    db.add_push_subscription(conn, "https://push.example.test/sub/1", "p256dh-key", "auth-key")
    monkeypatch.setattr(cli, "load_config", lambda _path: config)

    tz = config.render.tz
    start = (base - timedelta(minutes=1)).astimezone(tz).strftime("%Y-%m-%d %H:%M")
    end = (base + timedelta(minutes=5)).astimezone(tz).strftime("%Y-%m-%d %H:%M")
    argv = ["replay", "--from", start, "--to", end]

    worker = Worker(
        config,
        gateway,
        push_sender=sender,
        tick_seconds=0.1,
        job_poll_seconds=0.1,
        connect_backoff=(0.1,),
    )
    await worker.start()
    try:
        await wait_for(
            lambda: worker.link.ready() and worker.runner.last_reconcile_at is not None, 10
        )
        assert worker.runner.grouper.open_visit is None  # yesterday is outside the lookback

        assert await asyncio.to_thread(cli.main, [*argv, "--dry-run"]) == 0
        out = capsys.readouterr().out
        assert "Dry run: would feed 6 detection(s)" in out
        assert db.list_visits(conn) == []

        assert await asyncio.to_thread(cli.main, argv) == 0
        out = capsys.readouterr().out
        assert "Fed 6 detection(s) (0 already known):" in out
        assert all(e in out for e in UPS_IDS)

        def finished() -> bool:
            rows = db.list_visits(conn, limit=10)
            return len(rows) == 1 and rows[0].state is VisitState.READY and not db.list_jobs(conn)

        await wait_for(finished, 120, interval=0.2)

        # acceptance 2: the same replay again feeds nothing
        assert await asyncio.to_thread(cli.main, argv) == 0
        out = capsys.readouterr().out
        assert "Nothing new to feed (6 detection(s) in the window already known)." in out
    finally:
        worker.request_stop("test")
        assert await worker.wait() == 0

    [row] = db.list_visits(conn, limit=10)
    assert row.replayed is True
    assert row.cameras == ["gate", "driveway", "circle", "porch"]
    visit = db.get_visit(conn, row.id)
    assert visit is not None and visit.replayed is True
    assert visit.detections == [gateway.expected_detection(e) for e in UPS_IDS]
    assert visit.start == base and visit.end == base + timedelta(seconds=218)
    assert row.dir is not None
    final = config.paths.data_dir / row.dir
    names = sorted(p.name for p in final.iterdir())
    assert names == ["clips", "grid.mp4", "poster.jpg", "sequence.mp4", "visit.json"]
    record = read_visit_json(final)
    assert record.visit.replayed is True
    assert json.loads((final / "visit.json").read_text())["replayed"] is True
    plan = [e.camera_key for e in record.sequence_plan]
    assert plan == ["gate", "driveway", "circle", "porch", "circle", "driveway", "gate"]
    assert (final / "grid.mp4").stat().st_size > 0 and (final / "sequence.mp4").stat().st_size > 0

    [push] = sender.requests
    payload = json.loads(push.data)
    assert payload["title"].startswith("Replay: Visit at ")
    assert payload["tag"] == visit.id
    conn.close()


def test_push_title_for_a_replayed_visit(config: Config) -> None:
    visit = make_visit()
    assert not format_visit_payload(visit, config)["title"].startswith("Replay")
    replayed = visit.model_copy(update={"replayed": True})
    title = format_visit_payload(replayed, config)["title"]
    assert title == "Replay: " + format_visit_payload(visit, config)["title"]


# -- the mark in the catalog, visit.json and the API -------------------------------------------


def test_migration_2_reads_old_rows_as_not_replayed(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    old = db.connect(path)
    with db.transaction(old):
        old.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        for statement in db.MIGRATIONS[0]:
            old.execute(statement)
        old.execute("INSERT INTO schema_version (version) VALUES (1)")
        old.execute(
            """INSERT INTO visits (id, state, start, opened_at, created_at, updated_at)
               VALUES ('01OLD', 'ready', ?, ?, ?, ?)""",
            (to_iso_z(BASE),) * 4,
        )
    old.close()

    conn = db.open_db(path)
    assert db.schema_version(conn) == db.CURRENT_SCHEMA_VERSION == 2
    assert conn.execute("SELECT replayed FROM visits").fetchone()[0] is None
    row = db.get_visit_row(conn, "01OLD")
    assert row is not None and row.replayed is False
    visit = db.get_visit(conn, "01OLD")
    assert visit is not None and visit.replayed is False

    marked = make_visit(BASE, event_prefix="new").model_copy(update={"replayed": True})
    db.upsert_visit(conn, marked)
    back = db.get_visit(conn, marked.id)
    assert back == marked
    db.upsert_visit(conn, marked.model_copy(update={"replayed": False}))
    row = db.get_visit_row(conn, marked.id)
    assert row is not None and row.replayed is False
    conn.close()


def test_visit_json_keeps_the_mark_and_old_files_read_as_not_replayed(tmp_path: Path) -> None:
    record = make_record(make_visit().model_copy(update={"replayed": True}))
    write_visit_json(tmp_path, record)
    data = json.loads((tmp_path / "visit.json").read_text())
    assert data["replayed"] is True
    assert read_visit_json(tmp_path) == record

    del data["replayed"]  # a file written before C12
    (tmp_path / "visit.json").write_text(json.dumps(data))
    assert read_visit_json(tmp_path).visit.replayed is False


def test_api_returns_the_mark(tmp_path: Path) -> None:
    config = open_config(tmp_path)
    _, client = build_client(config)
    live = make_visit(WEB_NOW - timedelta(hours=1), event_prefix="live")
    replayed = make_visit(WEB_NOW - timedelta(hours=2), event_prefix="rp").model_copy(
        update={"replayed": True}
    )
    seed_visit(config, live)
    seed_visit(config, replayed)
    listed = client.get("/api/visits").json()["visits"]
    assert [(v["id"], v["replayed"]) for v in listed] == [(live.id, False), (replayed.id, True)]
    assert client.get(f"/api/visits/{replayed.id}").json()["replayed"] is True
    assert client.get(f"/api/visits/{live.id}").json()["replayed"] is False
