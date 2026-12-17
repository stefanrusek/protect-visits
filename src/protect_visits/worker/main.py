"""The worker process (chunk C7): ``protect-visits worker`` runs :func:`run`.

:class:`Worker` wires the parts together on one asyncio event loop:

- the webhook server (C2, ``uvicorn`` on ``webhook.listen``, port 8080) whose
  signals go into an ``asyncio.Queue``;
- the visit runner (C3, :class:`~protect_visits.worker.runner.VisitRunner`)
  that turns signals into closed visits with an ``export`` job;
- the job runner (:class:`~protect_visits.worker.jobs.JobRunner`) that drives
  ``export`` -> ``render`` -> ``notify``;
- the Protect link (:class:`~protect_visits.worker.protect_link.ProtectLink`)
  that connects with backoff forever and keeps the webhook's
  :class:`~protect_visits.worker.webhook.CameraDirectory` current.

The visit runner and the job runner each have their own SQLite connection
(opened with :func:`protect_visits.db.open_db`, used only on the loop's thread).

``GET /healthz`` (port 8080) returns C2's fields (``status``, ``version``,
``webhook`` counters with ``last_at``) plus:

- ``protect_connected`` / ``protect``: the link's state; ``protect.ok`` is false
  while the last connect, check or reconcile failed;
- ``last_webhook_at``, ``last_reconcile_at``, ``queue_depth`` (signals waiting);
- ``jobs``: counts per stage, due count, the stage running now, totals;
- ``runner``: the visit runner's status (open visit, counters);
- ``fake_protect`` and, in fake mode only, ``fake`` (see :mod:`.fake`).

``status`` is ``ok``, or ``degraded`` while Protect is unreachable; the answer
is ``200`` either way, since the worker keeps accepting webhooks.

``POST /admin/replay/<secret>`` (C12, used by ``protect-visits replay``) runs
:meth:`~protect_visits.worker.runner.VisitRunner.replay` on the worker's loop
(see :meth:`Worker.replay`); the usual tick, export, render and push steps then
finish the replayed visits.

Shutdown: SIGTERM or SIGINT (``docker stop``) stops the webhook server first
(no new webhooks), then the visit runner and the job runner. A running stage
is cancelled: ffmpeg subprocesses are killed and waited for, the job keeps its
stage and gets its attempt back, so it resumes at once on the next start. If
any part stops on its own (for example the port cannot be bound), the others
are stopped too and :func:`run` returns ``1`` so Docker restarts the container.

Fake mode (``PV_FAKE_PROTECT=1``, test only): :mod:`.fake` explains it and the
smoke-test recipe.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sqlite3
import sys
from collections.abc import Callable, Generator, Mapping
from datetime import datetime
from typing import Any

import uvicorn
from fastapi import FastAPI

from ..config import Config, ConfigError
from ..db import open_db
from ..gateway import ProtectGateway
from ..models import DetectionSignal
from ..push import DEFAULT_SENDER, PushSender
from ..replay import BUSY_DETAIL, ReplayRequest, replay_answer
from ..timeutil import utc_now
from .jobs import JobRunner, Notifier, RenderBackend
from .protect_link import DEFAULT_BACKOFF, ProtectLink
from .runner import ReplayBusyError, VisitRunner
from .webhook import (
    CameraDirectory,
    ReplayRefusedError,
    WebhookStats,
    create_webhook_app,
    create_webhook_server,
)

__all__ = ["QUEUE_SIZE", "Worker", "build_gateway", "run"]

log = logging.getLogger(__name__)

QUEUE_SIZE = 10_000
"""Signals waiting for the visit runner; beyond this the webhook answers 503."""


class _Server(uvicorn.Server):
    """A ``uvicorn.Server`` that leaves signal handling to the worker."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield


class Worker:
    """All the worker's parts (see the module docstring).

    Args:
        config: the app config.
        gateway: the Protect gateway (real or fake).
        fake_info: the ``fake`` section for ``/healthz`` (fake mode only).
        push_sender, notifier, renderer: passed to the job runner.
        clock: current UTC time for every part.
        serve_http: run the uvicorn server (tests may drive :attr:`app` in-process).
        host, port: override ``webhook.listen``.
        tick_seconds: the visit runner's tick.
        job_poll_seconds: how often the job runner looks for due jobs.
        connect_backoff, protect_check_seconds: the Protect link's timing.
        runner_options, job_options: more keyword arguments for the runners.
    """

    def __init__(
        self,
        config: Config,
        gateway: ProtectGateway,
        *,
        fake_info: Mapping[str, object] | None = None,
        push_sender: PushSender = DEFAULT_SENDER,
        notifier: Notifier | None = None,
        renderer: RenderBackend | None = None,
        clock: Callable[[], datetime] = utc_now,
        serve_http: bool = True,
        host: str | None = None,
        port: int | None = None,
        tick_seconds: float = 1.0,
        job_poll_seconds: float = 1.0,
        connect_backoff: tuple[float, ...] = DEFAULT_BACKOFF,
        protect_check_seconds: float = 300.0,
        runner_options: Mapping[str, Any] | None = None,
        job_options: Mapping[str, Any] | None = None,
    ) -> None:
        self.config = config
        self.gateway = gateway
        self.fake_info = dict(fake_info) if fake_info is not None else None
        self._clock = clock
        self.queue: asyncio.Queue[DetectionSignal] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self.directory = CameraDirectory(config)
        self.link = ProtectLink(
            gateway,
            self.directory,
            clock=clock,
            backoff=connect_backoff,
            check_seconds=protect_check_seconds,
        )
        self._runner_conn: sqlite3.Connection | None = None
        self._jobs_conn: sqlite3.Connection | None = None
        self.runner = VisitRunner(
            config,
            gateway,
            self._open_runner_conn,
            self.queue,
            clock=clock,
            tick_seconds=tick_seconds,
            **dict(runner_options or {}),
        )
        self.jobs = JobRunner(
            config,
            gateway,
            self._open_jobs_conn,
            push_sender=push_sender,
            notifier=notifier,
            renderer=renderer,
            protect_ready=self.link.ready,
            clock=clock,
            poll_seconds=job_poll_seconds,
            **dict(job_options or {}),
        )
        self.app: FastAPI = create_webhook_app(
            config,
            self.queue.put_nowait,
            camera_resolver=self.directory,
            health=self.health,
            clock=clock,
            replay=self.replay,
        )
        self.server: uvicorn.Server | None = None
        if serve_http:
            base = create_webhook_server(self.app, config, host=host, port=port)
            self.server = _Server(base.config)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._stop = asyncio.Event()
        self._stop_reason: str | None = None
        self._started = False

    # -- database --------------------------------------------------------------------

    def _open_runner_conn(self) -> sqlite3.Connection:
        return open_db(self.config.paths.state_db)

    def _open_jobs_conn(self) -> sqlite3.Connection:
        return open_db(self.config.paths.state_db)

    # -- health ----------------------------------------------------------------------

    @property
    def webhook_stats(self) -> WebhookStats:
        stats = self.app.state.webhook_stats
        assert isinstance(stats, WebhookStats)
        return stats

    def health(self) -> dict[str, object]:
        """Extra ``/healthz`` fields (merged into C2's answer)."""
        runner = self.runner.status()
        link = self.link.status()
        reconcile_ok = runner.get("last_reconcile_ok")
        protect_ok = self.link.ready() and reconcile_ok is not False
        protect = {**link, "ok": protect_ok, "reconcile_ok": reconcile_ok}
        stats = self.webhook_stats
        data: dict[str, object] = {
            "status": "ok" if protect_ok else "degraded",
            "fake_protect": self.fake_info is not None,
            "protect_connected": self.link.connected,
            "protect": protect,
            "last_webhook_at": stats.as_json()["last_at"],
            "last_reconcile_at": runner.get("last_reconcile_at"),
            "queue_depth": self.queue.qsize(),
            "jobs": self.jobs.status(),
            "runner": runner,
        }
        if self.fake_info is not None:
            data["fake"] = self.fake_info
        return data

    # -- replay (C12) ------------------------------------------------------------------

    async def replay(self, request: ReplayRequest) -> dict[str, object]:
        """The ``/admin/replay`` handler: replay a past window through the visit runner."""
        try:
            result = await self.runner.replay(
                request.start, request.end, request.cameras, dry_run=request.dry_run
            )
        except ReplayBusyError as exc:
            raise ReplayRefusedError(409, BUSY_DETAIL) from exc
        except ValueError as exc:
            raise ReplayRefusedError(400, str(exc)) from exc
        except Exception as exc:
            log.warning("replay: Protect request failed", extra={"error": str(exc)})
            raise ReplayRefusedError(502, f"Could not list Protect's events: {exc}") from exc
        return replay_answer(
            result.detections,
            result.skipped,
            dry_run=result.dry_run,
            tz=self.config.render.tz,
        )

    # -- lifecycle -------------------------------------------------------------------

    def request_stop(self, reason: str = "requested") -> None:
        """Begin a graceful shutdown (safe to call more than once, e.g. from a signal)."""
        if not self._stop.is_set():
            self._stop_reason = reason
            log.info("worker stopping", extra={"reason": reason})
            self._stop.set()

    async def start(self) -> None:
        """Start every part as a task. Returns at once."""
        if self._started:
            return
        self._started = True
        if self.fake_info is not None:
            log.warning(
                "FAKE PROTECT MODE (PV_FAKE_PROTECT=1): no UNVR is contacted, all footage "
                "is synthetic. This is for the CI smoke test only; never use it in production."
            )
        self._tasks = {
            "protect-link": asyncio.create_task(self.link.run(), name="protect-link"),
            "visit-runner": asyncio.create_task(self.runner.run(), name="visit-runner"),
            "job-runner": asyncio.create_task(self.jobs.run(), name="job-runner"),
        }
        if self.server is not None:
            self._tasks["webhook-server"] = asyncio.create_task(
                self._serve(self.server), name="webhook-server"
            )
        log.info(
            "worker started",
            extra={
                "listen": self.config.webhook.listen if self.server is not None else None,
                "data_dir": str(self.config.paths.data_dir),
            },
        )

    async def _serve(self, server: uvicorn.Server) -> None:
        try:
            await server.serve()
        except SystemExit as exc:  # uvicorn exits when it cannot start (port in use, ...)
            raise RuntimeError(f"webhook server could not start (exit {exc.code})") from None

    async def wait(self) -> int:
        """Wait for :meth:`request_stop` or for a part to end; then shut down.

        Returns ``0`` after a requested stop, ``1`` if a part ended on its own.
        """
        stopper = asyncio.create_task(self._stop.wait(), name="worker-stop")
        try:
            done, _ = await asyncio.wait(
                {stopper, *self._tasks.values()}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            stopper.cancel()
        code = 0
        if not self._stop.is_set():
            code = 1
            for name, task in self._tasks.items():
                if task in done:
                    exc = None if task.cancelled() else task.exception()
                    log.error(
                        "worker part stopped unexpectedly; shutting down",
                        extra={"part": name, "error": repr(exc) if exc else None},
                    )
            self.request_stop("a part stopped unexpectedly")
        await self.shutdown()
        return code

    async def shutdown(self) -> None:
        """Stop accepting webhooks, then stop the runners and close everything."""
        self._stop.set()
        server_task = self._tasks.get("webhook-server")
        if self.server is not None and server_task is not None:
            self.server.should_exit = True
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(server_task), timeout=10)
        self.runner.stop()
        self.jobs.stop()
        self.link.stop()
        tasks = [t for name, t in self._tasks.items() if name != "webhook-server"]
        if server_task is not None and not server_task.done():
            server_task.cancel()
            tasks.append(server_task)
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                log.error("worker part failed while stopping", extra={"error": repr(result)})
        close = getattr(self.gateway, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                result = close()
                if asyncio.iscoroutine(result):
                    await result
        log.info("worker stopped", extra={"reason": self._stop_reason})

    async def run(self) -> int:
        """:meth:`start` then :meth:`wait`."""
        await self.start()
        return await self.wait()


def build_gateway(
    config: Config, env: Mapping[str, str]
) -> tuple[ProtectGateway, dict[str, object] | None]:
    """The gateway to use and, in fake mode, the ``fake`` health section."""
    from .fake import build_fake_setup, fake_mode_enabled

    if fake_mode_enabled(env):
        setup = build_fake_setup(config, env)
        return setup.gateway, setup.info()
    from ..protect.gateway import UiprotectGateway

    return UiprotectGateway(config), None


async def _main(config: Config, env: Mapping[str, str]) -> int:
    gateway, fake_info = build_gateway(config, env)
    worker = Worker(config, gateway, fake_info=fake_info)
    loop = asyncio.get_running_loop()
    handled: list[int] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, worker.request_stop, signal.Signals(sig).name)
            handled.append(sig)
        except (NotImplementedError, RuntimeError):  # pragma: no cover - not on Linux
            pass
    try:
        return await worker.run()
    finally:
        for handled_sig in handled:
            loop.remove_signal_handler(handled_sig)


def run(config: Config) -> int:
    """Run the worker until SIGTERM/SIGINT. Returns the process exit code."""
    try:
        return asyncio.run(_main(config, os.environ))
    except ConfigError as exc:
        print(f"protect-visits: {exc}", file=sys.stderr)
        return 1
