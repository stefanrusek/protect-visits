"""Replay a past window (spec C12): the pieces shared by the CLI and the worker.

``protect-visits replay`` and the web app's ``POST /api/replay`` (C12b) parse
local wall-clock times and check the window (:func:`parse_window`, using
:func:`parse_local_time` and :data:`MAX_WINDOW`) and the camera keys
(:func:`check_cameras`), then post a :class:`ReplayRequest` body
(:func:`replay_body`) to the running worker's ``POST /admin/replay/<secret>``
(C2's app), which answers with :func:`replay_answer`. Kept free of FastAPI and
uvicorn so the CLI stays light.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from .models import Detection, UtcDatetime
from .timeutil import to_iso_z

__all__ = [
    "BUSY_DETAIL",
    "MAX_WINDOW",
    "REPLAY_PATH",
    "ReplayInputError",
    "ReplayRequest",
    "check_cameras",
    "format_local",
    "parse_local_time",
    "parse_window",
    "replay_answer",
    "replay_body",
]

REPLAY_PATH = "/admin/replay/{secret}"
MAX_WINDOW = timedelta(hours=6)
BUSY_DETAIL = (
    "A visit is open right now, and past detections cannot join a live visit. "
    "Try again in a minute."
)

_LOCAL_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S")


class ReplayRequest(BaseModel):
    """The JSON body of ``POST /admin/replay/<secret>``.

    ``{"from": ISO-UTC, "to": ISO-UTC, "cameras": [keys] or null, "dry_run": bool}``.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    start: UtcDatetime = Field(alias="from")
    end: UtcDatetime = Field(alias="to")
    cameras: list[str] | None = None
    dry_run: bool = False


def parse_local_time(text: str, tz: ZoneInfo) -> datetime:
    """``YYYY-MM-DD HH:MM[:SS]`` (or with ``T``) as wall-clock time in ``tz``, returned in UTC.

    Raises ``ValueError`` with a readable message.
    """
    value = text.strip()
    if len(value) > 10 and value[10] in "Tt":
        value = value[:10] + " " + value[11:]
    for fmt in _LOCAL_FORMATS:
        try:
            naive = datetime.strptime(value, fmt)
        except ValueError:
            continue
        return naive.replace(tzinfo=tz).astimezone(UTC)
    raise ValueError(f"{text!r} is not a time like 2026-12-16 14:05 (seconds optional)")


class ReplayInputError(ValueError):
    """A replay request that is refused before anything is sent (the message says why)."""


def parse_window(
    start_text: str, end_text: str, tz: ZoneInfo, *, labels: tuple[str, str] = ("--from", "--to")
) -> tuple[datetime, datetime]:
    """Both ends of a replay window as UTC, checked: ``to`` after ``from``, at most
    :data:`MAX_WINDOW` long.

    ``labels`` name the two inputs in messages (the CLI's options, or the web form's
    fields). Raises :class:`ReplayInputError`.
    """
    start_label, end_label = labels
    try:
        start = parse_local_time(start_text, tz)
    except ValueError as exc:
        raise ReplayInputError(f"{start_label}: {exc}") from None
    try:
        end = parse_local_time(end_text, tz)
    except ValueError as exc:
        raise ReplayInputError(f"{end_label}: {exc}") from None
    if end <= start:
        raise ReplayInputError(f"{end_label} must be after {start_label}")
    if end - start > MAX_WINDOW:
        hours = MAX_WINDOW.total_seconds() / 3600
        raise ReplayInputError(f"the window is longer than {hours:g} hours; replay a shorter one")
    return start, end


def check_cameras(requested: Sequence[str] | None, known: Sequence[str]) -> list[str] | None:
    """The chosen camera keys without repeats, or ``None`` (every camera) when ``None``.

    ``known`` are the configured keys. Raises :class:`ReplayInputError` for an empty
    choice or an unknown key.
    """
    if requested is None:
        return None
    if not requested:
        raise ReplayInputError("no camera chosen; pick at least one")
    unknown = [k for k in requested if k not in known]
    if unknown:
        raise ReplayInputError(
            f"unknown camera key(s): {', '.join(unknown)} (configured: {', '.join(known)})"
        )
    return list(dict.fromkeys(requested))


def replay_body(
    start: datetime, end: datetime, cameras: Sequence[str] | None, *, dry_run: bool
) -> dict[str, object]:
    """The JSON body of ``POST /admin/replay/<secret>`` (a :class:`ReplayRequest`)."""
    return {
        "from": to_iso_z(start),
        "to": to_iso_z(end),
        "cameras": None if cameras is None else list(cameras),
        "dry_run": dry_run,
    }


def format_local(dt: datetime, tz: ZoneInfo) -> str:
    """``YYYY-MM-DD HH:MM:SS`` in ``tz``."""
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def replay_answer(
    detections: Sequence[Detection], skipped: int, *, dry_run: bool, tz: ZoneInfo
) -> dict[str, object]:
    """The worker's JSON answer: what was fed (or would be, with ``dry_run``) and the counts."""
    return {
        "dry_run": dry_run,
        "fed": 0 if dry_run else len(detections),
        "skipped": skipped,
        "timezone": tz.key,
        "detections": [
            {
                "camera_key": d.camera_key,
                "start": to_iso_z(d.start),
                "local_start": format_local(d.start, tz),
                "types": list(d.types),
                "event_id": d.event_id,
            }
            for d in detections
        ],
    }
