"""``UiprotectGateway``: the real Protect gateway (spec 3, 4.5, C1).

It logs in to the UNVR's private API as a local Protect user through
``uiprotect.ProtectApiClient`` and uses only these calls:

- ``authenticate()``: log in (again after a 401).
- ``api_request_obj("bootstrap")``: camera ids and names.
- ``api_request_obj("events/<id>")``: one raw event (the same request as
  ``ProtectApiClient.get_event``, without converting it to a model, so field
  paths that uiprotect does not model survive).
- ``get_events_raw(start=, end=, types=[...])``: events in a window (smart detect
  zone and line for the worker; any given types for ``check-protect --events``).
- ``get_camera_video(camera_id, start, end, output_file=...)``: ``video/export``.

A request that fails with 401/403 (``NotAuthorized``) logs in again and is
retried once. ``uiprotect`` already does this for most private requests, but not
for ``video/export``, which is sent without its auth check.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar, cast

from uiprotect.data.types import EventType
from uiprotect.exceptions import BadRequest, NotAuthorized, UnifiProtectError

from ..config import Config
from ..gateway import ExportError
from ..models import Detection, PlateRead, ProtectCamera
from .cameras import CameraMap, CameraMappingError, map_cameras
from .events import (
    EVENT_ID_RE,
    detection_from_raw,
    event_camera_id,
    is_smart_detect_event,
)
from .plates import extract_plate_reads
from .probe import probe_video_duration

__all__ = [
    "CameraMappingError",
    "ProtectClient",
    "ProtectError",
    "UiprotectGateway",
    "export_part_path",
    "make_client",
]

log = logging.getLogger(__name__)

T = TypeVar("T")

SMART_DETECT_TYPES = [EventType.SMART_DETECT, EventType.SMART_DETECT_LINE]


class ProtectError(Exception):
    """Protect could not be reached or refused a request (not an export)."""


class ProtectClient(Protocol):
    """The part of ``uiprotect.ProtectApiClient`` the gateway uses (mocked in tests)."""

    async def authenticate(self) -> None: ...

    async def api_request_obj(self, url: str, **kwargs: Any) -> dict[str, Any]: ...

    async def get_events_raw(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
        types: list[Any] | None = None,
        smart_detect_types: list[Any] | None = None,
        sorting: Literal["asc", "desc"] = "asc",
    ) -> list[dict[str, Any]]: ...

    async def get_camera_video(
        self,
        camera_id: str,
        start: datetime,
        end: datetime,
        *,
        output_file: Path | None = None,
    ) -> bytes | None: ...

    async def close_session(self) -> None: ...


def make_client(config: Config) -> ProtectClient:
    """A ``uiprotect`` client for the configured local Protect user (no stored sessions)."""
    from uiprotect import ProtectApiClient

    p = config.protect
    client = ProtectApiClient(
        p.host,
        p.port,
        p.username,
        p.password,
        verify_ssl=p.verify_ssl,
        store_sessions=False,
        ignore_stats=True,
    )
    return cast(ProtectClient, client)


def export_part_path(dest: Path) -> Path:
    """Where an export is streamed before it is checked and renamed to ``dest``."""
    return dest.with_suffix(".part")


class UiprotectGateway:
    """Implements :class:`protect_visits.gateway.ProtectGateway` against a real UNVR."""

    def __init__(
        self,
        config: Config,
        *,
        client: ProtectClient | None = None,
        export_timeout_seconds: float = 900.0,
        ffprobe: str = "ffprobe",
    ) -> None:
        self._config = config
        self._client: ProtectClient = client if client is not None else make_client(config)
        self._export_timeout = export_timeout_seconds
        self._ffprobe = ffprobe
        self._camera_map: CameraMap | None = None

    # -- lifecycle -------------------------------------------------------

    async def connect(self) -> None:
        """Log in and map every configured camera to its Protect id.

        Raises :class:`ProtectError` if login fails and
        :class:`~protect_visits.protect.cameras.CameraMappingError` if a configured
        camera is missing (the message lists Protect's camera names).
        """
        await self.login()
        self.apply_camera_list(await self.list_cameras())

    async def login(self) -> None:
        """Log in as the configured local Protect user (:class:`ProtectError` on failure)."""
        try:
            await self._client.authenticate()
        except UnifiProtectError as exc:
            raise ProtectError(
                f"login to Protect at {self._config.protect.host} as "
                f"{self._config.protect.username!r} failed: {exc}"
            ) from exc

    def apply_camera_list(self, cameras: list[ProtectCamera]) -> CameraMap:
        """Map the configured cameras onto ``cameras`` (raises ``CameraMappingError``)."""
        self._camera_map = map_cameras(self._config.cameras_by_order, cameras)
        log.info("mapped Protect cameras", extra={"cameras": dict(self._camera_map.key_to_id)})
        return self._camera_map

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self._client.close_session()

    @property
    def camera_map(self) -> CameraMap:
        if self._camera_map is None:
            raise ProtectError("gateway is not connected (call connect() first)")
        return self._camera_map

    # -- helpers ---------------------------------------------------------

    async def _with_reauth(self, op: Callable[[], Awaitable[T]]) -> T:
        """Run ``op``; on 401/403 log in again and run it once more."""
        try:
            return await op()
        except NotAuthorized as exc:
            log.info("Protect refused the session, logging in again", extra={"error": str(exc)})
            await self._client.authenticate()
            return await op()

    async def _request(self, op: Callable[[], Awaitable[T]], what: str) -> T:
        try:
            return await self._with_reauth(op)
        except UnifiProtectError as exc:
            raise ProtectError(f"{what} failed: {exc}") from exc

    # -- ProtectGateway --------------------------------------------------

    async def list_cameras(self) -> list[ProtectCamera]:
        bootstrap = await self._request(
            lambda: self._client.api_request_obj("bootstrap"), "reading Protect cameras"
        )
        cameras: list[ProtectCamera] = []
        for raw in bootstrap.get("cameras") or []:
            if isinstance(raw, Mapping) and raw.get("id"):
                cameras.append(ProtectCamera(id=str(raw["id"]), name=str(raw.get("name") or "")))
        return cameras

    async def get_event_raw(self, event_id: str) -> dict[str, Any] | None:
        """The raw private-API event, or ``None`` if Protect has no such event."""
        if not EVENT_ID_RE.fullmatch(event_id):
            log.warning("ignoring malformed event id", extra={"event_id": event_id[:80]})
            return None
        try:
            return await self._with_reauth(
                lambda: self._client.api_request_obj(f"events/{event_id}")
            )
        except NotAuthorized as exc:
            raise ProtectError(f"reading event {event_id} failed: {exc}") from exc
        except BadRequest as exc:  # 404 and other 4xx: no such event
            log.debug("event not found", extra={"event_id": event_id, "error": str(exc)})
            return None
        except UnifiProtectError as exc:
            raise ProtectError(f"reading event {event_id} failed: {exc}") from exc

    async def get_event(self, event_id: str) -> Detection | None:
        raw = await self.get_event_raw(event_id)
        if raw is None:
            return None
        camera_id = event_camera_id(raw)
        key = self.camera_map.key_for(camera_id) if camera_id else None
        if key is None:
            log.debug(
                "event is not on an in-scope camera",
                extra={"event_id": event_id, "camera_id": camera_id},
            )
            return None
        try:
            return detection_from_raw(raw, key)
        except ValueError as exc:
            raise ProtectError(f"event {event_id} could not be parsed: {exc}") from exc

    async def list_events_raw(
        self,
        start: datetime,
        end: datetime,
        *,
        limit: int | None = None,
        sorting: Literal["asc", "desc"] = "asc",
        smart_detect_types: list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Raw smart-detect events (zone and line) between ``start`` and ``end``."""
        return await self._request(
            lambda: self._client.get_events_raw(
                start=start,
                end=end,
                limit=limit,
                types=list(SMART_DETECT_TYPES),
                smart_detect_types=smart_detect_types,
                sorting=sorting,
            ),
            "listing Protect events",
        )

    async def list_events_raw_of_types(
        self,
        start: datetime,
        end: datetime,
        types: Sequence[EventType],
        *,
        limit: int | None = None,
        sorting: Literal["asc", "desc"] = "asc",
    ) -> list[dict[str, Any]]:
        """Raw events of the given Protect event ``types`` between ``start`` and ``end``.

        Unlike :meth:`list_events_raw`, the caller picks the event types (for example
        ``EventType.SMART_DETECT_LOITER`` or ``EventType.MOTION``), and there is no
        smart-detect-type filter. Used by ``check-protect --events`` (spec C12c).
        """
        return await self._request(
            lambda: self._client.get_events_raw(
                start=start,
                end=end,
                limit=limit,
                types=list(types),
                sorting=sorting,
            ),
            "listing Protect events",
        )

    async def list_events(
        self, start: datetime, end: datetime, camera_ids: set[str]
    ) -> list[Detection]:
        raws = await self.list_events_raw(start, end)
        cmap = self.camera_map
        out: list[Detection] = []
        for raw in raws:
            if not is_smart_detect_event(raw):
                continue
            camera_id = event_camera_id(raw)
            if camera_id is None or camera_id not in camera_ids:
                continue
            key = cmap.key_for(camera_id)
            if key is None:
                continue
            try:
                out.append(detection_from_raw(raw, key))
            except ValueError as exc:
                log.warning("skipping unparsable event", extra={"error": str(exc)})
        out.sort(key=lambda d: (d.start, d.event_id))
        return out

    async def get_plate_reads(self, event_id: str) -> list[PlateRead]:
        raw = await self.get_event_raw(event_id)
        if raw is None:
            return []
        camera_id = event_camera_id(raw)
        key = self.camera_map.key_for(camera_id) if camera_id else None
        if key is None:
            return []
        return extract_plate_reads(raw, self.camera_map.camera(key))

    async def export_clip(
        self, camera_protect_id: str, start: datetime, end: datetime, dest: Path
    ) -> None:
        """Export ``[start, end]`` via ``video/export`` to ``dest``.

        Streams to ``dest.with_suffix(".part")``, checks the file with ffprobe,
        then renames it to ``dest``. Any failure raises :class:`ExportError` and
        leaves neither file behind.
        """
        if end <= start:
            raise ExportError(f"export window is empty ({start} to {end})")
        part = export_part_path(dest)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            part.unlink(missing_ok=True)
            try:
                async with asyncio.timeout(self._export_timeout):
                    await self._with_reauth(
                        lambda: self._client.get_camera_video(
                            camera_protect_id, start, end, output_file=part
                        )
                    )
            except TimeoutError as exc:
                raise ExportError(
                    f"export from camera {camera_protect_id} timed out after "
                    f"{self._export_timeout:g} s"
                ) from exc
            except NotAuthorized as exc:
                raise ExportError(
                    f"Protect refused the export from camera {camera_protect_id} "
                    f"(the Protect user's role may not allow export): {exc}"
                ) from exc
            except ExportError:
                raise
            except Exception as exc:
                raise ExportError(f"export from camera {camera_protect_id} failed: {exc}") from exc
            if not part.exists():
                raise ExportError(f"export from camera {camera_protect_id} wrote no file")
            await probe_video_duration(part, ffprobe=self._ffprobe)
            os.replace(part, dest)
        except BaseException:
            with contextlib.suppress(OSError):
                part.unlink(missing_ok=True)
            raise
