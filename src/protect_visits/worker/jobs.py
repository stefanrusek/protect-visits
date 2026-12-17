"""The job runner (chunk C7): drives each closed visit through ``export`` -> ``render`` ->
``notify`` from the ``jobs`` table.

The visit runner (C3) stores a closed visit with a job at stage ``export`` and
``next_attempt_at = closed_at + export.settle_seconds``. :class:`JobRunner`
picks due jobs one at a time, earliest ``next_attempt_at`` first, and runs
their stage:

``export``
    The visit becomes ``exporting``. Clips are exported (C4,
    :func:`~protect_visits.exporter.export_visit_clips`) into the work directory
    ``<data_dir>/visits/YYYY/MM/DD/<visit_id>.tmp/clips/``. The cameras and
    window are kept in ``<work dir>/.export.json`` (:data:`EXPORT_RECORD`) for
    the render stage. When at least one camera has a clip the visit becomes
    ``rendering`` and the job moves to ``render``. When every camera failed the
    stage fails (and is retried as below).

``render``
    ``grid.mp4``, ``sequence.mp4`` (planned by C5) and ``poster.jpg`` are
    rendered (C6) into the work directory, ``visit.json`` is written there with
    state ``ready``, and only then the work directory is renamed to its final
    name ``<visit_id>/`` (so a reader sees a complete visit or none). In one
    transaction the visit row becomes ``ready`` with ``dir`` set and the job
    moves to ``notify``. If the work directory or a clip is missing (e.g. it was
    removed by hand) the job goes back to ``export``.

``notify``
    One Web Push notification (C8) for the visit, then the job row is deleted.
    The visit is already ``ready``; a notify failure never changes it.

Retries
-------
Every stage gets ``1 + retries`` attempts with ``backoff`` between them (by
default ``export.retries`` and ``export.retry_backoff_seconds``: 3 retries,
10/30/90 s; the last backoff value is reused if the list is short). An attempt
is counted when it starts (the ``attempts`` column is written before the stage
runs), so a stage that crashes the process cannot loop forever: a job found with
every attempt used up fails at once. A graceful stop (cancellation, e.g.
SIGTERM) gives the attempt back and leaves the job due, so it resumes at once on
the next start.

When ``export`` or ``render`` runs out of attempts the visit becomes ``failed``
with the error: its work directory (with any clips) gets a ``visit.json`` with
state ``failed`` and is renamed to its final name like a ready visit, so the
failed visit stays listed, survives a ``reindex`` and can be deleted from the
website. The job row is deleted. When ``notify`` runs out, the job is deleted
and the visit stays ``ready``.

An ``export`` stage is not attempted while Protect is unreachable
(``protect_ready()`` false or no camera ids yet): it is postponed by
``postpone_seconds`` without counting an attempt.

Directories and crash safety
----------------------------
- ``visits.dir`` is ``NULL`` until the final directory exists; it is set in the
  same transaction as the ``ready``/``failed`` state.
- Before ``export`` or ``render`` runs, a final directory that already holds
  this visit's ``visit.json`` (the process died between the rename and the
  database update) is adopted: the row is brought up to date from the file and
  the job moves on, without rendering again.
- On start, :meth:`JobRunner.cleanup_work_dirs` removes every ``*.tmp`` work
  directory that has no job (a visit that was finished, failed or deleted).

Database use: one ``sqlite3`` connection, only from the event loop's thread,
never across an ``await`` inside a transaction (pass a connection that nothing
else uses concurrently, or a factory). :meth:`JobRunner.status` reads it too,
for ``/healthz``.

Injectable for tests: ``clock``, ``sleep`` (the poll loop), ``renderer`` (a
:class:`RenderBackend`), ``notifier`` or ``push_sender``, ``export_sleep`` and
``probe`` (passed to the exporter).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from .. import __version__
from ..config import CameraConfig, Config
from ..db import (
    Job,
    JobStage,
    delete_job,
    get_due_jobs,
    get_job,
    get_visit,
    set_visit_state,
    transaction,
    update_job,
    upsert_visit,
)
from ..exporter import CLIPS_DIRNAME, apply_export_outcome, export_visit_clips
from ..gateway import ProtectGateway
from ..models import PlateRead, Visit, VisitState
from ..planner import PlannerParams, Shot, plan_sequence, shots_to_plan
from ..protect.probe import probe_video_duration
from ..push import DEFAULT_SENDER, PushSender, send_visit_notification
from ..renderer import ClipInput, poster_offset, render_grid, render_poster, render_sequence
from ..timeutil import to_iso_z, utc_now
from ..vapid import VapidKeys, resolve_vapid_keys
from ..visitfile import (
    VISIT_JSON,
    VisitFileError,
    VisitOutputs,
    VisitRecord,
    VisitWindow,
    read_visit_json,
    visit_rel_dir,
    write_visit_json,
)

__all__ = [
    "EXPORT_RECORD",
    "GRID_FILE",
    "POSTER_FILE",
    "SEQUENCE_FILE",
    "WORK_SUFFIX",
    "JobRunner",
    "Notifier",
    "RenderBackend",
    "StageError",
]

log = logging.getLogger(__name__)

WORK_SUFFIX = ".tmp"
EXPORT_RECORD = ".export.json"
GRID_FILE = "grid.mp4"
SEQUENCE_FILE = "sequence.mp4"
POSTER_FILE = "poster.jpg"
_MAX_ERROR_CHARS = 4000

Clock = Callable[[], datetime]
Sleep = Callable[[float], Awaitable[object]]
ConnSource = sqlite3.Connection | Callable[[], sqlite3.Connection]
Notifier = Callable[[sqlite3.Connection, Visit], Awaitable[object]]
"""Sends the visit's notification. Raising counts as a failed ``notify`` attempt."""


class StageError(Exception):
    """A stage failed in an expected way (the message is the visit's error)."""


class RenderBackend:
    """The three ffmpeg renders (C6). Subclass it in tests to fail or block."""

    async def grid(
        self,
        inputs: Sequence[ClipInput],
        window: VisitWindow,
        config: Config,
        dest: Path,
        plates: Sequence[PlateRead],
    ) -> None:
        await render_grid(inputs, window, config, dest, plates=plates)

    async def sequence(
        self, shots: Sequence[Shot], clips: Sequence[ClipInput], config: Config, dest: Path
    ) -> None:
        await render_sequence(shots, clips, config, dest)

    async def poster(self, grid: Path, at_seconds: float, dest: Path) -> None:
        await render_poster(grid, at_seconds, dest)


def _describe(exc: BaseException) -> str:
    text = str(exc).strip()
    if isinstance(exc, StageError | VisitFileError):
        out = text or type(exc).__name__
    else:
        out = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    return out[-_MAX_ERROR_CHARS:] if len(out) > _MAX_ERROR_CHARS else out


class JobRunner:
    """Runs due jobs (see the module docstring).

    Args:
        config: the app config.
        gateway: the Protect gateway (for exports).
        conn: a catalog connection, or a factory that opens one (closed when
            :meth:`run` returns).
        notifier: sends one visit's notification. Default: C8's
            :func:`~protect_visits.push.send_visit_notification` with
            ``push_sender`` and VAPID keys from ``vapid_keys`` (default
            :func:`~protect_visits.vapid.resolve_vapid_keys`, resolved on first use).
        renderer: the renders (default :class:`RenderBackend`, real ffmpeg).
        protect_ready: false while Protect is known to be unreachable.
        camera_ids: camera key -> Protect id, or ``None`` while unknown (default:
            the gateway's ``camera_map`` when it has one).
        clock, sleep: time source and the poll loop's sleep.
        poll_seconds: how often the table is checked when nothing is due.
        stage_retries, stage_backoff: retries per stage and the waits between
            attempts (default ``export.retries`` / ``export.retry_backoff_seconds``).
        postpone_seconds: how far an export is pushed back while Protect is down.
        export_sleep, probe: passed to the exporter (per-camera retry waits, ffprobe).
    """

    def __init__(
        self,
        config: Config,
        gateway: ProtectGateway,
        conn: ConnSource,
        *,
        notifier: Notifier | None = None,
        push_sender: PushSender = DEFAULT_SENDER,
        vapid_keys: Callable[[], VapidKeys] | None = None,
        renderer: RenderBackend | None = None,
        protect_ready: Callable[[], bool] = lambda: True,
        camera_ids: Callable[[], Mapping[str, str] | None] | None = None,
        clock: Clock = utc_now,
        sleep: Sleep = asyncio.sleep,
        poll_seconds: float = 1.0,
        stage_retries: int | None = None,
        stage_backoff: Sequence[float] | None = None,
        postpone_seconds: float = 5.0,
        export_sleep: Sleep = asyncio.sleep,
        probe: Callable[[Path], Awaitable[float]] = probe_video_duration,
    ) -> None:
        self.config = config
        self.gateway = gateway
        self._conn_source = conn
        self._conn: sqlite3.Connection | None = (
            conn if isinstance(conn, sqlite3.Connection) else None
        )
        self._owns_conn = self._conn is None
        self._notifier = notifier or self._push_notify
        self._push_sender = push_sender
        self._vapid_keys_fn = vapid_keys or (lambda: resolve_vapid_keys(config))
        self._vapid_keys: VapidKeys | None = None
        self.renderer = renderer or RenderBackend()
        self._protect_ready = protect_ready
        self._camera_ids_fn = camera_ids or self._gateway_camera_ids
        self._clock = clock
        self._sleep = sleep
        self.poll_seconds = poll_seconds
        self.stage_retries = config.export.retries if stage_retries is None else stage_retries
        self.stage_backoff = list(
            config.export.retry_backoff_seconds if stage_backoff is None else stage_backoff
        )
        self.postpone_seconds = postpone_seconds
        self._export_sleep = export_sleep
        self._probe = probe
        self.data_dir = Path(config.paths.data_dir)

        self._stopping = False
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._postponed_logged: set[str] = set()

        # status
        self.current: tuple[str, str, datetime] | None = None  # visit id, stage, started
        self.stages_run = 0
        self.visits_ready = 0
        self.visits_failed = 0
        self.notifications = 0
        self.last_error: str | None = None
        self.last_ready_visit_id: str | None = None
        self.last_failed_visit_id: str | None = None

    # -- lifecycle ---------------------------------------------------------------------

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            source = self._conn_source
            assert not isinstance(source, sqlite3.Connection)
            self._conn = source()
        return self._conn

    @property
    def max_attempts(self) -> int:
        return max(1, self.stage_retries + 1)

    async def run(self) -> None:
        """Clean up work directories, then run due jobs until :meth:`stop`."""
        self._running = True
        self._task = asyncio.current_task()
        try:
            if not self._stopping:
                try:
                    self.cleanup_work_dirs()
                except Exception:
                    log.exception("cleaning up work directories failed")
            while not self._stopping:
                try:
                    await self.run_due()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.last_error = _describe(exc)
                    log.exception("job runner pass failed")
                if self.stopping:
                    break
                await self._idle()
        except asyncio.CancelledError:
            if not self._stopping:
                raise
        finally:
            self._running = False
            self._task = None
            self.current = None
            if self._owns_conn and self._conn is not None:
                self._conn.close()
                self._conn = None

    @property
    def stopping(self) -> bool:
        return self._stopping

    def stop(self) -> None:
        """Ask :meth:`run` to return; a running stage is cancelled (and stays resumable)."""
        self._stopping = True
        if self._task is not None:
            self._task.cancel()

    def wake(self) -> None:
        """Check for due jobs now instead of at the next poll."""
        self._wake.set()

    async def _idle(self) -> None:
        self._wake.clear()
        sleeper = asyncio.ensure_future(self._sleep(self.poll_seconds))
        waker = asyncio.ensure_future(self._wake.wait())
        try:
            await asyncio.wait({sleeper, waker}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for fut in (sleeper, waker):
                fut.cancel()
            await asyncio.gather(sleeper, waker, return_exceptions=True)

    # -- status ------------------------------------------------------------------------

    def status(self) -> dict[str, object]:
        """Fields for the worker's ``/healthz``."""
        counts: dict[str, int] = {stage.value: 0 for stage in JobStage}
        due = 0
        conn = self._conn  # only while running (or given); never opened just for this
        if conn is not None:
            try:
                for row in conn.execute("SELECT stage, COUNT(*) FROM jobs GROUP BY stage"):
                    counts[str(row[0])] = int(row[1])
                due = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM jobs WHERE next_attempt_at <= ?",
                        (to_iso_z(self._clock()),),
                    ).fetchone()[0]
                )
            except sqlite3.Error as exc:
                log.warning("could not count jobs", extra={"error": str(exc)})
        current = None
        if self.current is not None:
            visit_id, stage, started = self.current
            current = {"visit_id": visit_id, "stage": stage, "started_at": to_iso_z(started)}
        return {
            "running": self._running,
            "counts": counts,
            "total": sum(counts.values()),
            "due": due,
            "current": current,
            "stages_run": self.stages_run,
            "visits_ready": self.visits_ready,
            "visits_failed": self.visits_failed,
            "notifications": self.notifications,
            "last_ready_visit_id": self.last_ready_visit_id,
            "last_failed_visit_id": self.last_failed_visit_id,
            "last_error": self.last_error,
        }

    # -- paths -------------------------------------------------------------------------

    def final_dir(self, visit: Visit) -> Path:
        return self.data_dir / visit_rel_dir(visit.id, visit.start)

    def work_dir(self, visit: Visit) -> Path:
        final = self.final_dir(visit)
        return final.with_name(final.name + WORK_SUFFIX)

    def _visits_root(self) -> Path:
        return self.data_dir / "visits"

    def _remove_tree(self, path: Path) -> None:
        """``rmtree`` a directory, refusing anything outside ``data_dir/visits``."""
        root = self._visits_root().resolve()
        target = path.resolve()
        if target == root or root not in target.parents:
            raise RuntimeError(f"refusing to remove {path}: not under {root}")
        shutil.rmtree(target)

    def cleanup_work_dirs(self) -> list[Path]:
        """Remove every ``*.tmp`` work directory whose visit has no job. Returns them."""
        root = self._visits_root()
        removed: list[Path] = []
        if not root.is_dir():
            return removed
        for path in sorted(root.glob(f"*/*/*/*{WORK_SUFFIX}")):
            if not path.is_dir():
                continue
            visit_id = path.name[: -len(WORK_SUFFIX)]
            if get_job(self.conn, visit_id) is not None:
                continue
            try:
                self._remove_tree(path)
            except OSError as exc:
                log.warning(
                    "could not remove a stray work directory",
                    extra={"path": str(path), "error": str(exc)},
                )
                continue
            log.info("removed a stray work directory", extra={"path": str(path)})
            removed.append(path)
        return removed

    # -- the loop ----------------------------------------------------------------------

    async def run_due(self) -> int:
        """Process every job that is due now. Returns how many stages were attempted.

        A visit whose stage succeeds goes straight on to its next stage; each
        (visit, stage) is attempted at most once per call, so a failing stage
        waits for the next call even without a backoff.
        """
        seen: set[tuple[str, str]] = set()
        processed = 0
        while not self.stopping:
            due = [
                j
                for j in get_due_jobs(self.conn, self._clock())
                if (j.visit_id, j.stage) not in seen
            ]
            if not due:
                break
            job = due[0]
            seen.add((job.visit_id, job.stage))
            await self.process(job)
            processed += 1
        return processed

    async def process(self, job: Job) -> None:
        """Run one attempt of ``job``'s stage (or adopt, postpone or give up)."""
        conn = self.conn
        visit = get_visit(conn, job.visit_id)
        if visit is None:
            log.warning("job for a missing visit removed", extra={"visit_id": job.visit_id})
            delete_job(conn, job.visit_id)
            return
        try:
            stage = JobStage(job.stage)
        except ValueError:
            await self._give_up(visit, job, f"unknown job stage {job.stage!r}")
            return

        if stage in (JobStage.EXPORT, JobStage.RENDER) and self._adopt_final_dir(visit):
            return
        if stage is JobStage.EXPORT and not self._export_possible(visit, job):
            return
        if job.attempts >= self.max_attempts:
            error = job.last_error or (
                f"the worker stopped during the {stage.value} stage {job.attempts} times"
            )
            await self._give_up(visit, job, error)
            return

        now = self._clock()
        attempts = job.attempts + 1
        claimed = Job(
            visit_id=job.visit_id,
            stage=stage.value,
            attempts=attempts,
            next_attempt_at=now + timedelta(seconds=self._backoff(attempts)),
            last_error=job.last_error,
        )
        update_job(conn, claimed)
        self.current = (visit.id, stage.value, now)
        log.info(
            "job stage started",
            extra={"visit_id": visit.id, "stage": stage.value, "attempt": attempts},
        )
        try:
            if stage is JobStage.EXPORT:
                await self._export(visit)
            elif stage is JobStage.RENDER:
                await self._render(visit)
            else:
                await self._notify(visit)
        except asyncio.CancelledError:
            # A graceful stop: give the attempt back so the job resumes at once.
            with contextlib.suppress(sqlite3.Error):
                update_job(conn, job)
            log.info(
                "job stage interrupted; it resumes on the next start",
                extra={"visit_id": visit.id, "stage": stage.value},
            )
            raise
        except Exception as exc:
            error = _describe(exc)
            self.last_error = f"{visit.id} {stage.value}: {error}"
            if attempts >= self.max_attempts:
                log.error(
                    "job stage failed; no attempts left",
                    extra={
                        "visit_id": visit.id,
                        "stage": stage.value,
                        "attempt": attempts,
                        "error": error,
                    },
                )
                await self._give_up(visit, claimed, error)
            else:
                retry_at = self._clock() + timedelta(seconds=self._backoff(attempts))
                update_job(
                    conn,
                    Job(visit.id, stage.value, attempts, retry_at, error),
                )
                log.warning(
                    "job stage failed; will retry",
                    extra={
                        "visit_id": visit.id,
                        "stage": stage.value,
                        "attempt": attempts,
                        "retry_at": to_iso_z(retry_at),
                        "error": error,
                    },
                )
        else:
            self.stages_run += 1
        finally:
            self.current = None

    def _backoff(self, attempts: int) -> float:
        """Wait after failed attempt number ``attempts`` (1-based)."""
        if not self.stage_backoff:
            return 0.0
        return float(self.stage_backoff[min(attempts, len(self.stage_backoff)) - 1])

    # -- protect -------------------------------------------------------------------------

    def _gateway_camera_ids(self) -> Mapping[str, str] | None:
        try:
            cmap = getattr(self.gateway, "camera_map", None)
        except Exception:
            return None  # the real gateway raises until it has connected
        key_to_id = getattr(cmap, "key_to_id", None)
        return key_to_id if isinstance(key_to_id, Mapping) else None

    def _export_possible(self, visit: Visit, job: Job) -> bool:
        if self._protect_ready() and self._camera_ids_fn() is not None:
            self._postponed_logged.discard(visit.id)
            return True
        retry_at = self._clock() + timedelta(seconds=self.postpone_seconds)
        update_job(
            self.conn,
            Job(job.visit_id, job.stage, job.attempts, retry_at, job.last_error),
        )
        if visit.id not in self._postponed_logged:
            self._postponed_logged.add(visit.id)
            log.info(
                "export postponed: Protect is not reachable yet",
                extra={"visit_id": visit.id},
            )
        return False

    # -- export --------------------------------------------------------------------------

    async def _export(self, visit: Visit) -> None:
        work = self.work_dir(visit)
        set_visit_state(self.conn, visit.id, VisitState.EXPORTING)
        work.mkdir(parents=True, exist_ok=True)
        camera_ids = self._camera_ids_fn()
        if camera_ids is None:
            raise StageError("Protect camera ids are not known yet")
        outcome = await export_visit_clips(
            visit,
            self.config,
            self.gateway,
            work / CLIPS_DIRNAME,
            camera_ids=camera_ids,
            sleep=self._export_sleep,
            probe=self._probe,
        )
        record = apply_export_outcome(VisitRecord(visit=visit), outcome, self.config)
        self._write_export_record(work, record)
        if outcome.all_failed:
            raise StageError(outcome.error or "every clip export failed")
        now = self._clock()
        with transaction(self.conn):
            set_visit_state(self.conn, visit.id, VisitState.RENDERING, now=now)
            update_job(self.conn, Job(visit.id, JobStage.RENDER.value, 0, now, None))
        log.info(
            "visit exported",
            extra={
                "visit_id": visit.id,
                "cameras": [c.camera_key for c in outcome.succeeded],
                "failed_cameras": [c.camera_key for c in outcome.failed],
            },
        )

    def _write_export_record(self, work: Path, record: VisitRecord) -> None:
        target = work / EXPORT_RECORD
        tmp = target.with_name(target.name + ".part")
        tmp.write_text(record.model_dump_json(), encoding="utf-8")
        os.replace(tmp, target)

    def _read_export_record(self, work: Path) -> VisitRecord | None:
        path = work / EXPORT_RECORD
        try:
            return VisitRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValidationError, ValueError) as exc:
            log.warning(
                "unreadable export record ignored", extra={"path": str(path), "error": str(exc)}
            )
            return None

    def _back_to_export(self, visit: Visit, reason: str) -> None:
        log.warning("exporting the visit again", extra={"visit_id": visit.id, "reason": reason})
        now = self._clock()
        with transaction(self.conn):
            set_visit_state(self.conn, visit.id, VisitState.EXPORTING, now=now)
            update_job(self.conn, Job(visit.id, JobStage.EXPORT.value, 0, now, None))

    # -- render --------------------------------------------------------------------------

    def _camera_config(self, key: str, name: str) -> CameraConfig:
        try:
            return self.config.camera(key)
        except KeyError:
            # A camera removed from the config since the export: still render it.
            orders = [c.order for c in self.config.cameras]
            return CameraConfig(key=key, name=name, protect_name=name, order=max(orders) + 1)

    async def _render(self, visit: Visit) -> None:
        work = self.work_dir(visit)
        record = self._read_export_record(work)
        if record is None or record.window is None:
            self._back_to_export(visit, "the export record is missing")
            return
        window = record.window
        inputs: list[ClipInput] = []
        for cam in record.cameras:
            if cam.clip is None:
                continue
            path = work / cam.clip
            if not path.is_file():
                self._back_to_export(visit, f"clip {cam.clip} is missing")
                return
            inputs.append(
                ClipInput(
                    camera=self._camera_config(cam.key, cam.name),
                    path=path,
                    start=cam.clip_start or window.start,
                )
            )
        if not inputs:
            self._back_to_export(visit, "the export record lists no clips")
            return

        set_visit_state(self.conn, visit.id, VisitState.RENDERING)
        keys = {i.camera.key for i in inputs}
        detections = [d for d in visit.detections if d.camera_key in keys]
        shots = plan_sequence(detections, window, PlannerParams.from_config(self.config))
        grid, sequence, poster = work / GRID_FILE, work / SEQUENCE_FILE, work / POSTER_FILE

        await self.renderer.grid(inputs, window, self.config, grid, visit.plates)
        if shots:
            await self.renderer.sequence(shots, inputs, self.config, sequence)
        else:
            log.warning("sequence plan is empty; no sequence video", extra={"visit_id": visit.id})
            sequence.unlink(missing_ok=True)
        await self.renderer.poster(grid, poster_offset(detections, window), poster)

        now = self._clock()
        ready = visit.model_copy(update={"state": VisitState.READY, "error": None})
        final_record = record.model_copy(
            update={
                "visit": ready,
                "outputs": VisitOutputs(
                    grid=GRID_FILE,
                    sequence=SEQUENCE_FILE if shots else None,
                    poster=POSTER_FILE,
                ),
                "sequence_plan": shots_to_plan(shots),
                "rendered_at": now,
                "app_version": __version__,
            }
        )
        final = self._publish(visit, work, final_record)
        rel = final.relative_to(self.data_dir).as_posix()
        with transaction(self.conn):
            upsert_visit(self.conn, ready, rel, now=now)
            update_job(self.conn, Job(visit.id, JobStage.NOTIFY.value, 0, now, None))
        self.visits_ready += 1
        self.last_ready_visit_id = visit.id
        log.info(
            "visit ready",
            extra={
                "visit_id": visit.id,
                "dir": rel,
                "cameras": sorted(keys),
                "shots": len(shots),
            },
        )

    # -- the final directory -------------------------------------------------------------

    def _clean_work_files(self, work: Path) -> None:
        """Remove leftovers of interrupted writes: dot-temp files and ``.part`` clips."""
        for path in work.iterdir():
            if path.is_file() and path.name.startswith(".") and path.name != EXPORT_RECORD:
                path.unlink(missing_ok=True)
        clips = work / CLIPS_DIRNAME
        if clips.is_dir():
            for path in clips.glob("*.part"):
                path.unlink(missing_ok=True)

    def _publish(self, visit: Visit, work: Path, record: VisitRecord) -> Path:
        """Write ``visit.json`` into ``work`` and rename it to the final directory."""
        final = self.final_dir(visit)
        self._clean_work_files(work)
        write_visit_json(work, record)
        if final.exists():
            raise StageError(f"cannot publish the visit: {final} already exists")
        os.rename(work, final)
        (final / EXPORT_RECORD).unlink(missing_ok=True)
        return final

    def _adopt_final_dir(self, visit: Visit) -> bool:
        """Bring the row up to date from an already published directory, if there is one."""
        final = self.final_dir(visit)
        if not (final / VISIT_JSON).is_file():
            return False
        try:
            record = read_visit_json(final)
        except VisitFileError as exc:
            log.error(
                "the visit's directory has an unreadable visit.json",
                extra={"visit_id": visit.id, "error": str(exc)},
            )
            return False
        if record.visit.id != visit.id or record.visit.state not in (
            VisitState.READY,
            VisitState.FAILED,
        ):
            return False
        work = self.work_dir(visit)
        if work.exists():
            self._remove_tree(work)
        (final / EXPORT_RECORD).unlink(missing_ok=True)
        rel = final.relative_to(self.data_dir).as_posix()
        state = record.visit.state
        updated = visit.model_copy(update={"state": state, "error": record.visit.error})
        now = self._clock()
        with transaction(self.conn):
            upsert_visit(self.conn, updated, rel, now=now)
            if state is VisitState.READY:
                update_job(self.conn, Job(visit.id, JobStage.NOTIFY.value, 0, now, None))
            else:
                delete_job(self.conn, visit.id)
        log.info(
            "adopted an already published visit directory",
            extra={"visit_id": visit.id, "state": state.value, "dir": rel},
        )
        return True

    # -- failure -------------------------------------------------------------------------

    async def _give_up(self, visit: Visit, job: Job, error: str) -> None:
        if job.stage == JobStage.NOTIFY.value:
            delete_job(self.conn, visit.id)
            log.warning(
                "visit notification given up; the visit stays ready",
                extra={"visit_id": visit.id, "error": error},
            )
            return
        self._fail_visit(visit, error)

    def _fail_visit(self, visit: Visit, error: str) -> None:
        failed = visit.model_copy(update={"state": VisitState.FAILED, "error": error})
        work = self.work_dir(visit)
        rel: str | None = None
        try:
            record = self._read_export_record(work) if work.is_dir() else None
            record = (record or VisitRecord(visit=visit)).model_copy(update={"visit": failed})
            outputs = {
                name: (name if (work / name).is_file() else None)
                for name in (GRID_FILE, SEQUENCE_FILE, POSTER_FILE)
            }
            if any(outputs.values()):
                record = record.model_copy(
                    update={
                        "outputs": VisitOutputs(
                            grid=outputs[GRID_FILE],
                            sequence=outputs[SEQUENCE_FILE],
                            poster=outputs[POSTER_FILE],
                        )
                    }
                )
            else:
                record = record.model_copy(update={"outputs": None})
            work.mkdir(parents=True, exist_ok=True)
            final = self._publish(visit, work, record)
            rel = final.relative_to(self.data_dir).as_posix()
        except Exception as exc:
            log.error(
                "could not write the failed visit's directory",
                extra={"visit_id": visit.id, "error": _describe(exc)},
            )
        with transaction(self.conn):
            upsert_visit(self.conn, failed, rel, now=self._clock())
            delete_job(self.conn, visit.id)
        self.visits_failed += 1
        self.last_failed_visit_id = visit.id
        log.error("visit failed", extra={"visit_id": visit.id, "dir": rel, "error": error})

    # -- notify --------------------------------------------------------------------------

    async def _push_notify(self, conn: sqlite3.Connection, visit: Visit) -> object:
        if self._vapid_keys is None:
            self._vapid_keys = self._vapid_keys_fn()
        return await send_visit_notification(
            conn, visit, self.config, self._vapid_keys, sender=self._push_sender
        )

    async def _notify(self, visit: Visit) -> None:
        if visit.state is not VisitState.READY:
            log.warning(
                "notify job for a visit that is not ready removed",
                extra={"visit_id": visit.id, "state": visit.state.value},
            )
            delete_job(self.conn, visit.id)
            return
        await self._notifier(self.conn, visit)
        delete_job(self.conn, visit.id)
        self.notifications += 1
