"""Clip exporter (spec C4): export each camera's footage for a visit's window.

This module holds the export logic only. It writes no database rows and changes
no visit state: the orchestrator (C7) owns the ``jobs`` table, the ``.tmp`` work
directory, stage-level retries and the ``exporting`` -> ``rendering`` /
``failed`` transitions. C7 calls these functions and acts on the result.

Public API
----------
- :func:`compute_window` ``(visit, config) -> VisitWindow``: the export window,
  ``visit.start - pre_roll`` to ``visit.end + post_roll``.
- :func:`export_ready_at` ``(visit, config) -> datetime``: the earliest time to
  export, ``closed_at + settle_seconds`` (C7 schedules the job for then).
- :func:`cameras_to_export` ``(visit, config) -> list[str]``: camera keys with
  at least one detection, in grid order. Cameras without a detection are never
  exported.
- :func:`retry_delay` ``(retry, config) -> float``: the backoff before retry
  number ``retry`` (1-based).
- :func:`clip_relpath` ``(camera_key) -> str``: ``clips/<camera_key>.mp4``,
  the clip path relative to the visit directory (as written in ``visit.json``).
- ``async`` :func:`export_visit_clips` ``(visit, config, gateway, clips_dir, *,
  camera_ids, sleep=asyncio.sleep, probe=probe_video_duration) ->
  ExportOutcome``: exports the whole window for every camera in
  :func:`cameras_to_export` to ``clips_dir/<camera_key>.mp4``.
- :class:`ExportOutcome`: the window plus one :class:`CameraExport` per camera
  (path, duration, attempts, error, short flag); ``all_failed`` says the visit
  must fail and not go on to render, ``error`` is the message to record then.
- :func:`visit_cameras` ``(outcome, config) -> list[VisitCamera]`` and
  :func:`apply_export_outcome` ``(record, outcome, config) -> VisitRecord``:
  the ``cameras`` and ``window`` entries of ``visit.json``, including each
  failed camera with ``clip=None`` and its ``error``.

Rules and choices
-----------------
- **Attempts.** ``export.retries`` is the number of *retries*, so each camera
  gets up to ``retries + 1`` attempts. Before retry ``n`` the exporter waits
  ``retry_backoff_seconds[n - 1]``; when the list is shorter than ``retries``
  its last entry is reused, and an empty list means no wait.
- **Concurrency.** At most ``export.concurrency`` calls to
  ``gateway.export_clip`` run at once (an ``asyncio.Semaphore``). The slot is
  held only during the gateway call, not during backoff or ffprobe, so a camera
  waiting to retry does not block the others.
- **Files.** The gateway writes ``.part`` and renames (both the real gateway and
  the fake); this module does not repeat that. Before the first attempt and
  after every failed attempt it removes ``clips_dir/<key>.mp4`` and its
  ``.part`` file, so a failed camera leaves nothing at its destination. Clips
  are always exported afresh; a clip left by an earlier run is replaced.
- **Probe.** Every exported clip is read with ffprobe (``probe``). A clip that
  ffprobe cannot read counts as a failed attempt (and is retried). A clip
  shorter than 80 % of the window (:data:`SHORT_CLIP_FRACTION`) is kept, a
  warning is logged and ``CameraExport.short`` is set; the renderer pads it.
- **Errors.** Any ``Exception`` from the gateway counts as a failed attempt
  (``ExportError`` is the expected one). Cancellation propagates. A camera with
  no Protect id in ``camera_ids`` fails at once without calling the gateway.
- **Partial success.** The visit goes on with the cameras that worked; it fails
  only when every camera failed (or it has no detections at all).
- **Window end.** ``visit.end`` is normally set when the grouper closes a visit.
  If it is missing, ``closed_at`` is used, then the latest detection end;
  :func:`compute_window` raises ``ValueError`` when none is known.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .config import Config
from .gateway import ExportError, ProtectGateway
from .models import Visit
from .protect.probe import probe_video_duration
from .visitfile import VisitCamera, VisitRecord, VisitWindow

__all__ = [
    "CLIPS_DIRNAME",
    "SHORT_CLIP_FRACTION",
    "CameraExport",
    "ExportOutcome",
    "apply_export_outcome",
    "cameras_to_export",
    "clip_relpath",
    "compute_window",
    "export_ready_at",
    "export_visit_clips",
    "retry_delay",
    "visit_cameras",
]

log = logging.getLogger(__name__)

CLIPS_DIRNAME = "clips"
"""Name of the clips directory inside a visit directory (spec 2.2)."""

SHORT_CLIP_FRACTION = 0.8
"""A clip shorter than this fraction of the window is kept but logged as short."""

SleepFn = Callable[[float], Awaitable[object]]
ProbeFn = Callable[[Path], Awaitable[float]]


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _visit_end(visit: Visit) -> datetime:
    if visit.end is not None:
        return visit.end
    if visit.closed_at is not None:
        return visit.closed_at
    ends = [d.end for d in visit.detections if d.end is not None]
    if ends:
        return max(ends)
    raise ValueError(f"visit {visit.id} has no end time (not closed yet?)")


def compute_window(visit: Visit, config: Config) -> VisitWindow:
    """The export window: ``visit.start - pre_roll`` to ``visit.end + post_roll``."""
    start = visit.start - timedelta(seconds=config.export.pre_roll_seconds)
    end = _visit_end(visit) + timedelta(seconds=config.export.post_roll_seconds)
    if end <= start:
        raise ValueError(f"visit {visit.id} has an empty export window ({start} to {end})")
    return VisitWindow(start=start, end=end)


def export_ready_at(visit: Visit, config: Config) -> datetime:
    """When Protect should have written the footage: ``closed_at + settle_seconds``.

    Raises ``ValueError`` for a visit that is not closed.
    """
    if visit.closed_at is None:
        raise ValueError(f"visit {visit.id} is not closed yet")
    return visit.closed_at + timedelta(seconds=config.export.settle_seconds)


def cameras_to_export(visit: Visit, config: Config) -> list[str]:
    """Keys of cameras with at least one detection, in grid (``order``) order.

    Keys that are not configured come last, sorted by key (they cannot be
    exported unless ``camera_ids`` knows them, but they are reported).
    """
    seen = {d.camera_key for d in visit.detections}
    ordered = [c.key for c in config.cameras_by_order if c.key in seen]
    extra = sorted(seen.difference(ordered))
    return ordered + extra


def retry_delay(retry: int, config: Config) -> float:
    """Seconds to wait before retry number ``retry`` (1-based).

    Uses ``retry_backoff_seconds[retry - 1]``, reusing the last entry when the
    list is shorter; an empty list means no wait.
    """
    if retry < 1:
        raise ValueError("retry numbers start at 1")
    backoff = config.export.retry_backoff_seconds
    if not backoff:
        return 0.0
    return float(backoff[min(retry, len(backoff)) - 1])


def clip_relpath(camera_key: str) -> str:
    """``clips/<camera_key>.mp4``, relative to the visit directory."""
    return f"{CLIPS_DIRNAME}/{camera_key}.mp4"


def _camera_name(config: Config, camera_key: str) -> str:
    try:
        return config.camera(camera_key).name
    except KeyError:
        return camera_key


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CameraExport:
    """The export result for one camera.

    ``path`` and ``duration_seconds`` are set when the export worked, ``error``
    when it failed after every attempt. ``attempts`` counts gateway calls.
    """

    camera_key: str
    path: Path | None = None
    duration_seconds: float | None = None
    attempts: int = 0
    error: str | None = None
    short: bool = False

    @property
    def ok(self) -> bool:
        return self.path is not None and self.error is None


@dataclass(frozen=True)
class ExportOutcome:
    """Everything one :func:`export_visit_clips` run produced.

    ``cameras`` is in grid order (see :func:`cameras_to_export`).
    """

    visit_id: str
    window: VisitWindow
    cameras: list[CameraExport] = field(default_factory=list)

    @property
    def window_seconds(self) -> float:
        return (self.window.end - self.window.start).total_seconds()

    @property
    def succeeded(self) -> list[CameraExport]:
        return [c for c in self.cameras if c.ok]

    @property
    def failed(self) -> list[CameraExport]:
        return [c for c in self.cameras if not c.ok]

    @property
    def all_failed(self) -> bool:
        """True when no camera has a clip: the visit fails and is not rendered."""
        return not self.succeeded

    @property
    def error(self) -> str | None:
        """The visit-level error to record when :attr:`all_failed`, else ``None``."""
        if not self.all_failed:
            return None
        if not self.cameras:
            return "visit has no detections, so there is nothing to export"
        details = "; ".join(f"{c.camera_key}: {c.error}" for c in self.cameras)
        return f"every clip export failed ({details})"

    def result(self, camera_key: str) -> CameraExport:
        """The result for ``camera_key`` (``KeyError`` if it was not exported)."""
        for cam in self.cameras:
            if cam.camera_key == camera_key:
                return cam
        raise KeyError(camera_key)


def visit_cameras(outcome: ExportOutcome, config: Config) -> list[VisitCamera]:
    """The ``cameras`` entries of ``visit.json`` for an export outcome.

    A camera that worked gets ``clip = clips/<key>.mp4`` and the window as its
    ``clip_start``/``clip_end`` (exports start at the requested time, spec C6).
    A failed camera keeps ``clip=None`` and records its ``error``.
    """
    out: list[VisitCamera] = []
    for cam in outcome.cameras:
        name = _camera_name(config, cam.camera_key)
        if cam.ok:
            out.append(
                VisitCamera(
                    key=cam.camera_key,
                    name=name,
                    clip=clip_relpath(cam.camera_key),
                    clip_start=outcome.window.start,
                    clip_end=outcome.window.end,
                )
            )
        else:
            out.append(VisitCamera(key=cam.camera_key, name=name, error=cam.error))
    return out


def apply_export_outcome(
    record: VisitRecord, outcome: ExportOutcome, config: Config
) -> VisitRecord:
    """A copy of ``record`` with ``cameras`` and ``window`` from ``outcome``.

    Visit state and ``visit.error`` are left alone: C7 sets them (use
    :attr:`ExportOutcome.error` when :attr:`ExportOutcome.all_failed`).
    """
    return record.model_copy(
        update={"cameras": visit_cameras(outcome, config), "window": outcome.window}
    )


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("could not remove %s: %s", path, exc)


def _clean_destination(dest: Path) -> None:
    _remove_quietly(dest)
    _remove_quietly(dest.with_suffix(".part"))


def _describe(exc: Exception) -> str:
    text = str(exc).strip()
    if isinstance(exc, ExportError):
        return text or "export failed"
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


async def _export_camera(
    camera_key: str,
    *,
    visit_id: str,
    window: VisitWindow,
    config: Config,
    gateway: ProtectGateway,
    clips_dir: Path,
    camera_ids: Mapping[str, str],
    semaphore: asyncio.Semaphore,
    sleep: SleepFn,
    probe: ProbeFn,
) -> CameraExport:
    dest = clips_dir / f"{camera_key}.mp4"
    _clean_destination(dest)
    protect_id = camera_ids.get(camera_key)
    if protect_id is None:
        error = f"camera {camera_key!r} has no Protect id"
        log.error("visit %s: cannot export %s: %s", visit_id, camera_key, error)
        return CameraExport(camera_key=camera_key, error=error)

    window_seconds = (window.end - window.start).total_seconds()
    max_attempts = config.export.retries + 1
    last_error = "export failed"
    for attempt in range(1, max_attempts + 1):
        if attempt > 1:
            delay = retry_delay(attempt - 1, config)
            if delay > 0:
                await sleep(delay)
        try:
            async with semaphore:
                await gateway.export_clip(protect_id, window.start, window.end, dest)
            duration = await probe(dest)
        except Exception as exc:
            last_error = _describe(exc)
            _clean_destination(dest)
            log.warning(
                "visit %s: export of %s failed (attempt %d of %d): %s",
                visit_id,
                camera_key,
                attempt,
                max_attempts,
                last_error,
            )
            continue

        short = duration < SHORT_CLIP_FRACTION * window_seconds
        if short:
            log.warning(
                "visit %s: clip %s is %.2f s, shorter than %d%% of the %.2f s window; "
                "keeping it (the renderer pads it)",
                visit_id,
                camera_key,
                duration,
                round(SHORT_CLIP_FRACTION * 100),
                window_seconds,
            )
        else:
            log.info("visit %s: exported %s (%.2f s)", visit_id, camera_key, duration)
        return CameraExport(
            camera_key=camera_key,
            path=dest,
            duration_seconds=duration,
            attempts=attempt,
            short=short,
        )

    error = f"{last_error} (after {max_attempts} attempt{'s' if max_attempts != 1 else ''})"
    log.error("visit %s: giving up on %s: %s", visit_id, camera_key, error)
    return CameraExport(camera_key=camera_key, attempts=max_attempts, error=error)


async def export_visit_clips(
    visit: Visit,
    config: Config,
    gateway: ProtectGateway,
    clips_dir: Path,
    *,
    camera_ids: Mapping[str, str],
    sleep: SleepFn = asyncio.sleep,
    probe: ProbeFn = probe_video_duration,
) -> ExportOutcome:
    """Export the whole window of ``visit`` for every camera that saw something.

    Args:
        visit: a closed visit (``start`` and ``end`` set).
        config: ``export`` settings and the camera list.
        gateway: where clips come from (``export_clip``).
        clips_dir: where ``<camera_key>.mp4`` files go (created if missing);
            normally ``<visit dir>.tmp/clips``.
        camera_ids: camera key -> Protect camera id (e.g. ``CameraMap.key_to_id``).
        sleep: awaited for retry backoff; inject a fake in tests.
        probe: returns a clip's duration in seconds, raising ``ExportError`` for
            an unreadable file (default: ffprobe).

    Never raises for a failed export; per-camera errors are in the outcome.
    It does no database writes and does not wait for ``settle_seconds``
    (C7 schedules the call at :func:`export_ready_at`).
    """
    window = compute_window(visit, config)
    keys = cameras_to_export(visit, config)
    if not keys:
        log.error("visit %s: no detections, nothing to export", visit.id)
        return ExportOutcome(visit_id=visit.id, window=window)

    clips_dir.mkdir(parents=True, exist_ok=True)
    semaphore = asyncio.Semaphore(config.export.concurrency)
    results = await asyncio.gather(
        *(
            _export_camera(
                key,
                visit_id=visit.id,
                window=window,
                config=config,
                gateway=gateway,
                clips_dir=clips_dir,
                camera_ids=camera_ids,
                semaphore=semaphore,
                sleep=sleep,
                probe=probe,
            )
            for key in keys
        )
    )
    outcome = ExportOutcome(visit_id=visit.id, window=window, cameras=list(results))
    if outcome.all_failed:
        log.error("visit %s: %s", visit.id, outcome.error)
    elif outcome.failed:
        log.warning(
            "visit %s: continuing with %d of %d cameras (failed: %s)",
            visit.id,
            len(outcome.succeeded),
            len(outcome.cameras),
            ", ".join(c.camera_key for c in outcome.failed),
        )
    return outcome
