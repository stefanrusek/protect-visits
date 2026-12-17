"""C7: the job runner (export -> render -> notify), with stubbed exports and renders."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from protect_visits import db
from protect_visits.config import Config
from protect_visits.models import Visit, VisitState
from protect_visits.testing import FakeClock
from protect_visits.visitfile import (
    VisitOutputs,
    VisitRecord,
    read_visit_json,
    visit_rel_dir,
    write_visit_json,
)
from protect_visits.worker.jobs import EXPORT_RECORD, JobRunner
from test_c7_support import (
    QuickGateway,
    RecordingSender,
    StubRenderer,
    c7_config,
    make_closed_visit,
    quick_probe,
    store_closed,
    wait_for,
)

T0 = datetime(2026, 12, 17, 15, 0, 0, tzinfo=UTC)
VISIT_A = "01KAAAAAAAAAAAAAAAAAAAAAAA"
VISIT_B = "01KBBBBBBBBBBBBBBBBBBBBBBB"


class _Crash(BaseException):
    """Stands in for the process being killed: nothing below it gets to clean up."""


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return c7_config(tmp_path)


@pytest.fixture
def conn(config: Config) -> Iterator[sqlite3.Connection]:
    c = db.open_db(config.paths.state_db)
    yield c
    c.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0 + timedelta(minutes=10))


def make_runner(
    config: Config,
    conn: sqlite3.Connection,
    clock: FakeClock,
    *,
    gateway: QuickGateway | None = None,
    renderer: StubRenderer | None = None,
    sender: RecordingSender | None = None,
    **kwargs: object,
) -> JobRunner:
    return JobRunner(
        config,
        gateway or QuickGateway(config),
        conn,
        renderer=renderer or StubRenderer(),
        push_sender=sender or RecordingSender(),
        clock=clock,
        probe=quick_probe,
        poll_seconds=0.01,
        **kwargs,  # type: ignore[arg-type]
    )


def visit_paths(config: Config, visit: Visit) -> tuple[Path, Path]:
    final = config.paths.data_dir / visit_rel_dir(visit.id, visit.start)
    return final, final.with_name(final.name + ".tmp")


async def drain(runner: JobRunner, conn: sqlite3.Connection, passes: int = 20) -> None:
    for _ in range(passes):
        if not db.list_jobs(conn):
            return
        await runner.run_due()
    raise AssertionError(f"jobs left: {db.list_jobs(conn)}")


def add_subscription(conn: sqlite3.Connection) -> None:
    db.add_push_subscription(conn, "https://push.example.test/s/1", "p256dh", "auth")


# -- the happy path -------------------------------------------------------------------------


async def test_stages_run_in_order_and_publish_the_visit(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    add_subscription(conn)
    sender = RecordingSender()
    renderer = StubRenderer()
    runner = make_runner(config, conn, clock, renderer=renderer, sender=sender)
    final, work = visit_paths(config, visit)

    job = db.get_job(conn, visit.id)
    assert job is not None
    await runner.process(job)  # export
    assert db.get_visit_row(conn, visit.id).state is VisitState.RENDERING  # type: ignore[union-attr]
    job = db.get_job(conn, visit.id)
    assert job is not None and job.stage == "render" and job.attempts == 0
    assert (work / EXPORT_RECORD).is_file()
    assert sorted(p.name for p in (work / "clips").iterdir()) == ["driveway.mp4", "gate.mp4"]
    assert not final.exists()
    assert db.get_visit_row(conn, visit.id).dir is None  # type: ignore[union-attr]

    await runner.process(job)  # render
    row = db.get_visit_row(conn, visit.id)
    assert row is not None and row.state is VisitState.READY
    assert row.dir == visit_rel_dir(visit.id, visit.start)
    assert final.is_dir() and not work.exists()
    assert not (final / EXPORT_RECORD).exists()
    record = read_visit_json(final)
    assert record.visit.state is VisitState.READY
    assert record.outputs == VisitOutputs()
    assert [c.key for c in record.cameras] == ["gate", "driveway"]
    assert record.sequence_plan and record.rendered_at == clock()
    job = db.get_job(conn, visit.id)
    assert job is not None and job.stage == "notify"
    assert sender.requests == []

    await runner.process(job)  # notify
    assert db.get_job(conn, visit.id) is None
    assert len(sender.requests) == 1
    assert runner.status()["notifications"] == 1


async def test_export_waits_for_settle(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    cfg = config.model_copy(
        update={"export": config.export.model_copy(update={"settle_seconds": 15.0})}
    )
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, cfg)
    assert visit.closed_at is not None
    clock.set(visit.closed_at + timedelta(seconds=14))
    runner = make_runner(cfg, conn, clock)
    assert await runner.run_due() == 0
    clock.set(visit.closed_at + timedelta(seconds=15))
    assert await runner.run_due() == 3  # export, render and notify in one pass
    assert db.list_jobs(conn) == []


async def test_partial_export_failure_still_renders(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    visit = make_closed_visit(VISIT_A, T0, cameras=("gate", "driveway", "circle"))
    store_closed(conn, visit, config)
    gateway = QuickGateway(config, fail_exports={"circle": "always"})
    renderer = StubRenderer()
    runner = make_runner(config, conn, clock, gateway=gateway, renderer=renderer)
    await drain(runner, conn)
    final, _ = visit_paths(config, visit)
    record = read_visit_json(final)
    assert record.visit.state is VisitState.READY
    circle = [c for c in record.cameras if c.key == "circle"][0]
    assert circle.clip is None and circle.error and "quick export failure" in circle.error
    assert {s.camera_key for s in renderer.sequence_calls[0]} <= {"gate", "driveway"}


# -- failures ------------------------------------------------------------------------------


async def test_render_failure_fails_visit_and_next_visit_still_processes(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    a = make_closed_visit(VISIT_A, T0)
    b = make_closed_visit(VISIT_B, T0 + timedelta(minutes=2))
    store_closed(conn, a, config)
    store_closed(conn, b, config)
    clock.set(T0 + timedelta(minutes=10))
    renderer = StubRenderer(fail_for=[VISIT_A])
    sender = RecordingSender()
    add_subscription(conn)
    runner = make_runner(config, conn, clock, renderer=renderer, sender=sender)
    await drain(runner, conn)

    row_a = db.get_visit_row(conn, VISIT_A)
    assert row_a is not None and row_a.state is VisitState.FAILED
    assert row_a.error is not None and "grid render failed" in row_a.error
    assert "Invalid data found" in row_a.error  # ffmpeg's stderr is kept
    assert len([p for p in renderer.grid_calls if VISIT_A in str(p)]) == 4  # 1 + 3 retries
    final_a, work_a = visit_paths(config, a)
    assert final_a.is_dir() and not work_a.exists()
    assert row_a.dir == visit_rel_dir(a.id, a.start)
    record = read_visit_json(final_a)
    assert record.visit.state is VisitState.FAILED and record.visit.error == row_a.error
    assert record.outputs is None
    assert sorted(p.name for p in (final_a / "clips").iterdir()) == ["driveway.mp4", "gate.mp4"]

    row_b = db.get_visit_row(conn, VISIT_B)
    assert row_b is not None and row_b.state is VisitState.READY
    assert len(sender.requests) == 1  # only the ready visit is notified
    assert db.list_jobs(conn) == []
    assert runner.status()["visits_failed"] == 1


async def test_retries_wait_for_the_backoff(
    tmp_path: Path, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    config = c7_config(tmp_path, PV_EXPORT_RETRY_BACKOFF_SECONDS="10,30")
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    runner = make_runner(config, conn, clock, renderer=StubRenderer(fail_for=[VISIT_A]))
    await runner.run_due()  # export, then render attempt 1 fails
    job = db.get_job(conn, VISIT_A)
    assert job is not None and job.stage == "render" and job.attempts == 1
    assert job.next_attempt_at == clock() + timedelta(seconds=10)
    assert job.last_error is not None and "grid render failed" in job.last_error
    assert await runner.run_due() == 0
    clock.advance(10)
    await runner.run_due()
    job = db.get_job(conn, VISIT_A)
    assert job is not None and job.attempts == 2
    assert job.next_attempt_at == clock() + timedelta(seconds=30)
    for _ in range(2):
        clock.advance(30)  # the last value is reused
        await runner.run_due()
    assert db.get_job(conn, VISIT_A) is None
    assert db.get_visit_row(conn, VISIT_A).state is VisitState.FAILED  # type: ignore[union-attr]


async def test_every_export_failing_fails_the_visit_with_camera_errors(
    tmp_path: Path, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    config = c7_config(tmp_path, PV_EXPORT_RETRIES="1")
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    gateway = QuickGateway(config, fail_exports={"gate": "always", "driveway": "always"})
    renderer = StubRenderer()
    runner = make_runner(config, conn, clock, gateway=gateway, renderer=renderer)
    await drain(runner, conn)
    row = db.get_visit_row(conn, VISIT_A)
    assert row is not None and row.state is VisitState.FAILED
    assert row.error is not None and row.error.startswith("every clip export failed")
    assert renderer.grid_calls == []  # no render stage
    assert gateway.export_attempts == {"gate": 4, "driveway": 4}  # 2 stage attempts x 2 tries
    final, work = visit_paths(config, visit)
    record = read_visit_json(final)
    assert record.visit.state is VisitState.FAILED
    assert [(c.key, c.clip) for c in record.cameras] == [("gate", None), ("driveway", None)]
    assert all(c.error for c in record.cameras)
    assert not work.exists()


async def test_notify_failure_never_fails_the_visit(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    calls: list[str] = []

    async def broken_notifier(_conn: sqlite3.Connection, v: Visit) -> None:
        calls.append(v.id)
        raise RuntimeError("VAPID keys unreadable")

    runner = make_runner(config, conn, clock, notifier=broken_notifier)
    await drain(runner, conn)
    assert calls == [VISIT_A] * 4
    row = db.get_visit_row(conn, VISIT_A)
    assert row is not None and row.state is VisitState.READY and row.error is None
    assert db.list_jobs(conn) == []


async def test_push_errors_from_the_service_are_not_retried(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    add_subscription(conn)
    sender = RecordingSender(status=500)
    runner = make_runner(config, conn, clock, sender=sender)
    await drain(runner, conn)
    assert len(sender.requests) == 1
    assert db.get_visit_row(conn, VISIT_A).state is VisitState.READY  # type: ignore[union-attr]


async def test_export_postponed_while_protect_is_unreachable(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    reachable = False
    gateway = QuickGateway(config)
    runner = make_runner(
        config, conn, clock, gateway=gateway, protect_ready=lambda: reachable, postpone_seconds=5
    )
    await runner.run_due()
    job = db.get_job(conn, VISIT_A)
    assert job is not None and job.stage == "export" and job.attempts == 0
    assert job.next_attempt_at == clock() + timedelta(seconds=5)
    assert db.get_visit_row(conn, VISIT_A).state is VisitState.CLOSED  # type: ignore[union-attr]
    assert gateway.export_attempts == {}
    reachable = True
    clock.advance(5)
    await drain(runner, conn)
    assert db.get_visit_row(conn, VISIT_A).state is VisitState.READY  # type: ignore[union-attr]


async def test_missing_visit_job_is_removed(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("DELETE FROM visits WHERE id = ?", (VISIT_A,))
    conn.execute("PRAGMA foreign_keys=ON")
    runner = make_runner(config, conn, clock)
    await runner.run_due()
    assert db.list_jobs(conn) == []


# -- crashes and resuming ------------------------------------------------------------------


async def test_killed_during_render_resumes_without_duplicating(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    add_subscription(conn)
    entered = asyncio.Event()

    async def die() -> None:
        entered.set()
        raise _Crash()

    sender = RecordingSender()
    first = make_runner(config, conn, clock, renderer=StubRenderer(block=die), sender=sender)
    task = asyncio.create_task(first.run())
    await asyncio.wait_for(entered.wait(), 5)
    with pytest.raises(_Crash):
        await task
    final, work = visit_paths(config, visit)
    job = db.get_job(conn, VISIT_A)
    assert job is not None and job.stage == "render" and job.attempts == 1  # counted
    assert db.get_visit_row(conn, VISIT_A).state is VisitState.RENDERING  # type: ignore[union-attr]
    assert work.is_dir() and not final.exists()

    clock.advance(60)
    second = make_runner(config, conn, clock, sender=sender)
    await drain(second, conn)
    rows = db.list_visits(conn, limit=10)
    assert [(r.id, r.state) for r in rows] == [(VISIT_A, VisitState.READY)]
    assert final.is_dir() and not work.exists()
    assert sorted(p.name for p in final.parent.iterdir()) == [VISIT_A]
    assert len(sender.requests) == 1


async def test_graceful_stop_during_render_gives_the_attempt_back(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    entered = asyncio.Event()

    async def hang() -> None:
        entered.set()
        await asyncio.sleep(3600)

    runner = make_runner(config, conn, clock, renderer=StubRenderer(block=hang))
    task = asyncio.create_task(runner.run())
    await asyncio.wait_for(entered.wait(), 5)
    assert runner.status()["current"] == {
        "visit_id": VISIT_A,
        "stage": "render",
        "started_at": "2026-12-17T15:10:00.000000Z",
    }
    runner.stop()
    await asyncio.wait_for(task, 5)  # returns normally
    job = db.get_job(conn, VISIT_A)
    assert job is not None and job.stage == "render" and job.attempts == 0
    assert job.next_attempt_at <= clock()

    again = make_runner(config, conn, clock)
    await drain(again, conn)
    assert db.get_visit_row(conn, VISIT_A).state is VisitState.READY  # type: ignore[union-attr]


async def test_job_that_used_every_attempt_fails_at_once(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    db.update_job(conn, db.Job(VISIT_A, "render", 4, clock(), None))
    renderer = StubRenderer()
    runner = make_runner(config, conn, clock, renderer=renderer)
    await runner.run_due()
    row = db.get_visit_row(conn, VISIT_A)
    assert row is not None and row.state is VisitState.FAILED
    assert row.error == "the worker stopped during the render stage 4 times"
    assert renderer.grid_calls == []
    final, _ = visit_paths(config, visit)
    assert read_visit_json(final).visit.state is VisitState.FAILED


async def test_published_directory_is_adopted_after_a_crash(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    """Killed after the rename but before the database update."""
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    db.update_job(conn, db.Job(VISIT_A, "render", 1, clock(), None))
    final, work = visit_paths(config, visit)
    final.mkdir(parents=True)
    ready = visit.model_copy(update={"state": VisitState.READY})
    write_visit_json(final, VisitRecord(visit=ready, outputs=VisitOutputs()))
    (final / EXPORT_RECORD).write_text("{}")
    work.mkdir()  # a stray work directory too
    renderer = StubRenderer()
    runner = make_runner(config, conn, clock, renderer=renderer)
    job = db.get_job(conn, VISIT_A)
    assert job is not None
    await runner.process(job)
    row = db.get_visit_row(conn, VISIT_A)
    assert row is not None and row.state is VisitState.READY
    assert row.dir == visit_rel_dir(visit.id, visit.start)
    job = db.get_job(conn, VISIT_A)
    assert job is not None and job.stage == "notify"
    assert renderer.grid_calls == []
    assert not work.exists() and not (final / EXPORT_RECORD).exists()


async def test_missing_work_dir_goes_back_to_export(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    db.update_job(conn, db.Job(VISIT_A, "render", 0, clock(), None))
    runner = make_runner(config, conn, clock)
    job = db.get_job(conn, VISIT_A)
    assert job is not None
    await runner.process(job)
    job = db.get_job(conn, VISIT_A)
    assert job is not None and job.stage == "export" and job.attempts == 0
    await drain(runner, conn)
    assert db.get_visit_row(conn, VISIT_A).state is VisitState.READY  # type: ignore[union-attr]


async def test_stray_work_dirs_are_cleaned_up_on_start(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    pending = make_closed_visit(VISIT_A, T0)
    store_closed(conn, pending, config)
    _, pending_work = visit_paths(config, pending)
    pending_work.mkdir(parents=True)
    stray = config.paths.data_dir / "visits/2026/12/16/01KCCCCCCCCCCCCCCCCCCCCCCC.tmp"
    (stray / "clips").mkdir(parents=True)
    (stray / "clips" / "gate.mp4").write_bytes(b"x")
    runner = make_runner(config, conn, clock)
    assert runner.cleanup_work_dirs() == [stray]
    assert not stray.exists() and pending_work.is_dir()


async def test_run_loop_processes_jobs_until_stopped(
    config: Config, conn: sqlite3.Connection, clock: FakeClock
) -> None:
    runner = make_runner(config, conn, clock)
    task = asyncio.create_task(runner.run())
    await asyncio.sleep(0.05)
    visit = make_closed_visit(VISIT_A, T0)
    store_closed(conn, visit, config)
    runner.wake()

    def ready() -> bool:
        row = db.get_visit_row(conn, VISIT_A)
        return row is not None and row.state is VisitState.READY and not db.list_jobs(conn)

    await wait_for(ready, 5)
    status = runner.status()
    assert status["running"] is True and status["total"] == 0
    runner.stop()
    await asyncio.wait_for(task, 5)
    assert runner.status()["running"] is False
