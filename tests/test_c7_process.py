"""C7 acceptance 2 and the smoke-test recipe, with the real ``protect-visits worker``
process in fake Protect mode: post the scenario's webhooks with the fake helper,
kill the worker (SIGKILL) while the visit renders, restart it and stop it
gracefully (SIGTERM) while ffmpeg runs, start it once more, and see the visit
finish once, with no stray work directory; then stop it with SIGTERM.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import yaml

from protect_visits.visitfile import read_visit_json

SECRET = "process-test-webhook-secret-0123456789abcdef"
SRC = Path(__file__).resolve().parents[1] / "src"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def _write_config(tmp_path: Path, port: int) -> Path:
    data = {
        "protect": {"host": "192.0.2.1", "username": "fake", "password": "fake-password"},
        "cameras": [
            {"key": "gate", "name": "Gate", "protect_name": "Gate", "order": 1},
            {"key": "driveway", "name": "Driveway", "protect_name": "Driveway", "order": 2},
            {"key": "circle", "name": "Circle", "protect_name": "Circle", "order": 3},
            {"key": "porch", "name": "Porch", "protect_name": "Porch", "order": 4},
        ],
        "visits": {"quiet_seconds": 1, "event_poll_seconds": 0.5, "reconcile_seconds": 3600},
        "export": {
            "pre_roll_seconds": 1,
            "post_roll_seconds": 1,
            "settle_seconds": 0.2,
            "retry_backoff_seconds": [0],
        },
        # Big enough that rendering takes a moment, so the kill lands in it.
        "render": {
            "grid_width": 1280,
            "grid_height": 720,
            "sequence_width": 1280,
            "sequence_height": 720,
            "fps": 15,
            "preset": "medium",
        },
        "webhook": {"listen": f"127.0.0.1:{port}", "secret": SECRET},
        "web": {
            "listen": "127.0.0.1:8000",
            "public_base_url": "https://cameras.example.test",
            "access": {"enforce_jwt": False},
        },
        "paths": {
            "data_dir": str(tmp_path / "data"),
            "state_db": str(tmp_path / "state" / "catalog.sqlite"),
        },
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def _env(config: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PV_") and k != "PYTHONPATH"}
    env.update(
        {
            "PYTHONPATH": str(SRC),
            "PROTECT_VISITS_CONFIG": str(config),
            "PV_FAKE_PROTECT": "1",
            "PV_FAKE_TIME_SCALE": "0.03",
            "PV_FAKE_START_DELAY_SECONDS": "0.5",
            "PV_WEBHOOK_SECRET": SECRET,  # read by the fake helper only
        }
    )
    return env


class Proc:
    def __init__(self, env: dict[str, str], log: Path) -> None:
        self.log = log.open("ab")
        self.p = subprocess.Popen(
            [sys.executable, "-m", "protect_visits", "worker"],
            env=env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )

    def close(self) -> None:
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait(10)
        self.log.close()


@pytest.fixture
def procs() -> Iterator[list[Proc]]:
    started: list[Proc] = []
    yield started
    for proc in started:
        proc.close()


def _wait_healthy(proc: Proc, port: int, timeout: float = 20) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        assert proc.p.poll() is None, f"worker exited with {proc.p.returncode}"
        try:
            resp = httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=2)
            if resp.status_code == 200:
                data = resp.json()
                assert isinstance(data, dict)
                return data
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise AssertionError("worker did not become healthy")


def _ffmpeg_pids(tmp_path: Path, parent: int | None = None) -> list[int]:
    """ffmpeg processes working on files under ``tmp_path`` (children of ``parent``)."""
    found: list[int] = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            args = (proc / "cmdline").read_bytes().split(b"\0")
            ppid = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        if not args or not args[0].endswith(b"ffmpeg"):
            continue
        if parent is not None and ppid != parent:
            continue
        if any(str(tmp_path).encode() in a for a in args):
            found.append(int(proc.name))
    return found


def _kill_orphans(tmp_path: Path) -> None:
    """SIGKILL leaves the worker's ffmpeg running; a real crash takes it along."""
    deadline = time.monotonic() + 10
    while (pids := _ffmpeg_pids(tmp_path)) and time.monotonic() < deadline:
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.05)
    assert not _ffmpeg_pids(tmp_path)


def _visits(db_path: Path) -> list[tuple[str, str, str | None]]:
    if not db_path.exists():
        return []
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        return [
            (str(r[0]), str(r[1]), r[2])
            for r in conn.execute("SELECT id, state, dir FROM visits ORDER BY start")
        ]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _jobs(db_path: Path) -> list[tuple[str, str, int]]:
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        return [(str(r[0]), str(r[1]), int(r[2])) for r in conn.execute("SELECT * FROM jobs")]
    finally:
        conn.close()


def test_worker_process_killed_during_render_finishes_after_restart(
    tmp_path: Path, procs: list[Proc]
) -> None:
    port = _free_port()
    config = _write_config(tmp_path, port)
    env = _env(config)
    db_path = tmp_path / "state" / "catalog.sqlite"
    log = tmp_path / "worker.log"

    first = Proc(env, log)
    procs.append(first)
    health = _wait_healthy(first, port)
    assert health["fake_protect"] is True

    helper = subprocess.run(
        [
            sys.executable,
            "-m",
            "protect_visits.worker.fake",
            "post-webhooks",
            "--url",
            f"http://127.0.0.1:{port}",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert helper.returncode == 0, helper.stdout + helper.stderr
    posted = [json.loads(line) for line in helper.stdout.splitlines()]
    assert [p["status"] for p in posted] == [204] * 6

    # Kill (SIGKILL) as soon as the visit is rendering.
    deadline = time.monotonic() + 60
    states: list[str] = []
    while time.monotonic() < deadline:
        visits = _visits(db_path)
        if visits and visits[0][1] in ("rendering", "ready", "failed"):
            states.append(visits[0][1])
            break
        time.sleep(0.02)
    first.p.send_signal(signal.SIGKILL)
    first.p.wait(10)
    assert states == ["rendering"], f"visit state when killed: {states}"
    [(visit_id, _, visit_dir)] = _visits(db_path)
    assert visit_dir is None
    work = list((tmp_path / "data" / "visits").glob(f"*/*/*/{visit_id}.tmp"))
    assert len(work) == 1

    _kill_orphans(tmp_path)

    # Restart; it resumes the render at once. Stop it gracefully (SIGTERM) while
    # its ffmpeg runs: ffmpeg is stopped too, and the job keeps its stage and
    # attempt count (the interrupted attempt is given back).
    [(_, stage, attempts)] = _jobs(db_path)
    assert stage == "render"
    interrupted = Proc(env, log)
    procs.append(interrupted)
    deadline = time.monotonic() + 30
    while not _ffmpeg_pids(tmp_path, interrupted.p.pid) and time.monotonic() < deadline:
        assert interrupted.p.poll() is None
        time.sleep(0.02)
    assert _ffmpeg_pids(tmp_path, interrupted.p.pid), "the resumed render did not start"
    interrupted.p.send_signal(signal.SIGTERM)
    assert interrupted.p.wait(15) == 0
    time.sleep(0.2)
    assert not _ffmpeg_pids(tmp_path)
    assert _jobs(db_path) == [(visit_id, "render", attempts)]
    assert len(list((tmp_path / "data" / "visits").glob(f"*/*/*/{visit_id}.tmp"))) == 1

    second = Proc(env, log)
    procs.append(second)
    _wait_healthy(second, port)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        visits = _visits(db_path)
        if visits and visits[0][1] == "ready" and not _jobs(db_path):
            break
        time.sleep(0.1)
    visits = _visits(db_path)
    assert [(v[0], v[1]) for v in visits] == [(visit_id, "ready")]
    final = tmp_path / "data" / str(visits[0][2])
    assert final.name == visit_id and final.is_dir()
    assert sorted(p.name for p in final.parent.iterdir()) == [visit_id]  # no .tmp left
    record = read_visit_json(final)
    assert record.visit.state.value == "ready"
    assert sorted(d.event_id for d in record.visit.detections) == [
        "ups-1",
        "ups-2",
        "ups-3",
        "ups-4",
        "ups-5",
        "ups-6",
    ]
    for name in ("grid.mp4", "sequence.mp4", "poster.jpg"):
        assert (final / name).stat().st_size > 0

    # Graceful stop.
    started = time.monotonic()
    second.p.send_signal(signal.SIGTERM)
    assert second.p.wait(15) == 0
    assert time.monotonic() - started < 10
    lines = [json.loads(line) for line in log.read_text().splitlines() if line.startswith("{")]
    messages = [line["msg"] for line in lines]
    assert any("FAKE PROTECT MODE" in m for m in messages)
    assert "worker stopped" in messages
    assert not any(SECRET in line for line in log.read_text().splitlines())
