"""Replay a past window (spec C12): the pieces shared by the CLI and the worker.

``protect-visits replay`` parses local wall-clock times (:func:`parse_local_time`),
checks the window (:data:`MAX_WINDOW`) and posts a :class:`ReplayRequest` to the
running worker's ``POST /admin/replay/<secret>`` (C2's app), which answers with
:func:`replay_answer`. Kept free of FastAPI and uvicorn so the CLI stays light.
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
    "ReplayRequest",
    "format_local",
    "parse_local_time",
    "replay_answer",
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
