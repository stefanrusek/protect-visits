"""Visit grouper: the pure state machine of chunk C3 (no I/O, no clock of its own).

The runner (:mod:`protect_visits.worker.runner`) feeds it resolved
:class:`~protect_visits.models.Detection`\\ s and calls :meth:`Grouper.tick`
regularly with the current time; ``tick`` returns the visits that just closed.
Everything is deterministic given the inputs (the visit id factory is
injectable), and :meth:`Grouper.snapshot` / :meth:`Grouper.restore` round-trip
the whole state through plain JSON-compatible data for ``grouper_state``.

Rules (spec C3), with ``quiet = visits.quiet_seconds`` and
``cap = visits.max_visit_minutes``:

1. With no visit open, a detection **opens** one if its types intersect
   ``start_types``, or it is a ``person`` detection on a camera with
   ``person_starts_visit``. Its ``start`` becomes the visit's ``opened_at``.
2. While a visit is open, an in-scope detection whose types intersect
   ``extend_types`` (or that could open a visit) and whose ``start`` is at or
   after ``opened_at - quiet`` is **added** to it.
3. The visit is **ongoing** while any of its detections has ``end is None``.
4. When nothing is ongoing it closes at ``max(end) + quiet`` (the *deadline*):
   ``tick(now)`` with ``now >= deadline`` closes it, unless a qualifying
   detection starting before the deadline was added first.
5. At ``opened_at + cap`` it closes with ``capped=True`` and ``end`` = cap time,
   even if detections are ongoing. Detections of a capped visit never open a
   new visit; after a cap only a detection starting *after* the cap time opens
   one.
6. A detection that only intersects ``extend_types`` never opens a visit.
7. Detections are keyed by ``event_id``: feeding the same event again updates
   it (e.g. its end time) and never duplicates it. Updates to a detection of an
   already-closed visit are ignored.

Choices this module makes where the spec is silent (documented for C7/C4):

- **Event-time closing.** Detections may arrive late (the reconciler runs every
  ``reconcile_seconds``; with no webhook at all everything arrives that way).
  When a new detection starts at or after the open visit's deadline (or after
  its cap time), the open visit is closed first, exactly as an uninterrupted
  real-time run would have closed it, and the detection is then handled on its
  own. Such visits are returned by the next ``tick``.
- **Late openers.** If a detection that could itself open a visit is added
  with a ``start`` earlier than ``opened_at`` (its webhook was missed and the
  reconciler found it later), ``opened_at`` moves back to that start, so the
  result does not depend on which signal arrived first. The visit id is not
  changed.
- **Unassigned detections.** In-scope detections that neither open nor join a
  visit (a person at the porch with nothing open) are kept for a while; when a
  visit opens, those that would have joined it under rule 2 are added. So a
  person seen just before the car is part of the visit whatever the arrival
  order.
- **Unassigned detections only join while the visit is open in event time.**
  An unassigned detection is added to an open visit only if it starts before
  the visit's deadline (and cap), as with any other detection; whenever a
  detection is added, the unassigned ones are checked again, since the deadline
  may have moved. This matters for :meth:`Grouper.feed_past`: a recent person
  at the porch must not join a visit from yesterday.
- **Past detections** (C12 replay) are fed with :meth:`Grouper.feed_past`: the
  same as feeding them in start order, except that a recent cap's block (rule 5)
  does not apply to them, since they are not part of that capped visit. A
  later block is never replaced by an earlier one.
- ``opened_at``/``start``: ``start`` is the earliest detection start, which can
  be earlier than ``opened_at`` (by at most ``quiet``) when such a detection
  joins.
- Memory of grouped event ids (for rule 7 and so the reconciler's 20-minute
  lookback never re-opens a visit) is kept for ``memory_seconds``; event ids
  still ongoing when their visit was capped are kept for a day.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict
from ulid import ULID

from .config import Config
from .models import Detection, UtcDatetime, Visit, VisitState
from .timeutil import ensure_utc

__all__ = [
    "SNAPSHOT_VERSION",
    "Grouper",
    "GrouperSnapshotError",
    "OpenVisitView",
    "default_visit_id",
    "feed_all",
]

log = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1
PERSON = "person"
_CAPPED_ONGOING_MEMORY = timedelta(days=1)


class GrouperSnapshotError(ValueError):
    """A snapshot that :meth:`Grouper.restore` cannot read."""


def default_visit_id(opened_at: datetime) -> str:
    """A new ULID whose time part is ``opened_at`` (so ids sort by visit time)."""
    return str(ULID.from_datetime(ensure_utc(opened_at)))


# -- snapshot schema (JSON via pydantic) ------------------------------------------------


class _SnapOpen(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    opened_at: UtcDatetime
    detections: list[Detection]


class _SnapGrouped(BaseModel):
    model_config = ConfigDict(extra="forbid")
    closed_at: UtcDatetime
    ongoing: bool = False


class _Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int
    open: _SnapOpen | None = None
    pending_closed: list[Visit] = []
    grouped: dict[str, _SnapGrouped] = {}
    unassigned: list[Detection] = []
    blocked_until: UtcDatetime | None = None


# -- state ----------------------------------------------------------------------------------


@dataclass
class _OpenVisit:
    id: str
    opened_at: datetime
    detections: dict[str, Detection] = field(default_factory=dict)

    @property
    def ongoing(self) -> bool:
        return any(d.end is None for d in self.detections.values())

    @property
    def start(self) -> datetime:
        return min(d.start for d in self.detections.values())

    def deadline(self, quiet: timedelta) -> datetime | None:
        """``max(end) + quiet`` when nothing is ongoing, else ``None``."""
        if self.ongoing:
            return None
        return max(d.end for d in self.detections.values() if d.end is not None) + quiet

    def sorted_detections(self) -> list[Detection]:
        return sorted(self.detections.values(), key=lambda d: (d.start, d.event_id))


@dataclass(frozen=True)
class OpenVisitView:
    """Read-only summary of the open visit (for logs and ``/healthz``)."""

    id: str
    opened_at: datetime
    start: datetime
    detection_count: int
    ongoing: bool
    deadline: datetime | None  # normal close time; None while ongoing
    cap_at: datetime


class Grouper:
    """The visit state machine (see the module docstring for the rules).

    Args:
        config: the app config; uses ``visits.*`` and the cameras'
            ``person_starts_visit``. Only configured camera keys are in scope.
        new_id: makes a visit id from its ``opened_at`` (default: a ULID).
        memory_seconds: how long grouped event ids and unassigned detections
            are remembered (default: the larger of the reconcile lookback and the
            visit cap, plus ``quiet_seconds`` and 10 minutes).
    """

    def __init__(
        self,
        config: Config,
        *,
        new_id: Callable[[datetime], str] = default_visit_id,
        memory_seconds: float | None = None,
    ) -> None:
        v = config.visits
        self._start_types = frozenset(v.start_types)
        self._extend_types = frozenset(v.extend_types)
        self._quiet = timedelta(seconds=v.quiet_seconds)
        self._cap = timedelta(minutes=v.max_visit_minutes)
        self._person_starts = {c.key for c in config.cameras if c.person_starts_visit}
        self._in_scope = {c.key for c in config.cameras}
        self._new_id = new_id
        if memory_seconds is None:
            memory_seconds = (
                max(v.reconcile_lookback_minutes, v.max_visit_minutes) * 60 + v.quiet_seconds + 600
            )
        self._memory = timedelta(seconds=memory_seconds)

        self._open: _OpenVisit | None = None
        self._pending_closed: list[Visit] = []
        self._grouped: dict[str, _SnapGrouped] = {}
        self._unassigned: dict[str, Detection] = {}
        self._blocked_until: datetime | None = None

    # -- queries ------------------------------------------------------------------

    @property
    def open_visit(self) -> OpenVisitView | None:
        o = self._open
        if o is None:
            return None
        return OpenVisitView(
            id=o.id,
            opened_at=o.opened_at,
            start=o.start,
            detection_count=len(o.detections),
            ongoing=o.ongoing,
            deadline=o.deadline(self._quiet),
            cap_at=o.opened_at + self._cap,
        )

    def ongoing_event_ids(self) -> list[str]:
        """Event ids of the open visit's detections that have no end yet."""
        if self._open is None:
            return []
        return [d.event_id for d in self._open.sorted_detections() if d.end is None]

    def open_event_ids(self) -> list[str]:
        """Event ids of the open visit's detections (empty when none is open)."""
        if self._open is None:
            return []
        return [d.event_id for d in self._open.sorted_detections()]

    def knows(self, event_id: str) -> bool:
        """Whether the event is grouped (open or closed visit) or held as unassigned."""
        return (
            event_id in self._grouped
            or event_id in self._unassigned
            or (self._open is not None and event_id in self._open.detections)
            or any(event_id == d.event_id for v in self._pending_closed for d in v.detections)
        )

    def close_due(self, now: datetime) -> bool:
        """True if ``tick(now)`` would close the open visit at its normal deadline.

        The runner uses this to ask Protect for unseen events once more before a
        visit closes. Capped closes are not reported (they close regardless).
        """
        o = self._open
        if o is None:
            return False
        deadline = o.deadline(self._quiet)
        return deadline is not None and deadline <= o.opened_at + self._cap and now >= deadline

    @property
    def has_pending_closed(self) -> bool:
        return bool(self._pending_closed)

    # -- input --------------------------------------------------------------------------

    def on_detection(self, d: Detection, now: datetime) -> None:
        """Feed a detection (new, or a re-read of one already fed)."""
        now = ensure_utc(now)
        if d.camera_key not in self._in_scope:
            log.debug("detection on an out-of-scope camera ignored", extra=_ctx(d))
            return
        if d.end is not None and d.end < d.start:
            log.warning("detection ends before it starts; ignored", extra=_ctx(d))
            return
        if d.event_id in self._grouped or any(
            d.event_id == x.event_id for v in self._pending_closed for x in v.detections
        ):
            return  # part of a closed visit: updates never reopen anything (rules 5, 7)

        o = self._open
        if o is not None and d.event_id in o.detections:
            o.detections[d.event_id] = d  # rule 7: an update, e.g. the end time
            self._maybe_lower_opened_at(o, d)
            return

        self._close_if_over_by(d.start, now)
        self._unassigned.pop(d.event_id, None)

        o = self._open
        if o is not None:
            if self._can_join(o, d):
                self._add(o, d)
            else:
                self._unassigned[d.event_id] = d
                if self._qualifies_to_join(d):
                    log.info(
                        "detection starts too long before the open visit; not grouped",
                        extra={**_ctx(d), "visit_id": o.id},
                    )
            return

        if self._can_open(d):
            self._open_with(d)
        else:
            self._unassigned[d.event_id] = d

    def feed_past(self, detections: Iterable[Detection], now: datetime) -> None:
        """Feed past detections in start order (C12 replay).

        Like :func:`feed_all`, but the block left by a capped visit (rule 5)
        does not stop them from opening a visit; the block is kept for later
        detections.
        """
        saved = self._blocked_until
        self._blocked_until = None
        try:
            feed_all(self, detections, now)
        finally:
            self._blocked_until = _later(saved, self._blocked_until)

    def tick(self, now: datetime) -> list[Visit]:
        """Close what is due at ``now``; returns the visits that just closed."""
        now = ensure_utc(now)
        o = self._open
        if o is not None:
            cap_at = o.opened_at + self._cap
            deadline = o.deadline(self._quiet)
            if deadline is not None and deadline <= cap_at and now >= deadline:
                self._close(now, capped=False)
            elif now >= cap_at:
                self._close(now, capped=True)
        closed, self._pending_closed = self._pending_closed, []
        self._prune(now)
        return closed

    # -- snapshot ---------------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """The whole state as JSON-compatible data (``json.dumps`` works on it)."""
        o = self._open
        snap = _Snapshot(
            version=SNAPSHOT_VERSION,
            open=None
            if o is None
            else _SnapOpen(id=o.id, opened_at=o.opened_at, detections=o.sorted_detections()),
            pending_closed=list(self._pending_closed),
            grouped=dict(self._grouped),
            unassigned=sorted(self._unassigned.values(), key=lambda d: (d.start, d.event_id)),
            blocked_until=self._blocked_until,
        )
        return snap.model_dump(mode="json")

    def restore(self, snapshot: dict[str, Any]) -> None:
        """Replace the state with a :meth:`snapshot`. Raises :class:`GrouperSnapshotError`."""
        try:
            snap = _Snapshot.model_validate(snapshot)
        except ValueError as exc:
            raise GrouperSnapshotError(f"invalid grouper snapshot: {exc}") from exc
        if snap.version != SNAPSHOT_VERSION:
            raise GrouperSnapshotError(f"unsupported grouper snapshot version {snap.version}")
        if snap.open is not None and not snap.open.detections:
            raise GrouperSnapshotError("open visit in snapshot has no detections")
        self._open = (
            None
            if snap.open is None
            else _OpenVisit(
                id=snap.open.id,
                opened_at=snap.open.opened_at,
                detections={d.event_id: d for d in snap.open.detections},
            )
        )
        self._pending_closed = list(snap.pending_closed)
        self._grouped = dict(snap.grouped)
        self._unassigned = {d.event_id: d for d in snap.unassigned}
        self._blocked_until = snap.blocked_until

    # -- internals ------------------------------------------------------------------------

    def _qualifies_to_join(self, d: Detection) -> bool:
        types = set(d.types)
        return bool(types & self._extend_types) or self._could_open(d)

    def _could_open(self, d: Detection) -> bool:
        types = set(d.types)
        if types & self._start_types:
            return True
        return PERSON in types and d.camera_key in self._person_starts

    def _can_open(self, d: Detection) -> bool:
        if not self._could_open(d):
            return False  # rule 6
        # rule 5: after a cap, only a detection starting after the cap time opens a visit
        return self._blocked_until is None or d.start > self._blocked_until

    def _can_join(self, o: _OpenVisit, d: Detection) -> bool:
        return self._qualifies_to_join(d) and d.start >= o.opened_at - self._quiet

    def _maybe_lower_opened_at(self, o: _OpenVisit, d: Detection) -> None:
        if d.start < o.opened_at and self._can_open(d):
            o.opened_at = d.start

    def _add(self, o: _OpenVisit, d: Detection) -> None:
        o.detections[d.event_id] = d
        self._maybe_lower_opened_at(o, d)
        self._absorb(o)

    def _absorb(self, o: _OpenVisit) -> None:
        """Add unassigned detections that rule 2 would have added to ``o``.

        Only those that start while ``o`` is still open in event time (before its
        deadline and cap). Adding one can move ``opened_at`` back or the deadline
        forward, so repeat until nothing changes.
        """
        changed = True
        while changed:
            changed = False
            for u in sorted(self._unassigned.values(), key=lambda x: (x.start, x.event_id)):
                if self._can_join(o, u) and not self._over_by(o, u.start):
                    del self._unassigned[u.event_id]
                    o.detections[u.event_id] = u
                    self._maybe_lower_opened_at(o, u)
                    changed = True

    def _open_with(self, d: Detection) -> None:
        o = _OpenVisit(id=self._new_id(d.start), opened_at=d.start)
        o.detections[d.event_id] = d
        self._open = o
        self._absorb(o)
        log.info(
            "visit opened",
            extra={"visit_id": o.id, "event_id": d.event_id, "camera_key": d.camera_key},
        )

    def _over_by(self, o: _OpenVisit, start: datetime) -> bool:
        """Whether ``o`` was over (closed or capped, in event time) before ``start``."""
        cap_at = o.opened_at + self._cap
        deadline = o.deadline(self._quiet)
        return (deadline is not None and deadline <= cap_at and start >= deadline) or (
            start >= cap_at
        )

    def _close_if_over_by(self, start: datetime, now: datetime) -> None:
        """Close the open visit if, in event time, it was over before ``start``."""
        o = self._open
        if o is None:
            return
        cap_at = o.opened_at + self._cap
        deadline = o.deadline(self._quiet)
        if deadline is not None and deadline <= cap_at and start >= deadline:
            self._close(now, capped=False)
        elif start >= cap_at:
            self._close(now, capped=True)

    def _close(self, now: datetime, *, capped: bool) -> None:
        o = self._open
        assert o is not None
        self._open = None
        detections = o.sorted_detections()
        cap_at = o.opened_at + self._cap
        if capped:
            end = cap_at
            self._blocked_until = _later(self._blocked_until, cap_at)
        else:
            end = max(d.end for d in detections if d.end is not None)
        visit = Visit(
            id=o.id,
            state=VisitState.CLOSED,
            opened_at=o.opened_at,
            closed_at=now,
            start=min(d.start for d in detections),
            end=end,
            capped=capped,
            detections=detections,
            plates=[],
            error=None,
        )
        for d in detections:
            self._grouped[d.event_id] = _SnapGrouped(closed_at=now, ongoing=d.end is None)
        self._pending_closed.append(visit)
        log.info(
            "visit closed",
            extra={
                "visit_id": visit.id,
                "capped": capped,
                "detections": len(detections),
                "cameras": sorted({d.camera_key for d in detections}),
            },
        )

    def _prune(self, now: datetime) -> None:
        horizon = now - self._memory
        long_horizon = now - max(self._memory, _CAPPED_ONGOING_MEMORY)
        self._grouped = {
            eid: g
            for eid, g in self._grouped.items()
            if g.closed_at >= (long_horizon if g.ongoing else horizon)
        }
        self._unassigned = {
            eid: d
            for eid, d in self._unassigned.items()
            if d.start >= horizon or (d.end is None and d.start >= long_horizon)
        }
        if self._blocked_until is not None and self._blocked_until < long_horizon:
            self._blocked_until = None


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


def _ctx(d: Detection) -> dict[str, object]:
    return {"event_id": d.event_id, "camera_key": d.camera_key, "types": list(d.types)}


def feed_all(grouper: Grouper, detections: Iterable[Detection], now: datetime) -> None:
    """Feed detections in start order (what the reconciler does with a batch)."""
    for d in sorted(detections, key=lambda x: (x.start, x.event_id)):
        grouper.on_detection(d, now)
