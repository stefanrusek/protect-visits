"""Shared helpers for the C7 tests (no tests here)."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path

from c0_samples import make_config
from protect_visits import db
from protect_visits.config import Config, PathsConfig
from protect_visits.models import Detection, PlateRead, Visit, VisitState
from protect_visits.planner import Shot
from protect_visits.push import PushRequest
from protect_visits.renderer import ClipInput, RenderError
from protect_visits.testing import FakeProtectGateway
from protect_visits.visitfile import VisitWindow
from protect_visits.worker.jobs import RenderBackend


def c7_config(tmp_path: Path, **env: str) -> Config:
    """A small, fast config whose data dir and catalog live under ``tmp_path``."""
    base = {
        "PV_RENDER_WIDTH": "320",
        "PV_RENDER_HEIGHT": "180",
        "PV_RENDER_FPS": "5",
        "PV_EXPORT_SETTLE_SECONDS": "0",
        "PV_EXPORT_RETRY_BACKOFF_SECONDS": "0",
    }
    cfg = make_config(**{**base, **env})
    return cfg.model_copy(
        update={
            "paths": PathsConfig(
                data_dir=tmp_path / "data", state_db=tmp_path / "state" / "catalog.sqlite"
            )
        }
    )


def make_closed_visit(
    visit_id: str,
    start: datetime,
    *,
    cameras: Sequence[str] = ("gate", "driveway"),
    length: float = 8.0,
    plates: Sequence[PlateRead] = (),
) -> Visit:
    detections = [
        Detection(
            event_id=f"{visit_id}-{i}",
            camera_key=key,
            types=["vehicle"],
            start=start + timedelta(seconds=2 * i),
            end=start + timedelta(seconds=2 * i + length),
        )
        for i, key in enumerate(cameras)
    ]
    end = max(d.end for d in detections if d.end is not None)
    return Visit(
        id=visit_id,
        state=VisitState.CLOSED,
        opened_at=start,
        closed_at=end + timedelta(seconds=30),
        start=start,
        end=end,
        capped=False,
        detections=detections,
        plates=list(plates),
        error=None,
    )


def store_closed(conn: sqlite3.Connection, visit: Visit, config: Config) -> None:
    """What the visit runner (C3) stores when a visit closes."""
    assert visit.closed_at is not None
    with db.transaction(conn):
        db.upsert_visit(conn, visit)
        db.upsert_job(
            conn,
            db.Job(
                visit_id=visit.id,
                stage=db.JobStage.EXPORT.value,
                attempts=0,
                next_attempt_at=visit.closed_at + timedelta(seconds=config.export.settle_seconds),
            ),
        )


class QuickGateway(FakeProtectGateway):
    """The fake gateway, but exports write a few bytes instead of running ffmpeg."""

    async def export_clip(
        self, camera_protect_id: str, start: datetime, end: datetime, dest: Path
    ) -> None:
        key = self.camera_map.key_for(camera_protect_id)
        attempt = self.export_attempts.get(key or camera_protect_id, 0) + 1
        self.export_attempts[key or camera_protect_id] = attempt
        if key is None or self._should_fail(key, attempt):
            from protect_visits.gateway import ExportError

            raise ExportError(f"quick export failure for {key} (attempt {attempt})")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"clip")


async def quick_probe(path: Path) -> float:
    return 1000.0


class StubRenderer(RenderBackend):
    """Writes placeholder outputs. ``fail_for`` visit ids raise :class:`RenderError`;
    ``block`` (if set) is awaited inside the grid render."""

    def __init__(
        self,
        *,
        fail_for: Sequence[str] = (),
        block: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.fail_for = set(fail_for)
        self.block = block
        self.grid_calls: list[Path] = []
        self.sequence_calls: list[list[Shot]] = []
        self.poster_calls: list[Path] = []

    def _visit_of(self, dest: Path) -> str:
        return dest.parent.name.removesuffix(".tmp")

    async def grid(
        self,
        inputs: Sequence[ClipInput],
        window: VisitWindow,
        config: Config,
        dest: Path,
        plates: Sequence[PlateRead],
    ) -> None:
        self.grid_calls.append(dest)
        if self.block is not None:
            await self.block()
        if self._visit_of(dest) in self.fail_for:
            raise RenderError("grid render failed (exit 1)", "Invalid data found")
        assert inputs and all(i.path.is_file() for i in inputs)
        dest.write_bytes(b"grid")

    async def sequence(
        self, shots: Sequence[Shot], clips: Sequence[ClipInput], config: Config, dest: Path
    ) -> None:
        self.sequence_calls.append(list(shots))
        dest.write_bytes(b"sequence")

    async def poster(self, grid: Path, at_seconds: float, dest: Path) -> None:
        self.poster_calls.append(dest)
        assert grid.is_file()
        dest.write_bytes(b"poster")


class RecordingSender:
    """A push sender that records every request and answers ``status``."""

    def __init__(self, status: int = 201) -> None:
        self.status = status
        self.requests: list[PushRequest] = []

    def __call__(self, request: PushRequest) -> int:
        self.requests.append(request)
        return self.status


async def wait_for(
    predicate: Callable[[], bool], timeout: float, *, interval: float = 0.05
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError(f"condition not met within {timeout} s")
        await asyncio.sleep(interval)
