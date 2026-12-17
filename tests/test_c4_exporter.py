"""C4 clip exporter: window, retries, concurrency and the outcome C7 acts on.

Exports go through :class:`FakeProtectGateway`, which writes real (tiny) H.264
clips with ffmpeg, and every clip is read back with ffprobe. Windows are a few
seconds long and backoff uses an injected ``sleep`` that only records delays.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from c0_samples import make_config
from protect_visits.config import Config
from protect_visits.exporter import (
    CLIPS_DIRNAME,
    SHORT_CLIP_FRACTION,
    CameraExport,
    ExportOutcome,
    apply_export_outcome,
    cameras_to_export,
    clip_relpath,
    compute_window,
    export_ready_at,
    export_visit_clips,
    retry_delay,
    visit_cameras,
)
from protect_visits.gateway import ExportError
from protect_visits.models import Detection, Visit, VisitState
from protect_visits.protect.probe import probe_video_duration
from protect_visits.testing import FailSpec, FakeProtectGateway, band_second_at, second_code
from protect_visits.visitfile import VisitRecord, VisitWindow, read_visit_json, write_visit_json

T0 = datetime(2026, 12, 17, 15, 0, 0, tzinfo=UTC)


def s(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def fast_config(**env: str) -> Config:
    """Default cameras, a short pre/post roll and quick backoff values."""
    base = {
        "PV_EXPORT_PRE_ROLL_SECONDS": "0.5",
        "PV_EXPORT_POST_ROLL_SECONDS": "0.5",
        "PV_EXPORT_SETTLE_SECONDS": "15",
        "PV_EXPORT_CONCURRENCY": "2",
        "PV_EXPORT_RETRIES": "2",
        "PV_EXPORT_RETRY_BACKOFF_SECONDS": "10,30",
    }
    return make_config(**{**base, **env})


def visit_on(*cameras: str, start: float = 0.0, length: float = 2.0) -> Visit:
    """A closed visit with one detection per camera, staggered by 0.5 s."""
    detections = [
        Detection(
            event_id=f"ev-{i}",
            camera_key=key,
            types=["vehicle"],
            start=s(start + 0.5 * i),
            end=s(start + 0.5 * i + 1.0),
        )
        for i, key in enumerate(cameras)
    ]
    end = max((d.end for d in detections if d.end is not None), default=s(start + length))
    return Visit(
        id="01JFAKEVISIT0000000000000",
        state=VisitState.EXPORTING,
        opened_at=s(start),
        closed_at=end + timedelta(seconds=30),
        start=s(start),
        end=end,
        capped=False,
        detections=detections,
        plates=[],
        error=None,
    )


class SleepRecorder:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def gateway_for(
    config: Config,
    *,
    fail: dict[str, FailSpec] | None = None,
    delay: float = 0.0,
) -> FakeProtectGateway:
    return FakeProtectGateway(
        config, fail_exports=fail, export_delay_seconds=delay, clip_width=160, clip_height=90
    )


async def run_export(
    config: Config,
    visit: Visit,
    gateway: FakeProtectGateway,
    clips_dir: Path,
    sleep: SleepRecorder | None = None,
) -> ExportOutcome:
    return await export_visit_clips(
        visit,
        config,
        gateway,
        clips_dir,
        camera_ids=gateway.camera_map.key_to_id,
        sleep=sleep or SleepRecorder(),
    )


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_window_adds_pre_and_post_roll() -> None:
    config = make_config()  # 5 s pre-roll and post-roll
    visit = visit_on("gate", "driveway")
    window = compute_window(visit, config)
    assert window.start == visit.start - timedelta(seconds=5)
    assert visit.end is not None
    assert window.end == visit.end + timedelta(seconds=5)


def test_window_end_falls_back_to_closed_at_then_detections() -> None:
    config = fast_config()
    visit = visit_on("gate")
    assert visit.closed_at is not None
    no_end = visit.model_copy(update={"end": None})
    assert compute_window(no_end, config).end == visit.closed_at + timedelta(seconds=0.5)
    open_visit = no_end.model_copy(update={"closed_at": None})
    assert compute_window(open_visit, config).end == s(1.0) + timedelta(seconds=0.5)
    nothing = open_visit.model_copy(
        update={"detections": [open_visit.detections[0].model_copy(update={"end": None})]}
    )
    with pytest.raises(ValueError, match="no end time"):
        compute_window(nothing, config)


def test_export_ready_at_is_closed_at_plus_settle() -> None:
    config = make_config()  # settle 15 s
    visit = visit_on("gate")
    assert visit.closed_at is not None
    assert export_ready_at(visit, config) == visit.closed_at + timedelta(seconds=15)
    with pytest.raises(ValueError, match="not closed"):
        export_ready_at(visit.model_copy(update={"closed_at": None}), config)


def test_cameras_to_export_only_with_detections_in_grid_order() -> None:
    config = fast_config()
    visit = visit_on("porch", "gate", "driveway", "gate")
    assert cameras_to_export(visit, config) == ["gate", "driveway", "porch"]


def test_retry_delay_reuses_last_backoff_entry() -> None:
    config = fast_config(PV_EXPORT_RETRY_BACKOFF_SECONDS="1,2")
    assert [retry_delay(n, config) for n in range(1, 6)] == [1.0, 2.0, 2.0, 2.0, 2.0]
    with pytest.raises(ValueError):
        retry_delay(0, config)
    empty = config.model_copy(
        update={"export": config.export.model_copy(update={"retry_backoff_seconds": []})}
    )
    assert retry_delay(3, empty) == 0.0


def test_outcome_with_no_cameras_has_failed() -> None:
    window = VisitWindow(start=s(0), end=s(3))
    outcome = ExportOutcome(visit_id="v", window=window)
    assert outcome.all_failed
    assert outcome.error is not None and "no detections" in outcome.error
    ok = ExportOutcome(
        visit_id="v",
        window=window,
        cameras=[CameraExport("gate", path=Path("x.mp4"), duration_seconds=3.0, attempts=1)],
    )
    assert not ok.all_failed and ok.error is None


# ---------------------------------------------------------------------------
# Acceptance 1: three cameras, whole window, via .part
# ---------------------------------------------------------------------------


async def test_three_cameras_export_the_whole_window(tmp_path: Path) -> None:
    config = fast_config()
    visit = visit_on("gate", "driveway", "porch")
    gateway = gateway_for(config)
    clips_dir = tmp_path / "visit.tmp" / CLIPS_DIRNAME

    outcome = await run_export(config, visit, gateway, clips_dir)

    window = compute_window(visit, config)
    assert outcome.window == window
    assert not outcome.all_failed and not outcome.failed
    assert [c.camera_key for c in outcome.cameras] == ["gate", "driveway", "porch"]
    assert sorted(p.name for p in clips_dir.iterdir()) == ["driveway.mp4", "gate.mp4", "porch.mp4"]

    # Every camera got the whole window, not its own detection times, via .part.
    assert len(gateway.export_calls) == 3
    for call in gateway.export_calls:
        assert call.ok
        assert (call.start, call.end) == (window.start, window.end)
        assert call.part == call.dest.with_suffix(".part")
        assert call.dest.parent == clips_dir
        assert not call.part.exists()
    # Cameras without a detection are not exported.
    assert {c.camera_key for c in gateway.export_calls} == {"gate", "driveway", "porch"}

    for result in outcome.cameras:
        assert result.ok and result.attempts == 1 and not result.short
        assert result.path == clips_dir / f"{result.camera_key}.mp4"
        assert result.duration_seconds == pytest.approx(outcome.window_seconds, abs=0.3)
        assert await probe_video_duration(result.path) == result.duration_seconds
        # The clip starts at the window start: its burned-in second matches.
        assert band_second_at(result.path, 0.2) == second_code(window.start + timedelta(0, 0.2))


async def test_stale_clip_from_earlier_run_is_replaced(tmp_path: Path) -> None:
    config = fast_config()
    clips_dir = tmp_path / CLIPS_DIRNAME
    clips_dir.mkdir()
    (clips_dir / "gate.mp4").write_bytes(b"old garbage")
    gateway = gateway_for(config)
    outcome = await run_export(config, visit_on("gate"), gateway, clips_dir)
    assert outcome.result("gate").ok
    assert (clips_dir / "gate.mp4").read_bytes()[:16] != b"old garbage"


# ---------------------------------------------------------------------------
# Acceptance 2: concurrency limit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_concurrency_never_exceeds_limit(tmp_path: Path, limit: int) -> None:
    config = fast_config(PV_EXPORT_CONCURRENCY=str(limit))
    visit = visit_on("gate", "driveway", "circle", "porch", "garage")
    gateway = gateway_for(config, delay=0.1)
    outcome = await run_export(config, visit, gateway, tmp_path / CLIPS_DIRNAME)
    assert len(outcome.succeeded) == 5
    assert gateway.max_concurrent_exports == limit


async def test_concurrency_slot_is_free_during_backoff(tmp_path: Path) -> None:
    """A camera waiting to retry does not hold a slot from the other cameras."""
    config = fast_config(PV_EXPORT_CONCURRENCY="1", PV_EXPORT_RETRIES="1")
    gateway = gateway_for(config, fail={"gate": [1]})
    order: list[str] = []

    async def sleep(delay: float) -> None:
        # While gate backs off, driveway must be able to finish its export.
        for _ in range(200):
            if any(c.ok and c.camera_key == "driveway" for c in gateway.export_calls):
                break
            await asyncio.sleep(0.01)
        order.append(f"slept {delay}")

    outcome = await export_visit_clips(
        visit_on("gate", "driveway"),
        config,
        gateway,
        tmp_path / CLIPS_DIRNAME,
        camera_ids=gateway.camera_map.key_to_id,
        sleep=sleep,
    )
    assert order == ["slept 10.0"]
    assert [(c.camera_key, c.attempt, c.ok) for c in gateway.export_calls] == [
        ("gate", 1, False),
        ("driveway", 1, True),
        ("gate", 2, True),
    ]
    assert len(outcome.succeeded) == 2


# ---------------------------------------------------------------------------
# Retries and backoff
# ---------------------------------------------------------------------------


async def test_transient_failure_is_retried_after_backoff(tmp_path: Path) -> None:
    config = fast_config()
    gateway = gateway_for(config, fail={"gate": [1, 2]})
    sleep = SleepRecorder()
    outcome = await run_export(config, visit_on("gate"), gateway, tmp_path / "clips", sleep)
    gate = outcome.result("gate")
    assert gate.ok and gate.attempts == 3
    assert sleep.delays == [10.0, 30.0]
    assert [c.attempt for c in gateway.export_calls] == [1, 2, 3]


async def test_backoff_reuses_last_entry_when_list_is_short(tmp_path: Path) -> None:
    config = fast_config(PV_EXPORT_RETRIES="4", PV_EXPORT_RETRY_BACKOFF_SECONDS="1,2")
    gateway = gateway_for(config, fail={"gate": "always"})
    sleep = SleepRecorder()
    outcome = await run_export(config, visit_on("gate"), gateway, tmp_path / "clips", sleep)
    assert sleep.delays == [1.0, 2.0, 2.0, 2.0]
    assert outcome.result("gate").attempts == 5
    assert len(gateway.export_calls) == 5


async def test_zero_retries_means_one_attempt_and_no_wait(tmp_path: Path) -> None:
    config = fast_config(PV_EXPORT_RETRIES="0")
    gateway = gateway_for(config, fail={"gate": "always"})
    sleep = SleepRecorder()
    outcome = await run_export(config, visit_on("gate"), gateway, tmp_path / "clips", sleep)
    assert sleep.delays == []
    assert outcome.result("gate").attempts == 1
    assert outcome.result("gate").error == (
        "fake export failure for camera 'gate' (attempt 1) (after 1 attempt)"
    )


# ---------------------------------------------------------------------------
# Acceptance 3: one camera fails every attempt
# ---------------------------------------------------------------------------


async def test_one_camera_failing_continues_with_the_others(tmp_path: Path) -> None:
    config = fast_config()
    visit = visit_on("gate", "driveway", "porch")
    gateway = gateway_for(config, fail={"driveway": "always"})
    visit_dir = tmp_path / "visit.tmp"
    clips_dir = visit_dir / CLIPS_DIRNAME
    sleep = SleepRecorder()

    outcome = await run_export(config, visit, gateway, clips_dir, sleep)

    assert not outcome.all_failed and outcome.error is None
    assert [c.camera_key for c in outcome.succeeded] == ["gate", "porch"]
    failed = outcome.result("driveway")
    assert not failed.ok and failed.path is None and failed.attempts == 3
    assert failed.error is not None
    assert "fake export failure for camera 'driveway' (attempt 3)" in failed.error
    assert "after 3 attempts" in failed.error
    assert sleep.delays == [10.0, 30.0]
    # Nothing is left at the failed camera's destination.
    assert sorted(p.name for p in clips_dir.iterdir()) == ["gate.mp4", "porch.mp4"]

    # visit.json records the missing camera and its error.
    record = apply_export_outcome(VisitRecord(visit=visit), outcome, config)
    assert record.window == outcome.window
    write_visit_json(visit_dir, record)
    back = read_visit_json(visit_dir)
    by_key = {c.key: c for c in back.cameras}
    assert list(by_key) == ["gate", "driveway", "porch"]
    assert by_key["driveway"].clip is None
    assert by_key["driveway"].error == failed.error
    assert by_key["driveway"].name == "Driveway"
    for key in ("gate", "porch"):
        cam = by_key[key]
        assert cam.clip == clip_relpath(key) == f"clips/{key}.mp4"
        assert (visit_dir / cam.clip).is_file()
        assert (cam.clip_start, cam.clip_end) == (outcome.window.start, outcome.window.end)
        assert cam.error is None
    assert back.visit.state is VisitState.EXPORTING  # state is C7's to change


async def test_camera_without_protect_id_fails_without_calling_gateway(tmp_path: Path) -> None:
    config = fast_config()
    gateway = gateway_for(config)
    ids = {k: v for k, v in gateway.camera_map.key_to_id.items() if k != "porch"}
    outcome = await export_visit_clips(
        visit_on("gate", "porch"),
        config,
        gateway,
        tmp_path / "clips",
        camera_ids=ids,
        sleep=SleepRecorder(),
    )
    assert outcome.result("porch").error == "camera 'porch' has no Protect id"
    assert outcome.result("porch").attempts == 0
    assert {c.camera_key for c in gateway.export_calls} == {"gate"}
    assert outcome.result("gate").ok


# ---------------------------------------------------------------------------
# Acceptance 4: every camera fails
# ---------------------------------------------------------------------------


async def test_all_cameras_failing_fails_the_visit(tmp_path: Path) -> None:
    config = fast_config()
    visit = visit_on("gate", "driveway", "porch")
    gateway = gateway_for(config, fail={k: "always" for k in ("gate", "driveway", "porch")})
    clips_dir = tmp_path / CLIPS_DIRNAME
    clips_dir.mkdir()
    (clips_dir / "gate.mp4").write_bytes(b"stale")  # left by an earlier run

    outcome = await run_export(config, visit, gateway, clips_dir)

    assert outcome.all_failed
    assert outcome.succeeded == []
    assert len(outcome.failed) == 3
    assert outcome.error is not None
    assert outcome.error.startswith("every clip export failed")
    for key in ("gate", "driveway", "porch"):
        assert f"{key}: fake export failure for camera '{key}'" in outcome.error
    # Nothing at all is left for a renderer to pick up.
    assert list(clips_dir.iterdir()) == []
    assert len(gateway.export_calls) == 9
    assert all(not c.ok for c in gateway.export_calls)
    cams = visit_cameras(outcome, config)
    assert all(c.clip is None and c.error for c in cams)


async def test_visit_without_detections_exports_nothing(tmp_path: Path) -> None:
    config = fast_config()
    visit = visit_on("gate").model_copy(update={"detections": []})
    gateway = gateway_for(config)
    outcome = await run_export(config, visit, gateway, tmp_path / "clips")
    assert outcome.all_failed and outcome.cameras == []
    assert gateway.export_calls == []


# ---------------------------------------------------------------------------
# Probe: short clips and unreadable files
# ---------------------------------------------------------------------------


class ShortClipGateway(FakeProtectGateway):
    """Exports only the first ``fraction`` of the requested window."""

    fraction = 0.5

    async def export_clip(
        self, camera_protect_id: str, start: datetime, end: datetime, dest: Path
    ) -> None:
        short_end = start + (end - start) * self.fraction
        await super().export_clip(camera_protect_id, start, short_end, dest)


async def test_short_clip_is_kept_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="protect_visits.exporter")
    config = fast_config()
    gateway = ShortClipGateway(config, clip_width=160, clip_height=90)
    outcome = await export_visit_clips(
        visit_on("gate"),
        config,
        gateway,
        tmp_path / "clips",
        camera_ids=gateway.camera_map.key_to_id,
        sleep=SleepRecorder(),
    )
    gate = outcome.result("gate")
    assert gate.ok and gate.short
    assert gate.duration_seconds is not None
    assert gate.duration_seconds < SHORT_CLIP_FRACTION * outcome.window_seconds
    assert gate.path is not None and gate.path.is_file()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("shorter than 80%" in r.getMessage() for r in warnings)


class GarbageGateway(FakeProtectGateway):
    """Writes an unreadable file straight at ``dest`` on its first call."""

    garbage_calls = 0

    async def export_clip(
        self, camera_protect_id: str, start: datetime, end: datetime, dest: Path
    ) -> None:
        if self.garbage_calls == 0:
            self.garbage_calls += 1
            dest.write_bytes(b"not a video")
            return
        await super().export_clip(camera_protect_id, start, end, dest)


async def test_unreadable_clip_counts_as_failed_attempt(tmp_path: Path) -> None:
    config = fast_config(PV_EXPORT_RETRIES="0")
    gateway = GarbageGateway(config, clip_width=160, clip_height=90)
    outcome = await export_visit_clips(
        visit_on("gate"),
        config,
        gateway,
        tmp_path / "clips",
        camera_ids=gateway.camera_map.key_to_id,
        sleep=SleepRecorder(),
    )
    gate = outcome.result("gate")
    assert not gate.ok
    assert gate.error is not None and "not readable video" in gate.error
    assert not (tmp_path / "clips" / "gate.mp4").exists()


async def test_unexpected_gateway_exception_is_retried(tmp_path: Path) -> None:
    config = fast_config(PV_EXPORT_RETRIES="1")
    gateway = gateway_for(config)
    calls = 0
    real = gateway.export_clip

    async def flaky(camera_protect_id: str, start: datetime, end: datetime, dest: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            dest.write_bytes(b"half")  # a stray file must not survive
            raise OSError("connection reset")
        await real(camera_protect_id, start, end, dest)

    gateway.export_clip = flaky  # type: ignore[method-assign]
    sleep = SleepRecorder()
    outcome = await run_export(config, visit_on("gate"), gateway, tmp_path / "clips", sleep)
    assert outcome.result("gate").ok and outcome.result("gate").attempts == 2
    assert sleep.delays == [10.0]


async def test_probe_is_injectable(tmp_path: Path) -> None:
    config = fast_config(PV_EXPORT_RETRIES="0")
    gateway = gateway_for(config)

    async def bad_probe(path: Path) -> float:
        raise ExportError(f"clip {path.name} has no video stream")

    outcome = await export_visit_clips(
        visit_on("gate"),
        config,
        gateway,
        tmp_path / "clips",
        camera_ids=gateway.camera_map.key_to_id,
        sleep=SleepRecorder(),
        probe=bad_probe,
    )
    assert outcome.all_failed
    assert outcome.result("gate").error == "clip gate.mp4 has no video stream (after 1 attempt)"
    assert not (tmp_path / "clips" / "gate.mp4").exists()


async def test_unreadable_clip_is_retried(tmp_path: Path) -> None:
    config = fast_config(PV_EXPORT_RETRIES="1")
    gateway = GarbageGateway(config, clip_width=160, clip_height=90)
    sleep = SleepRecorder()
    outcome = await export_visit_clips(
        visit_on("gate"),
        config,
        gateway,
        tmp_path / "clips",
        camera_ids=gateway.camera_map.key_to_id,
        sleep=sleep,
    )
    gate = outcome.result("gate")
    assert gate.ok and gate.attempts == 2
    assert sleep.delays == [10.0]
