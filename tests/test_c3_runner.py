"""C3: the visit runner with FakeProtectGateway, a fake clock and a real SQLite catalog."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from c0_samples import make_config
from protect_visits import db
from protect_visits.config import Config
from protect_visits.models import DetectionSignal, Visit, VisitState
from protect_visits.testing import (
    FakeClock,
    FakeProtectGateway,
    ScriptedDetection,
    fake_camera_id,
    ups_scenario,
)
from protect_visits.worker.runner import STATE_KEY, VisitRunner

BASE = datetime(2026, 12, 17, 14, 0, 0, tzinfo=UTC)
UPS_IDS = ["ups-1", "ups-2", "ups-3", "ups-4", "ups-5", "ups-6"]


def at(seconds: float) -> datetime:
    return BASE + timedelta(seconds=seconds)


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


class Harness:
    """Steps a runner second by second, sending webhooks for every event except ``missed``."""

    def __init__(
        self,
        config: Config,
        conn: sqlite3.Connection,
        detections: list[ScriptedDetection],
        *,
        missed: set[str] = frozenset(),  # type: ignore[assignment]
        clock: FakeClock | None = None,
        gateway: FakeProtectGateway | None = None,
    ) -> None:
        self.config = config
        self.conn = conn
        self.clock = clock or FakeClock(BASE)
        self.gateway = gateway or FakeProtectGateway(config, detections, clock=self.clock)
        self.missed = missed
        self.sent: set[str] = set()
        self.stored: list[tuple[float, Visit]] = []
        self.queue: asyncio.Queue[DetectionSignal] = asyncio.Queue()
        self.runner = self.new_runner()

    def new_runner(self) -> VisitRunner:
        return VisitRunner(
            self.config,
            self.gateway,
            self.conn,
            self.queue,
            clock=self.clock,
            sleep=no_sleep,
        )

    async def step(self, t: int) -> None:
        self.clock.set(at(t))
        for event_id in self.gateway.event_ids:
            d = self.gateway.detection(event_id)
            if d.start <= at(t) and event_id not in self.sent and event_id not in self.missed:
                self.sent.add(event_id)
                await self.runner.handle_signal(self.gateway.signal_for(event_id))
        if t % int(self.config.visits.event_poll_seconds) == 0:
            await self.runner.poll_open()
        if t % int(self.config.visits.reconcile_seconds) == 0:
            await self.runner.reconcile()
        for visit in await self.runner.tick():
            self.stored.append((t, visit))

    async def run(self, start: int, end: int) -> None:
        for t in range(start, end + 1):
            await self.step(t)


def stored_visits(conn: sqlite3.Connection) -> list[Visit]:
    out: list[Visit] = []
    for row in db.list_visits(conn, limit=100):
        visit = db.get_visit(conn, row.id)
        assert visit is not None
        out.append(visit)
    return sorted(out, key=lambda v: v.start)


def saved_state(conn: sqlite3.Connection) -> dict[str, object]:
    raw = db.get_grouper_state(conn, STATE_KEY)
    assert raw is not None
    state = json.loads(raw)
    assert isinstance(state, dict)
    return state


# -- UPS end to end -------------------------------------------------------------------------


async def test_ups_scenario_stores_one_closed_visit_with_plates_and_export_job(
    config: Config, conn: sqlite3.Connection
) -> None:
    h = Harness(config, conn, ups_scenario(BASE))
    await h.run(0, 247)
    assert h.stored == []
    open_visit = h.runner.status()["open_visit_id"]
    assert isinstance(open_visit, str)
    state = saved_state(conn)
    grouper = state["grouper"]
    assert isinstance(grouper, dict) and grouper["open"]["id"] == open_visit

    await h.run(248, 300)
    assert [t for t, _ in h.stored] == [248]
    [visit] = stored_visits(conn)
    assert visit.id == open_visit
    assert visit.state is VisitState.CLOSED
    assert visit.closed_at == at(248)
    assert [d.event_id for d in visit.detections] == UPS_IDS
    assert visit.detections == [h.gateway.expected_detection(e) for e in UPS_IDS]
    assert (visit.start, visit.end, visit.capped) == (at(0), at(218), False)
    assert [(p.plate, p.raw, p.camera_key, p.event_id) for p in visit.plates] == [
        ("ABC123", "abc-123", "driveway", "ups-2"),
        ("ABC123", "ABC 123", "gate", "ups-6"),
    ]
    job = db.get_job(conn, visit.id)
    assert job is not None
    assert (job.stage, job.attempts) == ("export", 0)
    assert job.next_attempt_at == at(248 + config.export.settle_seconds)
    state = saved_state(conn)
    assert state["grouper"]["open"] is None  # type: ignore[index]
    assert state["closing"] == []
    status = h.runner.status()
    assert status["open_visit_id"] is None
    assert status["visits_closed"] == 1 and status["last_closed_visit_id"] == visit.id


# -- acceptance 8: a missed webhook is picked up by the reconciler ---------------------------


@pytest.mark.parametrize("missed", ["ups-4", "ups-2", "ups-1", "ups-6"])
async def test_missed_webhook_is_reconciled_into_the_right_visit(
    config: Config, conn: sqlite3.Connection, missed: str
) -> None:
    h = Harness(config, conn, ups_scenario(BASE), missed={missed})
    await h.run(0, 400)
    [visit] = stored_visits(conn)
    assert [d.event_id for d in visit.detections] == UPS_IDS
    assert visit.opened_at == at(0) and visit.end == at(218)
    assert missed not in h.sent


async def test_camera_whose_webhook_never_comes_is_reconciled_with_the_real_loop(
    config: Config, conn: sqlite3.Connection
) -> None:
    """Acceptance 8 with ``run()``: the porch camera never sends webhooks."""
    clock = FakeClock(BASE)
    gateway = FakeProtectGateway(config, ups_scenario(BASE), clock=clock)
    queue: asyncio.Queue[DetectionSignal] = asyncio.Queue()
    sent: set[str] = set()
    runner: VisitRunner

    async def sleep(seconds: float) -> None:
        clock.advance(seconds)
        for event_id in gateway.event_ids:
            d = gateway.detection(event_id)
            if d.camera_key != "porch" and d.start <= clock() and event_id not in sent:
                sent.add(event_id)
                queue.put_nowait(gateway.signal_for(event_id))
        if runner.status()["visits_closed"] or clock() > at(600):
            runner.stop()
        for _ in range(5):
            await asyncio.sleep(0)

    runner = VisitRunner(config, gateway, conn, queue, clock=clock, sleep=sleep)
    await asyncio.wait_for(runner.run(), timeout=10)
    [visit] = stored_visits(conn)
    assert [d.event_id for d in visit.detections] == UPS_IDS
    assert "ups-4" not in sent
    assert visit.closed_at is not None and at(248) <= visit.closed_at <= at(250)
    assert runner.status()["running"] is False
    assert runner.status()["last_reconcile_ok"] is True


async def test_no_webhooks_at_all_still_groups_correctly(
    config: Config, conn: sqlite3.Connection
) -> None:
    detections = ups_scenario(BASE) + [
        ScriptedDetection("gate", at(400), at(410), event_id="car-b"),
        ScriptedDetection("driveway", at(435), at(440), event_id="car-b2"),
    ]
    h = Harness(config, conn, detections, missed={d.event_id or "" for d in detections})
    await h.run(0, 900)
    visits = stored_visits(conn)
    assert [[d.event_id for d in v.detections] for v in visits] == [UPS_IDS, ["car-b", "car-b2"]]


async def test_preclose_reconcile_catches_a_detection_that_extends_the_visit(
    config: Config, conn: sqlite3.Connection
) -> None:
    # gate 0-10 sends a webhook; driveway starts at 35 (before the 40 s deadline)
    # but its webhook is missed and no regular reconcile runs before 40 s.
    detections = [
        ScriptedDetection("gate", at(1), at(10), event_id="a"),
        ScriptedDetection("driveway", at(35), at(38), event_id="b"),
    ]
    h = Harness(config, conn, detections, missed={"b"})
    await h.run(1, 45)  # the first regular reconcile would be at 60 s
    assert stored_visits(conn) == []
    assert h.runner.status()["open_visit_detections"] == 2
    await h.run(46, 100)
    [visit] = stored_visits(conn)
    assert [d.event_id for d in visit.detections] == ["a", "b"]
    assert visit.closed_at == at(68)


# -- signal resolution ---------------------------------------------------------------------------


async def test_get_event_is_retried_three_times_one_second_apart(
    config: Config, conn: sqlite3.Connection
) -> None:
    clock = FakeClock(BASE)
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.advance(seconds)

    gateway = FakeProtectGateway(
        config,
        [
            ScriptedDetection("gate", at(0), None, event_id="slow", visible_after_seconds=2),
            ScriptedDetection("gate", at(100), None, event_id="never", visible_after_seconds=60),
        ],
        clock=clock,
    )
    runner = VisitRunner(config, gateway, conn, asyncio.Queue(), clock=clock, sleep=sleep)
    d = await runner.handle_signal(gateway.signal_for("slow"))
    assert d is not None and d.event_id == "slow"
    assert gateway.get_event_calls == ["slow"] * 3 and slept == [1.0, 1.0]

    clock.set(at(100))
    slept.clear()
    assert await runner.handle_signal(gateway.signal_for("never")) is None
    assert gateway.get_event_calls.count("never") == 3 and slept == [1.0, 1.0]
    assert runner.status()["signals_dropped"] == 1


async def test_signal_without_event_id_takes_the_newest_event_on_that_camera(
    config: Config, conn: sqlite3.Connection
) -> None:
    clock = FakeClock(at(20))
    gateway = FakeProtectGateway(
        config,
        [
            ScriptedDetection("gate", at(5), at(9), event_id="older"),
            ScriptedDetection("gate", at(12), None, event_id="newest"),
            ScriptedDetection("driveway", at(19), None, event_id="other-camera"),
            ScriptedDetection("gate", at(-30), at(-25), event_id="outside-window"),
        ],
        clock=clock,
    )
    runner = VisitRunner(config, gateway, conn, asyncio.Queue(), clock=clock, sleep=no_sleep)
    signal = DetectionSignal(
        camera_protect_id=fake_camera_id("gate"),
        event_id=None,
        kind="vehicle",
        received_at=at(13),
        source="webhook",
    )
    d = await runner.handle_signal(signal)
    assert d is not None and d.event_id == "newest"
    start, end, cams = gateway.list_events_calls[-1]
    assert (start, end, cams) == (at(3), at(23), frozenset({fake_camera_id("gate")}))
    assert runner.grouper.ongoing_event_ids() == ["newest"]


async def test_signal_without_event_id_and_no_event_is_dropped(
    config: Config, conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    clock = FakeClock(at(20))
    gateway = FakeProtectGateway(config, [], clock=clock)
    runner = VisitRunner(config, gateway, conn, asyncio.Queue(), clock=clock, sleep=no_sleep)
    signal = DetectionSignal(
        camera_protect_id=fake_camera_id("gate"),
        event_id=None,
        kind="vehicle",
        received_at=at(13),
        source="webhook",
    )
    assert await runner.handle_signal(signal) is None
    assert len(gateway.list_events_calls) == 3
    assert "signal dropped" in caplog.text
    assert runner.grouper.open_visit is None


async def test_gateway_errors_are_retried_then_dropped(
    config: Config, conn: sqlite3.Connection
) -> None:
    class Flaky(FakeProtectGateway):
        fails = 2

        async def get_event(self, event_id: str):  # type: ignore[no-untyped-def]
            if self.fails:
                self.fails -= 1
                raise ConnectionError("UNVR unreachable")
            return await super().get_event(event_id)

    clock = FakeClock(at(1))
    gateway = Flaky(config, [ScriptedDetection("gate", at(0), None, event_id="a")], clock=clock)
    runner = VisitRunner(config, gateway, conn, asyncio.Queue(), clock=clock, sleep=no_sleep)
    d = await runner.handle_signal(gateway.signal_for("a"))
    assert d is not None and runner.grouper.ongoing_event_ids() == ["a"]


# -- crash recovery ------------------------------------------------------------------------------


@pytest.mark.parametrize("crash_at", [3, 50, 120, 215, 240])
async def test_restart_mid_visit_gives_the_same_visit(
    config: Config, conn: sqlite3.Connection, crash_at: int
) -> None:
    reference_conn = db.open_db(":memory:")
    reference = Harness(config, reference_conn, ups_scenario(BASE))
    await reference.run(0, 300)
    [expected] = stored_visits(reference_conn)
    reference_conn.close()

    h = Harness(config, conn, ups_scenario(BASE))
    await h.run(0, crash_at)
    open_id = h.runner.status()["open_visit_id"]
    assert open_id is not None
    # crash: the runner is dropped without stopping; a new one starts from the catalog
    h.runner = h.new_runner()
    calls_before = len(h.gateway.get_event_calls)
    await h.runner.start()
    assert h.runner.status()["open_visit_id"] == open_id
    ongoing = h.runner.grouper.ongoing_event_ids()
    assert h.gateway.get_event_calls[calls_before:] == ongoing  # re-polled at once
    await h.run(crash_at + 1, 300)
    [visit] = stored_visits(conn)
    assert visit.id == open_id
    assert visit.model_dump(exclude={"id"}) == expected.model_dump(exclude={"id"})


async def test_crash_after_close_before_store_is_finished_on_restart(
    config: Config, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness(config, conn, ups_scenario(BASE))
    await h.run(0, 247)

    def boom(visit: Visit) -> Visit | None:
        raise RuntimeError("killed")

    monkeypatch.setattr(h.runner, "_store_closed", boom)
    h.clock.set(at(248))
    with pytest.raises(RuntimeError):
        await h.runner.tick()
    assert stored_visits(conn) == []
    state = saved_state(conn)
    assert len(state["closing"]) == 1  # type: ignore[arg-type]
    assert state["grouper"]["open"] is None  # type: ignore[index]

    h.clock.set(at(260))
    restarted = h.new_runner()
    await restarted.start()
    [visit] = stored_visits(conn)
    assert [d.event_id for d in visit.detections] == UPS_IDS
    assert visit.closed_at == at(248)
    assert len(visit.plates) == 2
    assert db.get_job(conn, visit.id) is not None
    assert saved_state(conn)["closing"] == []


async def test_reconcile_never_reopens_stored_events_even_with_lost_state(
    config: Config, conn: sqlite3.Connection
) -> None:
    h = Harness(config, conn, ups_scenario(BASE))
    await h.run(0, 300)
    assert len(stored_visits(conn)) == 1
    db.set_grouper_state(conn, STATE_KEY, None)  # the state is lost
    h.runner = h.new_runner()
    await h.runner.start()
    h.clock.set(at(400))
    assert await h.runner.reconcile() == 0
    for event_id in UPS_IDS:
        assert await h.runner.handle_signal(h.gateway.signal_for(event_id)) is None
    assert h.runner.grouper.open_visit is None
    await h.run(401, 500)
    assert len(stored_visits(conn)) == 1


async def test_unreadable_state_starts_fresh(
    config: Config, conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    db.set_grouper_state(conn, STATE_KEY, "{not json")
    h = Harness(config, conn, [])
    await h.runner.start()
    assert "unreadable" in caplog.text
    assert saved_state(conn)["grouper"]["open"] is None  # type: ignore[index]


async def test_capped_visit_is_stored_and_later_updates_are_ignored(
    config: Config, conn: sqlite3.Connection
) -> None:
    detections = [
        ScriptedDetection("circle", at(0), at(1200), event_id="parked"),
        ScriptedDetection("gate", at(960), at(970), event_id="fresh"),
    ]
    h = Harness(config, conn, detections)
    await h.run(0, 1100)
    visits = stored_visits(conn)
    assert [(v.capped, [d.event_id for d in v.detections]) for v in visits] == [
        (True, ["parked"]),
        (False, ["fresh"]),
    ]
    assert visits[0].end == at(900) and visits[0].detections[0].end is None
    # the parked car is still reported by Protect: nothing new is opened
    await h.run(1101, 1400)
    assert len(stored_visits(conn)) == 2


# -- lifecycle and status -----------------------------------------------------------------------


async def test_run_and_stop_with_a_connection_factory(config: Config, tmp_path: Path) -> None:
    path = tmp_path / "factory.sqlite"
    db.open_db(path).close()
    opened: list[sqlite3.Connection] = []

    def factory() -> sqlite3.Connection:
        c = db.open_db(path)
        opened.append(c)
        return c

    clock = FakeClock(BASE)
    gateway = FakeProtectGateway(config, [], clock=clock)
    queue: asyncio.Queue[DetectionSignal] = asyncio.Queue()
    ticks = 0

    async def sleep(seconds: float) -> None:
        nonlocal ticks
        ticks += 1
        clock.advance(seconds)
        await asyncio.sleep(0)
        if ticks == 70:
            runner.stop()

    runner = VisitRunner(config, gateway, factory, queue, clock=clock, sleep=sleep)
    queue.put_nowait(
        DetectionSignal(
            camera_protect_id=fake_camera_id("gate"),
            event_id="nope",
            kind="vehicle",
            received_at=BASE,
            source="webhook",
        )
    )
    await asyncio.wait_for(runner.run(), timeout=5)
    status = runner.status()
    assert status["running"] is False
    assert status["queue_depth"] == 0
    assert status["signals_dropped"] == 1
    assert len(gateway.list_events_calls) == 2  # at start and 60 s later
    assert status["last_reconcile_at"] == "2026-12-17T14:01:00.000000Z"
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")  # closed by run()
    json.dumps(status)


async def test_stop_before_run_returns_at_once(config: Config, conn: sqlite3.Connection) -> None:
    gateway = FakeProtectGateway(config, [])
    runner = VisitRunner(config, gateway, conn, asyncio.Queue(), sleep=no_sleep)
    runner.stop()
    await asyncio.wait_for(runner.run(), timeout=5)


async def test_reconcile_failure_is_reported_in_status(
    config: Config, conn: sqlite3.Connection
) -> None:
    class Down(FakeProtectGateway):
        async def list_events(self, start, end, camera_ids):  # type: ignore[no-untyped-def]
            raise ConnectionError("UNVR unreachable")

    clock = FakeClock(BASE)
    runner = VisitRunner(config, Down(config, [], clock=clock), conn, asyncio.Queue(), clock=clock)
    assert await runner.reconcile() == 0
    status = runner.status()
    assert status["last_reconcile_ok"] is False
    assert status["last_reconcile_error"] == "UNVR unreachable"
    assert status["last_reconcile_at"] is None
