"""Parsing of Protect private-API event payloads (spec 3.3).

Events come from ``GET /proxy/protect/api/events/<id>`` and
``GET /proxy/protect/api/events`` as camelCase JSON. Times are milliseconds
since the Unix epoch. Parsing is tolerant: unknown fields are ignored and the
snake_case spelling ``uiprotect`` models use is accepted as well.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ..models import Detection
from ..timeutil import parse_iso

__all__ = [
    "EVENT_ID_RE",
    "SMART_DETECT_EVENT_TYPES",
    "detection_from_raw",
    "event_camera_id",
    "get_field",
    "is_smart_detect_event",
    "ms_to_datetime",
]

# Protect event types for object (not audio) smart detections.
SMART_DETECT_EVENT_TYPES = ("smartDetectZone", "smartDetectLine", "smartDetectLoiterZone")

# Protect ids are 24 hex characters; allow a little more so fixtures and the fake
# gateway can use readable ids, but nothing that could change a URL path.
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def get_field(obj: Mapping[str, Any], camel: str, snake: str | None = None) -> Any:
    """``obj[camel]``, else ``obj[snake]``, else ``None``."""
    if camel in obj:
        return obj[camel]
    if snake is not None and snake in obj:
        return obj[snake]
    return None


def ms_to_datetime(value: Any) -> datetime | None:
    """Protect time (epoch ms, or ISO 8601 string) to aware UTC; ``None`` stays ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if re.fullmatch(r"-?\d+(\.\d+)?", text):
            return datetime.fromtimestamp(float(text) / 1000, tz=UTC)
        try:
            return parse_iso(text)
        except ValueError:
            return parse_iso(text + "Z")
    raise ValueError(f"unrecognized Protect time value: {value!r}")


def event_camera_id(raw: Mapping[str, Any]) -> str | None:
    """The Protect camera id of an event (``camera``, or ``cameraId``/``camera_id``)."""
    value = get_field(raw, "camera", "camera_id")
    if value is None:
        value = raw.get("cameraId")
    if isinstance(value, Mapping):  # some payloads embed the camera object
        value = value.get("id")
    return str(value) if value else None


def is_smart_detect_event(raw: Mapping[str, Any]) -> bool:
    return raw.get("type") in SMART_DETECT_EVENT_TYPES


def detection_from_raw(raw: Mapping[str, Any], camera_key: str) -> Detection:
    """Turn one raw event into a :class:`Detection` for ``camera_key``.

    ``end`` is ``None`` while Protect still reports the detection as ongoing.
    Raises ``ValueError`` if the event has no id or start time.
    """
    event_id = raw.get("id")
    if not event_id:
        raise ValueError("Protect event has no id")
    start = ms_to_datetime(raw.get("start"))
    if start is None:
        raise ValueError(f"Protect event {event_id} has no start time")
    end = ms_to_datetime(raw.get("end"))
    types_raw = get_field(raw, "smartDetectTypes", "smart_detect_types") or []
    types: list[str] = []
    for t in types_raw:
        name = str(t)
        if name and name not in types:
            types.append(name)
    return Detection(
        event_id=str(event_id), camera_key=camera_key, types=types, start=start, end=end
    )
