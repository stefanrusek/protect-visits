"""Protect gateway interface (spec 4.5).

C1 implements it with ``uiprotect`` (``UiprotectGateway``) and provides
``FakeProtectGateway`` in ``protect_visits.testing``. Everything else depends
only on this Protocol.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from .models import Detection, PlateRead, ProtectCamera

__all__ = ["ExportError", "ProtectCamera", "ProtectGateway"]


class ExportError(Exception):
    """A clip export from Protect failed or produced an unusable file."""


@runtime_checkable
class ProtectGateway(Protocol):
    async def connect(self) -> None:
        """Log in to Protect and load what the gateway needs (cameras, mapping)."""
        ...

    async def list_cameras(self) -> list[ProtectCamera]:
        """Every camera Protect knows about (id, name)."""
        ...

    async def get_event(self, event_id: str) -> Detection | None:
        """The detection for ``event_id``, or ``None`` if Protect has no such event."""
        ...

    async def list_events(
        self, start: datetime, end: datetime, camera_ids: set[str]
    ) -> list[Detection]:
        """Smart-detect events on ``camera_ids`` (Protect ids) between ``start`` and ``end``."""
        ...

    async def get_plate_reads(self, event_id: str) -> list[PlateRead]:
        """Every plate read attached to ``event_id``."""
        ...

    async def export_clip(
        self, camera_protect_id: str, start: datetime, end: datetime, dest: Path
    ) -> None:
        """Export recorded video to ``dest``. Raises :class:`ExportError` on failure."""
        ...
