"""``protect-visits check-protect --events``: list Protect's raw events for a window (spec C12c).

Read-only: it logs in, maps the configured cameras, asks Protect for every
``smartDetectZone``, ``smartDetectLine`` and ``smartDetectLoiterZone`` event
(plus ``motion`` with ``--motion``) in the window, with no smart-detect-type
filter, and prints one line per event in start order, then a count per type.

The CLI (``protect_visits.cli``) checks the window and the camera keys before
calling :func:`run`, so nothing here is reached with bad arguments.

Exit status: 0 on success (also with no events), 1 if login, the camera list,
the camera mapping or the event listing fails (stderr says which).
"""

from __future__ import annotations

import asyncio
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TextIO

from uiprotect.data.types import EventType

from ..config import Config
from ..replay import format_local
from .cameras import CameraMappingError
from .events import event_camera_id, get_field, ms_to_datetime
from .gateway import ProtectError, UiprotectGateway

__all__ = [
    "EXIT_FAILED",
    "SHORT_TYPES",
    "event_types",
    "list_window_events",
    "run",
]

EXIT_FAILED = 1
PROG = "protect-visits check-protect"

# Protect event type -> the short name printed for it, in the order types are listed.
SHORT_TYPES: dict[str, str] = {
    EventType.SMART_DETECT.value: "zone",
    EventType.SMART_DETECT_LINE.value: "line",
    EventType.SMART_DETECT_LOITER.value: "loiter",
    EventType.MOTION.value: "motion",
}


def event_types(*, motion: bool) -> list[EventType]:
    """The Protect event types asked for: zone, line and loiter, plus motion if asked."""
    types = [EventType.SMART_DETECT, EventType.SMART_DETECT_LINE, EventType.SMART_DETECT_LOITER]
    if motion:
        types.append(EventType.MOTION)
    return types


def run(
    config: Config,
    start: datetime,
    end: datetime,
    cameras: Sequence[str] | None,
    *,
    motion: bool = False,
) -> int:
    """CLI entry point: list the events on a fresh event loop."""
    return asyncio.run(list_window_events(config, start, end, cameras, motion=motion))


def _time(value: Any) -> datetime | None:
    try:
        return ms_to_datetime(value)
    except ValueError:
        return None


@dataclass(frozen=True)
class _Row:
    start: datetime | None
    end: datetime | None
    camera: str
    short_type: str
    smart_types: str
    event_id: str


def _row(raw: Mapping[str, Any], camera: str) -> _Row:
    types_raw = get_field(raw, "smartDetectTypes", "smart_detect_types") or []
    smart = [str(t) for t in types_raw] if isinstance(types_raw, list) else [str(types_raw)]
    event_type = str(raw.get("type") or "?")
    return _Row(
        start=_time(raw.get("start")),
        end=_time(raw.get("end")),
        camera=camera,
        short_type=SHORT_TYPES.get(event_type, event_type),
        smart_types=",".join(t for t in smart if t) or "-",
        event_id=str(raw.get("id") or "-"),
    )


def _fail(err: TextIO, what: str, exc: BaseException) -> int:
    print(f"{PROG}: {what} failed: {exc}", file=err)
    return EXIT_FAILED


async def list_window_events(
    config: Config,
    start: datetime,
    end: datetime,
    cameras: Sequence[str] | None,
    *,
    motion: bool = False,
    gateway: UiprotectGateway | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """List Protect's raw events in ``[start, end]`` (UTC) and print them.

    ``cameras`` are configured camera keys (already checked), or ``None`` for every
    camera, configured or not. Returns the exit status.
    """
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    gw = gateway if gateway is not None else UiprotectGateway(config)
    try:
        return await _list(config, gw, start, end, cameras, motion, out, err)
    finally:
        await gw.close()


async def _list(
    config: Config,
    gw: UiprotectGateway,
    start: datetime,
    end: datetime,
    cameras: Sequence[str] | None,
    motion: bool,
    out: TextIO,
    err: TextIO,
) -> int:
    try:
        await gw.login()
    except ProtectError as exc:
        return _fail(err, "login", exc)
    try:
        protect_cameras = await gw.list_cameras()
    except ProtectError as exc:
        return _fail(err, "listing Protect cameras", exc)
    try:
        cmap = gw.apply_camera_list(protect_cameras)
    except CameraMappingError as exc:
        return _fail(err, "mapping the configured cameras", exc)

    types = event_types(motion=motion)
    try:
        raws = await gw.list_events_raw_of_types(start, end, types)
    except ProtectError as exc:
        return _fail(err, "listing Protect events", exc)

    names = {pc.id: pc.name for pc in protect_cameras}
    wanted = {cmap.protect_id(k) for k in cameras} if cameras is not None else None
    rows: list[_Row] = []
    for raw in raws:
        camera_id = event_camera_id(raw)
        if wanted is not None and camera_id not in wanted:
            continue
        key = cmap.key_for(camera_id) if camera_id else None
        if key is not None:
            camera = key
        else:
            camera = f"{names.get(camera_id or '') or camera_id or '?'} (not configured)"
        rows.append(_row(raw, camera))
    rows.sort(key=lambda r: (r.start is None, r.start or start, r.event_id))

    tz = config.render.tz
    short_names = [SHORT_TYPES[t.value] for t in types]
    print(
        f"Protect events from {format_local(start, tz)} to {format_local(end, tz)} "
        f"({tz.key}), cameras: {', '.join(cameras) if cameras is not None else 'all'}, "
        f"types: {', '.join(short_names)}",
        file=out,
    )
    if not rows:
        print("No events found in this window.", file=out)
        return 0

    camera_width = max(len(r.camera) for r in rows)
    smart_width = max(len(r.smart_types) for r in rows)
    for r in rows:
        start_text = format_local(r.start, tz) if r.start else "-"
        end_text = format_local(r.end, tz) if r.end else "ongoing"
        duration = (
            f"{(r.end - r.start).total_seconds():.1f}" if r.start is not None and r.end else "-"
        )
        line = (
            f"{start_text:<19}  {end_text:<19}  {duration:>7}  {r.camera:<{camera_width}}  "
            f"{r.short_type:<6}  {r.smart_types:<{smart_width}}  {r.event_id}"
        )
        print(line, file=out)

    counts = Counter(r.short_type for r in rows)
    order = short_names + sorted(t for t in counts if t not in short_names)
    summary = ", ".join(f"{t} {counts.get(t, 0)}" for t in order)
    print(f"{len(rows)} event(s): {summary}", file=out)
    return 0
