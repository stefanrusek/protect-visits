"""Sequence planner (spec C5): which camera to show at each moment of a visit.

Pure functions, no I/O. :func:`plan_sequence` turns a visit's detections and its
export window into an ordered list of :class:`Shot` objects that the renderer (C6)
concatenates into ``sequence.mp4`` and the orchestrator (C7) stores in
``visit.json`` as ``sequence_plan``.

Output contract
---------------
- Each :class:`Shot` is ``(camera_key, start, end)`` with ``start < end``, both
  aware UTC wall-clock **source** times inside ``[window.start, window.end]``.
  The renderer cuts ``[start - clip_start, end - clip_start)`` from that camera's
  clip (clips cover the whole window, C4).
- The **output** timeline is the concatenation of the shots in list order, with
  no gaps and no overlap: shot ``i`` plays from output offset
  ``output_offsets(shots)[i]`` for ``shots[i].duration``, and the sequence lasts
  ``output_duration(shots)``.
- Source time never goes backwards: ``shots[i + 1].start >= shots[i].end``.
  Equality means the two shots are contiguous in source time (a plain camera
  switch). ``>`` means an idle stretch was cut out between them (a jump forward
  in time); the two shots may then show the same camera.
- Every shot's camera is one that appears in ``detections``, so it has a clip.
- The list is empty only when the window is empty (``end <= start``) or no
  detection overlaps the window by a positive amount.

Algorithm (spec C5, with the choices made where the spec leaves room)
----------------------------------------------------------------------
1. Each detection covers ``[start, end)`` clipped to the window; ``end=None``
   means ``window.end``. A camera is active while any of its detections covers
   the instant.
2. At each instant the chosen camera is the active camera whose covering
   detection **started most recently**, using the detection's real ``start``
   (not the clipped one). Ties go to the lower ``camera_order`` value, then to
   the lower camera key. Cameras missing from ``camera_order`` rank after all
   listed ones.
3. Consecutive instants on the same camera form one shot.
4. Idle gaps (no camera active):

   - before the first active camera: shown on the first camera to become active,
     so the first shot starts at ``window.start``;
   - between active stretches: a gap of ``gap_skip_seconds`` or less stays on the
     previous camera for its whole length; a longer gap stays on the previous
     camera for ``gap_hold_seconds`` and the rest is cut out;
   - after the last active camera (the tail): stays on the last camera for
     ``min(gap length, gap_hold_seconds)``, so the last shot ends at
     ``window.end`` only when nothing is idle at the end.

5. Short shots: shot lengths are measured on the timeline from step 4, i.e. as
   they appear on screen (held gap time counts toward the camera that holds it).
   A shot shorter than ``min_shot_seconds`` is absorbed into the previous shot
   (its time is shown on the previous shot's camera, merging the two). A cut
   starts a new run: the first shot of the sequence, or the first after a cut,
   is absorbed into the next shot of its run instead. A run of a single shot is
   kept whatever its length. Absorption repeats left to right until no run has a
   short shot.

The spec lists the short-shot rule before the gap rules; applying it after gap
filling keeps the rule about what the viewer sees and avoids relabelling a
visitor's last sighting before a long gap with an earlier camera.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING

from .models import Detection
from .timeutil import ensure_utc
from .visitfile import SequencePlanEntry, VisitWindow

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "PlannerParams",
    "Shot",
    "output_duration",
    "output_offsets",
    "plan_sequence",
    "shots_from_plan",
    "shots_to_plan",
]

_ZERO = timedelta(0)


@dataclass(frozen=True, slots=True)
class Shot:
    """One shot of the sequence: ``camera_key`` from ``start`` to ``end`` (source time).

    Both times are aware UTC; ``start < end``.
    """

    camera_key: str
    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        start = ensure_utc(self.start)
        end = ensure_utc(self.end)
        if end <= start:
            raise ValueError(f"shot must have end > start: {start} .. {end}")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)

    @property
    def duration(self) -> timedelta:
        return self.end - self.start

    def to_plan_entry(self) -> SequencePlanEntry:
        """This shot as a ``visit.json`` ``sequence_plan`` entry."""
        return SequencePlanEntry(camera_key=self.camera_key, start=self.start, end=self.end)

    @classmethod
    def from_plan_entry(cls, entry: SequencePlanEntry) -> Shot:
        return cls(camera_key=entry.camera_key, start=entry.start, end=entry.end)


@dataclass(frozen=True, slots=True)
class PlannerParams:
    """Planner settings: the three ``render.*`` durations (seconds) and tie-break order.

    ``camera_order`` maps camera key to its configured ``order``; a lower value
    wins a tie. Build it from config with :meth:`from_config`.
    """

    min_shot_seconds: float = 2.0
    gap_hold_seconds: float = 2.0
    gap_skip_seconds: float = 3.0
    camera_order: Mapping[str, int] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        for name in ("min_shot_seconds", "gap_hold_seconds", "gap_skip_seconds"):
            value = getattr(self, name)
            if not value >= 0:  # also rejects NaN
                raise ValueError(f"{name} must be >= 0, got {value!r}")
        object.__setattr__(self, "camera_order", MappingProxyType(dict(self.camera_order)))

    @classmethod
    def from_config(cls, config: Config) -> PlannerParams:
        render = config.render
        return cls(
            min_shot_seconds=render.min_shot_seconds,
            gap_hold_seconds=render.gap_hold_seconds,
            gap_skip_seconds=render.gap_skip_seconds,
            camera_order={cam.key: cam.order for cam in config.cameras},
        )


@dataclass(slots=True)
class _Seg:
    """Working segment: ``camera`` (``None`` = idle) over ``[start, end)``.

    ``cut_before`` marks a jump forward in source time before this segment.
    """

    camera: str | None
    start: datetime
    end: datetime
    cut_before: bool = False


def plan_sequence(
    detections: Iterable[Detection], window: VisitWindow, params: PlannerParams
) -> list[Shot]:
    """Plan the single-view sequence for a visit. See the module docstring."""
    w_start = ensure_utc(window.start)
    w_end = ensure_utc(window.end)
    if w_end <= w_start:
        return []

    intervals = _clipped_intervals(detections, w_start, w_end)
    if not intervals:
        return []

    raw = _raw_segments(intervals, w_start, w_end, params.camera_order)
    filled = _fill_gaps(
        raw,
        hold=timedelta(seconds=params.gap_hold_seconds),
        skip=timedelta(seconds=params.gap_skip_seconds),
    )
    runs = _split_runs(filled)
    min_shot = timedelta(seconds=params.min_shot_seconds)
    shots: list[Shot] = []
    for run in runs:
        for seg in _absorb_short(run, min_shot):
            assert seg.camera is not None
            shots.append(Shot(seg.camera, seg.start, seg.end))
    return shots


def output_duration(shots: Sequence[Shot]) -> timedelta:
    """Length of the rendered sequence: the sum of the shot durations."""
    return sum((s.duration for s in shots), _ZERO)


def output_offsets(shots: Sequence[Shot]) -> list[timedelta]:
    """Output-time offset at which each shot starts (first is zero)."""
    offsets: list[timedelta] = []
    at = _ZERO
    for shot in shots:
        offsets.append(at)
        at += shot.duration
    return offsets


def shots_to_plan(shots: Iterable[Shot]) -> list[SequencePlanEntry]:
    """Shots as ``visit.json`` ``sequence_plan`` entries (same order)."""
    return [s.to_plan_entry() for s in shots]


def shots_from_plan(entries: Iterable[SequencePlanEntry]) -> list[Shot]:
    """Shots back from ``visit.json`` ``sequence_plan`` entries (same order)."""
    return [Shot.from_plan_entry(e) for e in entries]


# -- internals ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Interval:
    camera: str
    real_start: datetime  # unclipped detection start, used for "most recent"
    start: datetime  # clipped to the window
    end: datetime


def _clipped_intervals(
    detections: Iterable[Detection], w_start: datetime, w_end: datetime
) -> list[_Interval]:
    out: list[_Interval] = []
    for d in detections:
        real_start = ensure_utc(d.start)
        end = w_end if d.end is None else ensure_utc(d.end)
        start = max(real_start, w_start)
        end = min(end, w_end)
        if end > start:
            out.append(_Interval(d.camera_key, real_start, start, end))
    return out


def _raw_segments(
    intervals: list[_Interval],
    w_start: datetime,
    w_end: datetime,
    camera_order: Mapping[str, int],
) -> list[_Seg]:
    """Steps 1-3: the chosen camera (or idle) over the window, merged into segments."""

    def rank(iv: _Interval) -> tuple[timedelta, int, int, str]:
        order = camera_order.get(iv.camera)
        missing = 1 if order is None else 0
        # min() picks: latest real start, then lowest order, then lowest key.
        return (w_start - iv.real_start, missing, order or 0, iv.camera)

    bounds = sorted(
        {w_start, w_end, *(iv.start for iv in intervals), *(iv.end for iv in intervals)}
    )
    segs: list[_Seg] = []
    for a, b in zip(bounds, bounds[1:], strict=False):
        active = [iv for iv in intervals if iv.start <= a and iv.end >= b]
        camera = min(active, key=rank).camera if active else None
        if segs and segs[-1].camera == camera:
            segs[-1].end = b
        else:
            segs.append(_Seg(camera, a, b))
    return segs


def _fill_gaps(raw: list[_Seg], hold: timedelta, skip: timedelta) -> list[_Seg]:
    """Step 4: give idle time to a camera, cutting long idle stretches."""
    first_cam = next(s.camera for s in raw if s.camera is not None)
    out: list[_Seg] = []
    pending_cut = False
    for i, seg in enumerate(raw):
        if seg.camera is not None:
            out.append(_Seg(seg.camera, seg.start, seg.end, cut_before=pending_cut))
            pending_cut = False
            continue
        length = seg.end - seg.start
        if not out:  # leading idle time: shown on the first camera to become active
            out.append(_Seg(first_cam, seg.start, seg.end))
            continue
        prev_cam = out[-1].camera
        is_tail = i == len(raw) - 1
        if is_tail:
            kept = min(length, hold)
        elif length <= skip:
            kept = length
        else:
            kept = min(length, hold)
        if kept > _ZERO:
            out.append(_Seg(prev_cam, seg.start, seg.start + kept))
        if kept < length and not is_tail:
            pending_cut = True
    return out


def _split_runs(segs: list[_Seg]) -> list[list[_Seg]]:
    """Group segments into runs contiguous in source time, merging same-camera neighbours."""
    runs: list[list[_Seg]] = []
    for seg in segs:
        if not runs or seg.cut_before:
            runs.append([_Seg(seg.camera, seg.start, seg.end)])
            continue
        run = runs[-1]
        if run[-1].camera == seg.camera:
            run[-1].end = seg.end
        else:
            run.append(_Seg(seg.camera, seg.start, seg.end))
    return runs


def _absorb_short(run: list[_Seg], min_shot: timedelta) -> list[_Seg]:
    """Step 5 within one run: absorb shots shorter than ``min_shot`` into a neighbour."""
    shots = [_Seg(s.camera, s.start, s.end) for s in run]
    while len(shots) > 1:
        idx = next((i for i, s in enumerate(shots) if s.end - s.start < min_shot), None)
        if idx is None:
            break
        if idx == 0:
            nxt = shots[1]
            nxt.start = shots[0].start
            del shots[0]
        else:
            prev = shots[idx - 1]
            prev.end = shots[idx].end
            del shots[idx]
            # The absorbed shot's successor may now continue the same camera.
            if idx < len(shots) and shots[idx].camera == prev.camera:
                prev.end = shots[idx].end
                del shots[idx]
    return shots
