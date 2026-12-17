"""Keeps the worker connected to Protect (chunk C7).

:class:`ProtectLink` calls ``gateway.connect()`` until it succeeds, retrying
forever with backoff (1, 2, 5, 10, 30, 60 s, then every 60 s), so the worker
starts and keeps serving webhooks while the UNVR is unreachable. Once
connected it re-reads ``gateway.list_cameras()`` every ``check_seconds``
(300 s) and feeds the result to the webhook's
:class:`~protect_visits.worker.webhook.CameraDirectory` (``directory.update``),
so the webhook resolves devices as soon as Protect is reachable and follows
camera renames. A failed check marks Protect unreachable and is retried with
the same backoff.

A configured camera that Protect does not have
(:class:`~protect_visits.protect.cameras.CameraMappingError`, whose message lists
Protect's camera names) is logged as an error and retried like any other
failure: the worker keeps running and ``/healthz`` shows the error.

:meth:`ProtectLink.ready` is what the job runner checks before exporting.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime

from ..gateway import ProtectGateway
from ..timeutil import to_iso_z, utc_now
from .webhook import CameraDirectory

__all__ = ["DEFAULT_BACKOFF", "ProtectLink"]

log = logging.getLogger(__name__)

DEFAULT_BACKOFF: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0, 60.0)


class ProtectLink:
    """Connects to Protect and keeps the camera directory current (see the module docstring)."""

    def __init__(
        self,
        gateway: ProtectGateway,
        directory: CameraDirectory,
        *,
        clock: Callable[[], datetime] = utc_now,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        backoff: Sequence[float] = DEFAULT_BACKOFF,
        check_seconds: float = 300.0,
    ) -> None:
        self.gateway = gateway
        self.directory = directory
        self._clock = clock
        self._sleep = sleep
        self.backoff = list(backoff) or [60.0]
        self.check_seconds = check_seconds
        self._stopping = False
        self._task: asyncio.Task[None] | None = None

        self.connected = False  # connect() has succeeded
        self.ok = False  # the last connect or check succeeded
        self.connected_at: datetime | None = None
        self.last_ok_at: datetime | None = None
        self.last_error: str | None = None
        self.last_error_at: datetime | None = None
        self.failures = 0  # consecutive
        self.missing_cameras: list[str] = []

    def ready(self) -> bool:
        """True when connected and the last check succeeded."""
        return self.connected and self.ok

    async def step(self) -> float:
        """One connect or check. Returns the seconds to wait before the next one."""
        try:
            if not self.connected:
                await self.gateway.connect()
                self.connected = True
                self.connected_at = self._clock()
                log.info("connected to Protect")
            cameras = await self.gateway.list_cameras()
            missing = self.directory.update(cameras)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ok = False
            self.failures += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.last_error_at = self._clock()
            delay = self.backoff[min(self.failures, len(self.backoff)) - 1]
            action = "connecting to Protect" if not self.connected else "checking Protect"
            log.error(
                f"{action} failed; retrying",
                extra={"error": self.last_error, "attempt": self.failures, "retry_in": delay},
            )
            return delay
        if missing != self.missing_cameras and missing:
            log.warning("configured cameras not listed by Protect", extra={"cameras": missing})
        self.missing_cameras = missing
        if not self.ok and self.failures:
            log.info("Protect reachable again", extra={"after_failures": self.failures})
        self.ok = True
        self.failures = 0
        self.last_ok_at = self._clock()
        return self.check_seconds

    async def run(self) -> None:
        """Connect and check until :meth:`stop`."""
        self._task = asyncio.current_task()
        try:
            while not self._stopping:
                delay = await self.step()
                if self.stopping:
                    break
                await self._sleep(delay)
        except asyncio.CancelledError:
            if not self._stopping:
                raise
        finally:
            self._task = None

    @property
    def stopping(self) -> bool:
        return self._stopping

    def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()

    def status(self) -> dict[str, object]:
        return {
            "connected": self.connected,
            "ok": self.ok,
            "connected_at": to_iso_z(self.connected_at) if self.connected_at else None,
            "last_ok_at": to_iso_z(self.last_ok_at) if self.last_ok_at else None,
            "last_error": self.last_error,
            "last_error_at": to_iso_z(self.last_error_at) if self.last_error_at else None,
            "consecutive_failures": self.failures,
            "missing_cameras": list(self.missing_cameras),
        }
