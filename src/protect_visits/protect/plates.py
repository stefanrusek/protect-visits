"""License plate reads from Protect events (spec 3.3).

A plate read is a ``metadata.detectedThumbnails[]`` entry whose ``type`` is
``vehicle`` or ``licensePlate`` and whose ``name`` is set. ``group.matchedName``
is the label Protect matched the plate to, if any. These field paths are
reconstructed from ``uiprotect``'s models (``EventDetectedThumbnail``) and must be
confirmed against the UNVR with ``protect-visits check-protect``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from ..config import CameraConfig
from ..models import PlateRead
from .events import get_field, ms_to_datetime

__all__ = ["PLATE_THUMBNAIL_TYPES", "extract_plate_reads", "normalize_plate"]

PLATE_THUMBNAIL_TYPES = frozenset({"vehicle", "licensePlate"})

_STRIP_RE = re.compile(r"[\s\-]+")


def normalize_plate(raw: str) -> str:
    """Upper-case with whitespace and dashes removed: ``"abc-123"`` -> ``"ABC123"``."""
    return _STRIP_RE.sub("", raw).upper()


def _confidence(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value)
    if isinstance(value, str):
        try:
            return round(float(value))
        except ValueError:
            return None
    return None


def _matched_name(thumb: Mapping[str, Any]) -> str | None:
    group = thumb.get("group")
    if not isinstance(group, Mapping):
        return None
    name = get_field(group, "matchedName", "matched_name")
    if not isinstance(name, str) or not name.strip():
        return None
    return name


def extract_plate_reads(event_raw: Mapping[str, Any], camera: CameraConfig) -> list[PlateRead]:
    """Every plate read in one raw event, for the configured ``camera``.

    One read per distinct normalized plate per event: when Protect reports the
    same plate on more than one thumbnail (for example on both the ``vehicle``
    and the ``licensePlate`` thumbnail), the entry with the highest confidence
    is kept. Order follows the first appearance in the payload.
    ``direction_hint`` is copied from the camera's ``plate_direction``.
    """
    event_id = str(event_raw.get("id") or "")
    metadata = event_raw.get("metadata")
    if not isinstance(metadata, Mapping):
        return []
    thumbs = get_field(metadata, "detectedThumbnails", "detected_thumbnails")
    if not isinstance(thumbs, list):
        return []

    reads: dict[str, PlateRead] = {}
    for thumb in thumbs:
        if not isinstance(thumb, Mapping):
            continue
        if thumb.get("type") not in PLATE_THUMBNAIL_TYPES:
            continue
        raw_name = thumb.get("name")
        if not isinstance(raw_name, str):
            continue
        plate = normalize_plate(raw_name)
        if not plate:
            continue
        try:
            at = ms_to_datetime(get_field(thumb, "clockBestWall", "clock_best_wall"))
        except ValueError:
            at = None
        read = PlateRead(
            plate=plate,
            raw=raw_name,
            camera_key=camera.key,
            event_id=event_id,
            at=at,
            confidence=_confidence(thumb.get("confidence")),
            matched_name=_matched_name(thumb),
            direction_hint=camera.plate_direction.value,
        )
        previous = reads.get(plate)
        if previous is None:
            reads[plate] = read
        elif (read.confidence or -1) > (previous.confidence or -1):
            # keep the position of the first appearance, the better read's values
            reads[plate] = read
    return list(reads.values())
