"""The visit runner (chunk C3): drives the :class:`~protect_visits.grouper.Grouper`.

It consumes :class:`~protect_visits.models.DetectionSignal`\\ s from an
``asyncio.Queue`` (filled by the webhook receiver, C2), resolves each with the
Protect gateway, polls ongoing detections, reconciles against Protect's event
list, and persists closed visits for the job runner (C4/C7).

Public API (wired by C7)::

    runner = VisitRunner(config, gateway, conn_or_factory, queue)
    task = asyncio.create_task(runner.run())   # restores state, then loops
    ...
    runner.status()                            # dict for /healthz
    runner.stop(); await task                  # returns once stopped

Behaviour:

- **Signals.** Each signal is resolved in its own task: ``gateway.get_event``
  with up to ``get_event_attempts`` (3) attempts, ``get_event_retry_seconds``
  (1 s) apart, because Protect may not have stored the event yet. A signal
  without an event id is resolved by listing that camera's events within
  ``±signal_window_seconds`` (10 s) of ``received_at`` and taking the newest
  (spec C3 rule 8), with the same retries; if none is found it is dropped with
  a warning. Signals for event ids already stored in the ``detections`` table
  are ignored.
- **Polling.** Every ``visits.event_poll_seconds`` each detection of the open
  visit that has no end yet is read again.
- **Reconciling.** Every ``visits.reconcile_seconds`` (and once at startup)
  ``list_events`` over the last ``visits.reconcile_lookback_minutes`` for the
  in-scope cameras; events the grouper does not know and the catalog does not
  hold are fed to the grouper in start order. In addition, right before a visit
  would close at its normal deadline, one extra ``list_events`` from the visit's
  start is made, so a visit is never closed while Protect holds an unseen
  detection that would have extended it (this keeps grouping correct when no
  webhook is configured at all).
- **Closing.** Every ``tick_seconds`` (1 s) the grouper is ticked. For each
  closed visit the plate reads of every detection are fetched (3 attempts per
  event; a failure leaves that event without plates and is logged), then in one
  transaction the visit is stored as ``closed``, a job row is created at stage
  ``export`` with ``next_attempt_at = closed_at + export.settle_seconds``, and
  the grouper state is saved without that visit.
- **Replay** (C12). :meth:`VisitRunner.replay` lists Protect's events in a past
  window and feeds the fresh ones (not known to the grouper, not in the
  catalog) in start order, like the reconciler, via :meth:`Grouper.feed_past`.
  It raises :class:`ReplayBusyError` while a visit is open. Their event ids
  are remembered (in the saved state) until their visit is stored, which then
  gets ``replayed=True``. The extra pre-close ``list_events`` is skipped for a
  visit that holds replayed detections (the replay already listed the window,
  and the visit's start may be days ago); the next tick closes it.
- **State.** After every change the grouper's :meth:`~Grouper.snapshot`, plus
  the list of visits that have closed but are not stored yet and the replayed
  event ids, is saved as JSON
  in ``grouper_state`` under :data:`STATE_KEY`. On startup it is restored, any
  closed-but-unstored visits are stored, and open detections are polled at once.
  An unreadable state is logged and replaced by a fresh one.

Database use: the runner uses one ``sqlite3`` connection, only from the event
loop's thread, and never awaits inside a transaction. Pass a connection opened
with :func:`protect_visits.db.open_db` that no other task uses concurrently, or
a factory (called once in :meth:`VisitRunner.run`, closed when it returns).

Clock and sleeps are injectable (``clock=``, ``sleep=``) so tests run in
simulated time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ..config import Config
from ..db import (
    Job,
    JobStage,
    get_grouper_state,
    set_grouper_state,
    transaction,
    upsert_job,
    upsert_visit,
)
from ..gateway import ProtectGateway
from ..grouper import Grouper, GrouperSnapshotError
from ..models import Detection, DetectionSignal, PlateRead, Visit, VisitState
from ..protect.cameras import CameraMap, map_cameras
from ..timeutil import to_iso_z, utc_now

__all__ = ["STATE_KEY", "STATE_VERSION", "ReplayBusyError", "ReplayResult", "VisitRunner"]

log = logging.getLogger(__name__)

STATE_KEY = "grouper"
STATE_VERSION = 1


class ReplayBusyError(Exception):
    """A replay was asked for while a visit is open (C12)."""


@dataclass(frozen=True, slots=True)
class ReplayResult:
    """What :meth:`VisitRunner.replay` fed (or, with ``dry_run``, would feed)."""

    detections: list[Detection]  # fresh detections, in start order
    skipped: int  # listed but already known to the grouper or stored in the catalog
    dry_run: bool


Clock = Callable[[], datetime]
Sleep = Callable[[float], Awaitable[None]]
ConnSource = sqlite3.Connection | Callable[[], sqlite3.Connection]


class VisitRunner:
    """Runs the grouper against Protect and the catalog (see the module docstring).

    Args:
        config: the app config.
        gateway: the Protect gateway (``connect`` is the caller's job; until it
            succeeds, calls fail and are retried on the next poll or reconcile).
        conn: a catalog connection, or a factory that opens one.
        queue: where the webhook receiver puts signals.
        clock: current UTC time (default :func:`~protect_visits.timeutil.utc_now`).
        sleep: ``asyncio.sleep`` or a test double.
        camera_map: in-scope cameras with their Protect ids. Default: the
            gateway's ``camera_map`` attribute if it has a usable one, else
            built from ``gateway.list_cameras()`` on first use.
        grouper: a grouper to use (default: a new one for ``config``).
        tick_seconds: how often the grouper is ticked.
        get_event_attempts, get_event_retry_seconds: signal resolution retries
            (also used for plate reads).
        signal_window_seconds: the ± window for signals without an event id.
    """

    def __init__(
        self,
        config: Config,
        gateway: ProtectGateway,
        conn: ConnSource,
        queue: asyncio.Queue[DetectionSignal],
        *,
        clock: Clock = utc_now,
        sleep: Sleep = asyncio.sleep,
        camera_map: CameraMap | None = None,
        grouper: Grouper | None = None,
        tick_seconds: float = 1.0,
        get_event_attempts: int = 3,
        get_event_retry_seconds: float = 1.0,
        signal_window_seconds: float = 10.0,
    ) -> None:
        self.config = config
        self.gateway = gateway
        self.queue = queue
        self.grouper = grouper if grouper is not None else Grouper(config)
        self._initial_snapshot = self.grouper.snapshot()
        self._conn_source = conn
        self._conn: sqlite3.Connection | None = (
            conn if isinstance(conn, sqlite3.Connection) else None
        )
        self._clock = clock
        self._sleep = sleep
        self._camera_map = camera_map
        self.tick_seconds = tick_seconds
        self.get_event_attempts = max(1, get_event_attempts)
        self.get_event_retry_seconds = get_event_retry_seconds
        self.signal_window = timedelta(seconds=signal_window_seconds)

        self._closing: list[Visit] = []  # closed by the grouper, not stored yet
        self._replayed: set[str] = set()  # replayed event ids whose visit is not stored yet
        self._persisted_state: str | None = None
        self._resolving: set[asyncio.Task[None]] = set()
        self._tasks: list[asyncio.Task[None]] = []
        self._stopping = False
        self._started = False
        self._running = False
        self._preclose_checked: tuple[str, datetime] | None = None

        # status
        self.last_reconcile_at: datetime | None = None
        self.last_reconcile_ok: bool | None = None
        self.last_reconcile_error: str | None = None
        self.last_signal_at: datetime | None = None
        self.last_closed_visit_id: str | None = None
        self.visits_closed = 0
        self.signals_handled = 0
        self.signals_dropped = 0
        self.last_error: str | None = None

    # -- lifecycle ---------------------------------------------------------------

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            source = self._conn_source
            assert not isinstance(source, sqlite3.Connection)
            self._conn = source()
        return self._conn

    async def start(self) -> None:
        """Restore saved state, store closed-but-unstored visits, poll open detections.

        :meth:`run` calls this; tests may call it (and the step methods) directly.
        """
        if self._started:
            return
        self._started = True
        self._restore()
        await self._persist_closing()
        await self.poll_open()

    async def run(self) -> None:
        """Run until :meth:`stop` is called. Never raises for Protect or step errors."""
        owns_conn = self._conn is None
        self._running = True
        try:
            await self._step("start", self.start)
            if self._stopping:
                return
            self._tasks = [
                asyncio.create_task(self._consume(), name="visit-runner-signals"),
                asyncio.create_task(self._timer_loop(), name="visit-runner-timer"),
            ]
            await asyncio.wait(self._tasks)
        finally:
            self._running = False
            for task in [*self._tasks, *self._resolving]:
                task.cancel()
            await asyncio.gather(*self._tasks, *self._resolving, return_exceptions=True)
            self._tasks = []
            if owns_conn and self._conn is not None:
                self._conn.close()
                self._conn = None

    def stop(self) -> None:
        """Ask :meth:`run` to return (idempotent; safe before ``run`` starts)."""
        self._stopping = True
        for task in self._tasks:
            task.cancel()

    def status(self) -> dict[str, object]:
        """Fields for the worker's ``/healthz``."""
        ov = self.grouper.open_visit
        return {
            "running": self._running,
            "last_reconcile_at": _iso(self.last_reconcile_at),
            "last_reconcile_ok": self.last_reconcile_ok,
            "last_reconcile_error": self.last_reconcile_error,
            "last_signal_at": _iso(self.last_signal_at),
            "open_visit_id": ov.id if ov is not None else None,
            "open_visit_detections": ov.detection_count if ov is not None else 0,
            "queue_depth": self.queue.qsize(),
            "signals_resolving": len(self._resolving),
            "signals_handled": self.signals_handled,
            "signals_dropped": self.signals_dropped,
            "visits_closed": self.visits_closed,
            "last_closed_visit_id": self.last_closed_visit_id,
            "unstored_closed_visits": len(self._closing),
            "last_error": self.last_error,
        }

    # -- loops -------------------------------------------------------------------------

    async def _consume(self) -> None:
        while not self._stopping:
            signal = await self.queue.get()
            task = asyncio.create_task(self._handle_signal_safely(signal))
            self._resolving.add(task)
            task.add_done_callback(self._resolving.discard)

    async def _timer_loop(self) -> None:
        v = self.config.visits
        poll_every = timedelta(seconds=v.event_poll_seconds)
        reconcile_every = timedelta(seconds=v.reconcile_seconds)
        now = self._clock()
        next_poll = now + poll_every  # start() has just polled
        next_reconcile = now  # catch up on anything missed while down
        while not self._stopping:
            now = self._clock()
            if now >= next_poll:
                next_poll = now + poll_every
                await self._step("poll", self.poll_open)
            if now >= next_reconcile:
                next_reconcile = now + reconcile_every
                await self._step("reconcile", self.reconcile)
            await self._step("tick", self.tick)
            await self._sleep(self.tick_seconds)

    async def _step(self, name: str, fn: Callable[[], Awaitable[object]]) -> None:
        try:
            await fn()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = f"{name}: {exc}"
            log.exception("visit runner step failed", extra={"step": name})

    # -- steps (public for tests) ------------------------------------------------------------

    async def handle_signal(self, signal: DetectionSignal) -> Detection | None:
        """Resolve one signal and feed it to the grouper. Returns the detection, if any."""
        self.last_signal_at = self._clock()
        self.signals_handled += 1
        if signal.event_id is not None and self._stored_event_ids([signal.event_id]):
            log.debug("signal for an already stored event ignored", extra=_sig(signal))
            return None
        detection = await self._resolve(signal)
        if detection is None:
            self.signals_dropped += 1
            log.warning("signal dropped: no matching Protect event", extra=_sig(signal))
            return None
        if detection.event_id != signal.event_id and self._stored_event_ids([detection.event_id]):
            return None
        self._feed([detection])
        return detection

    async def poll_open(self) -> None:
        """Re-read each ongoing detection of the open visit."""
        for event_id in self.grouper.ongoing_event_ids():
            try:
                detection = await self.gateway.get_event(event_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning(
                    "could not re-read an ongoing event",
                    extra={"event_id": event_id, "error": str(exc)},
                )
                continue
            if detection is None:
                log.warning(
                    "ongoing event no longer found in Protect", extra={"event_id": event_id}
                )
                continue
            self._feed([detection])

    async def reconcile(self, since: datetime | None = None) -> int:
        """Feed unseen events from Protect. Returns how many were fed.

        ``since`` defaults to ``now - reconcile_lookback_minutes``.
        """
        now = self._clock()
        start = since or now - timedelta(minutes=self.config.visits.reconcile_lookback_minutes)
        try:
            cmap = await self._cameras()
            events = await self.gateway.list_events(start, now, cmap.protect_ids())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if since is None:
                self.last_reconcile_ok = False
                self.last_reconcile_error = str(exc)
            log.warning("reconcile failed", extra={"error": str(exc)})
            return 0
        fresh = self._fresh(events)
        if fresh:
            log.info(
                "reconcile found unseen detections",
                extra={"event_ids": [d.event_id for d in fresh]},
            )
            self._feed(fresh)
        if since is None:
            self.last_reconcile_at = now
            self.last_reconcile_ok = True
            self.last_reconcile_error = None
        return len(fresh)

    async def replay(
        self,
        start: datetime,
        end: datetime,
        camera_keys: Sequence[str] | None = None,
        *,
        dry_run: bool = False,
    ) -> ReplayResult:
        """Feed the fresh Protect events of a past window (spec C12).

        ``camera_keys`` limits the cameras (default: every configured camera);
        an unknown key raises ``ValueError``. Raises :class:`ReplayBusyError`
        while a visit is open, and lets a Protect error propagate. With
        ``dry_run`` nothing is fed. The visits close on a later :meth:`tick`.
        """
        configured = [c.key for c in self.config.cameras_by_order]
        keys = configured if camera_keys is None else list(dict.fromkeys(camera_keys))
        unknown = [k for k in keys if k not in configured]
        if unknown:
            raise ValueError(f"unknown camera key(s): {', '.join(unknown)}")
        self._check_not_busy()
        cmap = await self._cameras()
        ids = {cmap.protect_id(k) for k in keys if k in cmap.key_to_id}
        events = [
            d for d in await self.gateway.list_events(start, end, ids) if d.camera_key in keys
        ]
        fresh = sorted(self._fresh(events), key=lambda d: (d.start, d.event_id))
        result = ReplayResult(detections=fresh, skipped=len(events) - len(fresh), dry_run=dry_run)
        if dry_run or not fresh:
            return result
        self._check_not_busy()  # a visit may have opened while Protect answered
        self._replayed.update(d.event_id for d in fresh)
        self._feed(fresh, past=True)
        log.info(
            "replay fed past detections",
            extra={
                "from": to_iso_z(start),
                "to": to_iso_z(end),
                "event_ids": [d.event_id for d in fresh],
                "skipped": result.skipped,
            },
        )
        return result

    async def tick(self) -> list[Visit]:
        """Tick the grouper and store every visit that closed. Returns the stored visits."""
        now = self._clock()
        ov = self.grouper.open_visit
        if ov is not None and self.grouper.close_due(now) and not self._open_is_replayed():
            key = (ov.id, ov.deadline or now)
            if self._preclose_checked != key:
                self._preclose_checked = key
                await self.reconcile(since=ov.start - timedelta(seconds=self._quiet))
                now = self._clock()
        closed = self.grouper.tick(now)
        if closed:
            self._closing.extend(closed)
        if self._forget_replayed() or closed:
            self._save_state()
        return await self._persist_closing()

    # -- internals ---------------------------------------------------------------------------

    @property
    def _quiet(self) -> float:
        return self.config.visits.quiet_seconds

    async def _handle_signal_safely(self, signal: DetectionSignal) -> None:
        try:
            await self.handle_signal(signal)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = f"signal: {exc}"
            log.exception("signal handling failed", extra=_sig(signal))
        finally:
            self.queue.task_done()

    async def _cameras(self) -> CameraMap:
        if self._camera_map is not None:
            return self._camera_map
        attr: object = None
        try:
            attr = getattr(self.gateway, "camera_map", None)
        except Exception:
            attr = None  # the real gateway raises until it is connected
        if isinstance(attr, CameraMap):
            return attr
        cmap = map_cameras(self.config.cameras_by_order, await self.gateway.list_cameras())
        self._camera_map = cmap
        return cmap

    async def _retrying(self, what: str, fn: Callable[[], Awaitable[Any]]) -> Any:
        """Call ``fn`` until it returns something other than ``None``, up to the limit."""
        result: Any = None
        for attempt in range(1, self.get_event_attempts + 1):
            try:
                result = await fn()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning(
                    "Protect request failed",
                    extra={"request": what, "attempt": attempt, "error": str(exc)},
                )
                result = None
            if result is not None:
                return result
            if attempt < self.get_event_attempts:
                await self._sleep(self.get_event_retry_seconds)
        return result

    async def _resolve(self, signal: DetectionSignal) -> Detection | None:
        event_id = signal.event_id
        if event_id is not None:
            result = await self._retrying("get_event", lambda: self.gateway.get_event(event_id))
            return result if isinstance(result, Detection) else None

        async def newest() -> Detection | None:
            events = await self.gateway.list_events(
                signal.received_at - self.signal_window,
                signal.received_at + self.signal_window,
                {signal.camera_protect_id},
            )
            if not events:
                return None
            return max(events, key=lambda d: (d.start, d.event_id))

        result = await self._retrying("list_events", newest)
        return result if isinstance(result, Detection) else None

    def _check_not_busy(self) -> None:
        ov = self.grouper.open_visit
        if ov is not None:
            raise ReplayBusyError(f"visit {ov.id} is open")

    def _open_is_replayed(self) -> bool:
        return bool(self._replayed) and any(
            event_id in self._replayed for event_id in self.grouper.open_event_ids()
        )

    def _forget_replayed(self) -> bool:
        """Drop replayed ids the grouper has forgotten (detections that joined no visit).

        Returns whether any were dropped.
        """
        if not self._replayed:
            return False
        closing = {d.event_id for v in self._closing for d in v.detections}
        kept = {e for e in self._replayed if e in closing or self.grouper.knows(e)}
        dropped = len(kept) != len(self._replayed)
        self._replayed = kept
        return dropped

    def _fresh(self, events: Sequence[Detection]) -> list[Detection]:
        """The events the grouper does not know and the catalog does not hold."""
        unseen = [d for d in events if not self.grouper.knows(d.event_id)]
        stored = self._stored_event_ids([d.event_id for d in unseen])
        return [d for d in unseen if d.event_id not in stored]

    def _feed(self, detections: Iterable[Detection], *, past: bool = False) -> None:
        now = self._clock()
        if past:
            self.grouper.feed_past(detections, now)
        else:
            for d in sorted(detections, key=lambda x: (x.start, x.event_id)):
                self.grouper.on_detection(d, now)
        self._save_state()

    def _stored_event_ids(self, event_ids: list[str]) -> set[str]:
        found: set[str] = set()
        for i in range(0, len(event_ids), 500):
            chunk = event_ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            rows = self.conn.execute(
                f"SELECT event_id FROM detections WHERE event_id IN ({marks})", chunk
            )
            found.update(str(r[0]) for r in rows)
        return found

    def _state_json(self) -> str:
        state = {
            "version": STATE_VERSION,
            "grouper": self.grouper.snapshot(),
            "closing": [v.model_dump(mode="json") for v in self._closing],
        }
        if self._replayed:
            state["replayed"] = sorted(self._replayed)
        return json.dumps(state, separators=(",", ":"), sort_keys=True)

    def _save_state(self) -> None:
        """Save the state if it changed (inside the caller's transaction, if any)."""
        value = self._state_json()
        if value == self._persisted_state:
            return
        set_grouper_state(self.conn, STATE_KEY, value)
        self._persisted_state = value

    def _restore(self) -> None:
        raw = get_grouper_state(self.conn, STATE_KEY)
        if raw is None:
            self._save_state()
            return
        try:
            state = json.loads(raw)
            if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
                raise GrouperSnapshotError("unsupported runner state version")
            self.grouper.restore(state["grouper"])
            self._closing = [Visit.model_validate(v) for v in state.get("closing", [])]
            self._replayed = {str(e) for e in state.get("replayed", [])}
        except (ValueError, KeyError, TypeError) as exc:
            log.error(
                "saved grouper state is unreadable; starting fresh", extra={"error": str(exc)}
            )
            self.grouper.restore(self._initial_snapshot)
            self._closing = []
            self._replayed = set()
            self._persisted_state = None
            self._save_state()
            return
        self._persisted_state = raw
        ov = self.grouper.open_visit
        log.info(
            "grouper state restored",
            extra={
                "open_visit_id": ov.id if ov is not None else None,
                "unstored_closed_visits": len(self._closing),
            },
        )

    async def _plates_for(self, visit: Visit) -> list[PlateRead]:
        plates: list[PlateRead] = []
        for d in visit.detections:
            event_id = d.event_id

            async def fetch(event_id: str = event_id) -> list[PlateRead] | None:
                return await self.gateway.get_plate_reads(event_id)

            # An empty list is a valid answer; only exceptions are retried.
            reads: list[PlateRead] | None = None
            for attempt in range(1, self.get_event_attempts + 1):
                try:
                    reads = await fetch()
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning(
                        "could not fetch plate reads",
                        extra={"event_id": event_id, "attempt": attempt, "error": str(exc)},
                    )
                    if attempt < self.get_event_attempts:
                        await self._sleep(self.get_event_retry_seconds)
            plates.extend(reads or [])
        plates.sort(key=lambda p: (p.at is None, p.at or visit.start, p.event_id, p.plate))
        return plates

    async def _persist_closing(self) -> list[Visit]:
        stored: list[Visit] = []
        while self._closing:
            visit = self._closing[0]
            plates = await self._plates_for(visit)
            final = self._store_closed(
                visit.model_copy(update={"plates": plates, "state": VisitState.CLOSED})
            )
            if final is not None:
                stored.append(final)
        return stored

    def _store_closed(self, visit: Visit) -> Visit | None:
        """Store a closed visit, its export job and the state, in one transaction.

        Synchronous on purpose: nothing else runs on the loop while it does.
        """
        closed_at = visit.closed_at or self._clock()
        settle = timedelta(seconds=self.config.export.settle_seconds)
        before = list(self._closing)
        before_replayed = set(self._replayed)
        self._closing = [v for v in self._closing if v.id != visit.id]
        event_ids = {d.event_id for d in visit.detections}
        if event_ids & self._replayed:
            visit = visit.model_copy(update={"replayed": True})
            self._replayed -= event_ids
        try:
            with transaction(self.conn):
                conflicts = self._stored_event_ids_elsewhere(visit)
                if conflicts:
                    log.error(
                        "closed visit has events already stored with another visit; dropping them",
                        extra={"visit_id": visit.id, "event_ids": sorted(conflicts)},
                    )
                    visit = _without_events(visit, conflicts)
                if visit.detections:
                    upsert_visit(self.conn, visit, now=self._clock())
                    upsert_job(
                        self.conn,
                        Job(
                            visit_id=visit.id,
                            stage=JobStage.EXPORT,
                            attempts=0,
                            next_attempt_at=closed_at + settle,
                        ),
                    )
                self._persisted_state = None  # force the write inside this transaction
                self._save_state()
        except BaseException:
            self._closing = before
            self._replayed = before_replayed
            self._persisted_state = None
            raise
        if not visit.detections:
            return None
        self.visits_closed += 1
        self.last_closed_visit_id = visit.id
        log.info(
            "visit stored for export",
            extra={
                "visit_id": visit.id,
                "start": to_iso_z(visit.start),
                "end": _iso(visit.end),
                "capped": visit.capped,
                "replayed": visit.replayed,
                "detections": len(visit.detections),
                "plates": [p.plate for p in visit.plates],
            },
        )
        return visit

    def _stored_event_ids_elsewhere(self, visit: Visit) -> set[str]:
        ids = [d.event_id for d in visit.detections]
        found: set[str] = set()
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            rows = self.conn.execute(
                f"SELECT event_id FROM detections WHERE event_id IN ({marks}) AND visit_id != ?",
                [*chunk, visit.id],
            )
            found.update(str(r[0]) for r in rows)
        return found


def _without_events(visit: Visit, event_ids: set[str]) -> Visit:
    detections = [d for d in visit.detections if d.event_id not in event_ids]
    plates = [p for p in visit.plates if p.event_id not in event_ids]
    if not detections:
        return visit.model_copy(update={"detections": [], "plates": []})
    start = min(d.start for d in detections)
    end = visit.end
    if not visit.capped:
        ends = [d.end for d in detections if d.end is not None]
        end = max(ends) if ends else visit.end
    return visit.model_copy(
        update={"detections": detections, "plates": plates, "start": start, "end": end}
    )


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else to_iso_z(dt)


def _sig(signal: DetectionSignal) -> dict[str, object]:
    return {
        "event_id": signal.event_id,
        "camera_protect_id": signal.camera_protect_id,
        "kind": signal.kind,
        "source": signal.source,
    }
