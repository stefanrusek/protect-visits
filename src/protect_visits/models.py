"""Domain types shared by every chunk (spec section 4.2).

All datetime fields are timezone-aware UTC: naive values are rejected and
aware values in other zones are converted. In JSON mode they serialize as
ISO 8601 UTC with ``Z`` (see :func:`protect_visits.timeutil.to_iso_z`).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, PlainSerializer

from .timeutil import ensure_utc, to_iso_z

__all__ = [
    "Detection",
    "DetectionSignal",
    "PlateRead",
    "ProtectCamera",
    "UtcDatetime",
    "Visit",
    "VisitState",
]

UtcDatetime = Annotated[
    datetime,
    AfterValidator(ensure_utc),
    PlainSerializer(to_iso_z, return_type=str, when_used="json"),
]
"""A datetime that is always aware UTC and serializes to ``...Z`` in JSON."""


class VisitState(StrEnum):
    OPEN = "open"
    CLOSED = "closed"  # grouped, waiting for settle_seconds
    EXPORTING = "exporting"
    RENDERING = "rendering"
    READY = "ready"
    FAILED = "failed"


class DetectionSignal(BaseModel):
    """A hint that a detection happened, from the webhook or the reconciler."""

    camera_protect_id: str
    event_id: str | None
    kind: str  # "vehicle", "person", "licensePlate", ...
    received_at: UtcDatetime
    source: Literal["webhook", "reconcile"]


class Detection(BaseModel):
    """A detection resolved from Protect."""

    event_id: str
    camera_key: str
    types: list[str]
    start: UtcDatetime
    end: UtcDatetime | None  # None while ongoing


class PlateRead(BaseModel):
    plate: str  # normalized: upper-case, spaces and dashes removed
    raw: str  # as Protect reported it
    camera_key: str
    event_id: str
    at: UtcDatetime | None
    confidence: int | None
    matched_name: str | None
    direction_hint: str  # copied from the camera's plate_direction at read time


class Visit(BaseModel):
    id: str  # ULID
    state: VisitState
    opened_at: UtcDatetime  # first detection start
    closed_at: UtcDatetime | None  # moment the grouper closed it
    start: UtcDatetime  # earliest detection start
    end: UtcDatetime | None  # latest detection end (or cap time)
    capped: bool
    detections: list[Detection]
    plates: list[PlateRead]
    error: str | None
    replayed: bool = False  # fed by ``protect-visits replay`` (C12), not live


class ProtectCamera(BaseModel):
    """A camera as Protect reports it (used by the gateway, spec 4.5)."""

    id: str
    name: str
