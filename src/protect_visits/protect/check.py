"""``protect-visits check-protect``: a manual check against the real UNVR (spec C1, 4).

Steps, in order (a failed login stops the rest):

1. Log in as the configured local Protect user.
2. List every camera Protect has.
3. Map the configured cameras to Protect cameras by name.
4. Fetch the most recent vehicle event (last 7 days, preferring configured
   cameras), print its fields, the
   field paths of its payload, and any plate reads found in it.
5. Export a 10-second clip from the gate camera (the camera with key ``gate``,
   else the first configured camera) to a temporary file and probe it.

The report goes to stdout; the exit status is 0 when every step passed, else 1.
Paste the output into the pull request that closes C1 (spec C1, acceptance 4).
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from collections.abc import Iterator, Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any, TextIO

from ..config import CameraConfig, Config
from ..gateway import ExportError
from ..timeutil import to_iso_z, utc_now
from .cameras import CameraMappingError
from .events import detection_from_raw, event_camera_id, get_field, ms_to_datetime
from .gateway import ProtectError, UiprotectGateway
from .plates import extract_plate_reads
from .probe import probe_video_duration

__all__ = ["CLIP_SECONDS", "run", "run_check"]

CLIP_SECONDS = 10.0
CLIP_END_AGO_SECONDS = 30.0  # export footage that Protect has certainly written
EVENT_LOOKBACK = timedelta(days=7)


def run(config: Config) -> int:
    """CLI entry point: run the check on a fresh event loop."""
    return asyncio.run(run_check(config))


def _flatten(value: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(value, Mapping):
        if not value and prefix:
            yield prefix, {}
        for k, v in value.items():
            yield from _flatten(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(value, list):
        if not value:
            yield prefix, []
        for i, v in enumerate(value):
            yield from _flatten(v, f"{prefix}[{i}]")
    else:
        yield prefix, value


def _short(value: Any, limit: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _gate_camera(config: Config) -> CameraConfig:
    cams = config.cameras_by_order
    for cam in cams:
        if cam.key == "gate":
            return cam
    return cams[0]


class _Report:
    def __init__(self, out: TextIO) -> None:
        self.out = out
        self.failed = 0

    def line(self, text: str = "") -> None:
        print(text, file=self.out)

    def ok(self, text: str) -> None:
        self.line(f"[ OK ] {text}")

    def fail(self, text: str) -> None:
        self.failed += 1
        self.line(f"[FAIL] {text}")

    def info(self, text: str) -> None:
        self.line(f"       {text}")


async def run_check(
    config: Config,
    *,
    gateway: UiprotectGateway | None = None,
    out: TextIO | None = None,
) -> int:
    """Run every check and print the report. Returns the exit status."""
    rep = _Report(out if out is not None else sys.stdout)
    gw = gateway if gateway is not None else UiprotectGateway(config)
    p = config.protect
    rep.line(f"check-protect: Protect at {p.host}:{p.port}, user {p.username!r}")
    try:
        return await _run_steps(config, gw, rep)
    finally:
        await gw.close()


async def _run_steps(config: Config, gw: UiprotectGateway, rep: _Report) -> int:
    p = config.protect

    # 1. login
    try:
        await gw.login()
    except ProtectError as exc:
        rep.fail(f"login as {p.username!r}: {exc}")
        rep.line("FAILED: cannot continue without a login")
        return 1
    rep.ok(f"logged in as {p.username!r}")

    # 2. cameras
    try:
        cameras = await gw.list_cameras()
    except ProtectError as exc:
        rep.fail(f"list cameras: {exc}")
        rep.line("FAILED: cannot continue without the camera list")
        return 1
    rep.ok(f"Protect has {len(cameras)} cameras")
    for pc in sorted(cameras, key=lambda c: c.name.casefold()):
        rep.info(f"{pc.name!r}  id={pc.id}")

    # 3. mapping
    try:
        cmap = gw.apply_camera_list(cameras)
    except CameraMappingError as exc:
        rep.fail(f"map configured cameras: {exc}")
        rep.line("FAILED: fix PV_CAMERAS (or the camera names in Protect) and run again")
        return 1
    rep.ok(f"mapped {len(cmap.key_to_id)} configured cameras")
    for cam in config.cameras_by_order:
        rep.info(
            f"{cam.key}: {cam.protect_name!r} -> {cmap.protect_id(cam.key)}"
            f"  (plate direction {cam.plate_direction.value})"
        )

    # 4. last vehicle event and its plate reads
    try:
        await _check_last_vehicle_event(config, gw, rep)
    except Exception as exc:  # report, then go on to the export check
        rep.fail(f"last vehicle event: unexpected error: {exc!r}")

    # 5. export
    try:
        await _check_export(config, gw, rep)
    except Exception as exc:
        rep.fail(f"export: unexpected error: {exc!r}")

    rep.line()
    if rep.failed:
        rep.line(f"FAILED: {rep.failed} check(s) failed")
        return 1
    rep.line("PASSED: every check passed")
    return 0


async def _check_last_vehicle_event(config: Config, gw: UiprotectGateway, rep: _Report) -> None:
    from uiprotect.data.types import SmartDetectObjectType

    now = utc_now()
    try:
        raws = await gw.list_events_raw(
            now - EVENT_LOOKBACK,
            now,
            limit=50,
            sorting="desc",
            smart_detect_types=[SmartDetectObjectType.VEHICLE],
        )
    except ProtectError as exc:
        rep.fail(f"list recent vehicle events: {exc}")
        return
    vehicle = [
        r
        for r in raws
        if "vehicle" in (get_field(r, "smartDetectTypes", "smart_detect_types") or [])
        and r.get("start") is not None
    ]
    if not vehicle:
        rep.fail(f"no vehicle event in the last {EVENT_LOOKBACK.days} days")
        return
    # Prefer the newest event on a configured camera; else the newest of all.
    in_scope = [r for r in vehicle if gw.camera_map.key_for(event_camera_id(r) or "") is not None]
    newest = max(in_scope or vehicle, key=lambda r: ms_to_datetime(r.get("start")) or now)
    event_id = str(newest.get("id"))
    # Fetch it on its own as well: that is the request the worker uses.
    try:
        raw = await gw.get_event_raw(event_id)
    except ProtectError as exc:
        rep.fail(f"get event {event_id}: {exc}")
        return
    if raw is None:
        rep.fail(f"get event {event_id}: Protect says it does not exist")
        return

    cmap = gw.camera_map
    camera_id = event_camera_id(raw)
    key = cmap.key_for(camera_id) if camera_id else None
    try:
        det = detection_from_raw(raw, key or "(not in scope)")
    except ValueError as exc:
        rep.fail(f"event {event_id} could not be parsed: {exc}")
        return
    rep.ok(f"last vehicle event {event_id}")
    rep.info(f"camera: {camera_id} ({key or 'not a configured camera'})")
    rep.info(f"type: {raw.get('type')}  smart detect types: {', '.join(det.types) or '-'}")
    rep.info(
        f"start: {to_iso_z(det.start)}  end: {to_iso_z(det.end) if det.end else 'null (ongoing)'}"
    )

    metadata = raw.get("metadata")
    thumbs = (
        get_field(metadata, "detectedThumbnails", "detected_thumbnails")
        if isinstance(metadata, Mapping)
        else None
    )
    if isinstance(thumbs, list) and thumbs:
        rep.info(f"metadata.detectedThumbnails: {len(thumbs)} entries")
        for i, thumb in enumerate(thumbs):
            if not isinstance(thumb, Mapping):
                continue
            group = thumb.get("group")
            matched = (
                get_field(group, "matchedName", "matched_name")
                if isinstance(group, Mapping)
                else None
            )
            attrs = thumb.get("attributes")
            attr_keys = ", ".join(sorted(attrs)) if isinstance(attrs, Mapping) else "-"
            rep.info(
                f"  [{i}] type={thumb.get('type')!r} name={thumb.get('name')!r} "
                f"confidence={thumb.get('confidence')!r} "
                f"clockBestWall={get_field(thumb, 'clockBestWall', 'clock_best_wall')!r} "
                f"group.matchedName={matched!r} attributes: {attr_keys}"
            )
    else:
        rep.info("metadata.detectedThumbnails: none")

    rep.info("payload field paths (to confirm where plate text appears):")
    for path, value in _flatten(raw):
        rep.info(f"  {path} = {_short(value)}")

    if key is not None:
        reads = extract_plate_reads(raw, cmap.camera(key))
    else:
        # Out of scope, but still show what extraction finds.
        fallback = config.cameras_by_order[0]
        reads = extract_plate_reads(raw, fallback)
    if reads:
        rep.ok(f"{len(reads)} plate read(s) extracted")
        for read in reads:
            rep.info(
                f"{read.plate} (raw {read.raw!r}) confidence={read.confidence} "
                f"at={to_iso_z(read.at) if read.at else '-'} matched={read.matched_name!r}"
            )
    else:
        rep.info(
            "no plate reads extracted from this event (not a failure: plates are "
            "partial by design; check the field paths above for plate text)"
        )


async def _check_export(config: Config, gw: UiprotectGateway, rep: _Report) -> None:
    cam = _gate_camera(config)
    end = utc_now() - timedelta(seconds=CLIP_END_AGO_SECONDS)
    start = end - timedelta(seconds=CLIP_SECONDS)
    protect_id = gw.camera_map.protect_id(cam.key)
    with tempfile.TemporaryDirectory(prefix="protect-visits-check-") as tmp:
        dest = Path(tmp) / f"{cam.key}.mp4"
        try:
            await gw.export_clip(protect_id, start, end, dest)
            duration = await probe_video_duration(dest)
        except ExportError as exc:
            rep.fail(f"export {CLIP_SECONDS:g} s from {cam.key!r}: {exc}")
            rep.info(
                "if Protect refused the export, raise the local user's role one step "
                "and run again (spec 3.1)"
            )
            return
        size = dest.stat().st_size
    rep.ok(
        f"exported {CLIP_SECONDS:g} s from {cam.key!r} "
        f"({to_iso_z(start)} to {to_iso_z(end)}): {size} bytes, {duration:.2f} s"
    )
    if abs(duration - CLIP_SECONDS) > 1.0:
        rep.info(
            f"note: clip length differs from the request by {duration - CLIP_SECONDS:+.2f} s "
            "(Protect exports are approximate; record this for C6 alignment)"
        )
