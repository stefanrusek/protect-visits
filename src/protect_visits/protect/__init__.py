"""UniFi Protect integration (spec C1).

- :mod:`.gateway`: ``UiprotectGateway``, the real gateway (imports ``uiprotect``).
- :mod:`.cameras`: ``map_cameras`` / ``CameraMap`` (configured key <-> Protect id).
- :mod:`.events`: parsing raw private-API event payloads into ``Detection``.
- :mod:`.plates`: ``extract_plate_reads`` and ``normalize_plate``.
- :mod:`.probe`: ``probe_video_duration`` (ffprobe check of a clip).
- :mod:`.check`: ``protect-visits check-protect``.

This package module imports nothing heavy; import ``UiprotectGateway`` from
``protect_visits.protect.gateway``.
"""

from __future__ import annotations

from .cameras import CameraMap, CameraMappingError, map_cameras
from .events import detection_from_raw
from .plates import extract_plate_reads, normalize_plate

__all__ = [
    "CameraMap",
    "CameraMappingError",
    "detection_from_raw",
    "extract_plate_reads",
    "map_cameras",
    "normalize_plate",
]
