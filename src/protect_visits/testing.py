"""Test doubles for Protect (spec 4.5): ``FakeProtectGateway`` and helpers.

Nothing here talks to a network. ``FakeProtectGateway`` is scripted with
:class:`ScriptedDetection` entries on an injectable clock and writes real,
small H.264 MP4s with ffmpeg for exports.

Synthetic clip layout (``write_synthetic_clip``)
------------------------------------------------
- Background: ffmpeg ``testsrc`` at ``width``x``height`` and ``fps``.
- Top left: the camera label; top right: the UTC wall clock
  (``HH:MM:SS UTC``), both burned in for people (DejaVu font; text is skipped
  if the font file is missing).
- A **color band** across the frame from 55 % to 80 % of the height
  (``BAND_TOP``/``BAND_HEIGHT``), split in two halves:

  - left half: the **second code** of the wall-clock second shown in that
    frame, ``floor(unix seconds) % 26`` (see :func:`second_code`);
  - right half: the **camera code**, ``(camera order - 1) % 26``
    (see :func:`camera_code`); constant for the whole clip.

  A code ``k`` (0..25) is drawn as the color whose channels are levels
  ``0, 127, 255`` given by the base-3 digits of ``k + 1``:
  ``r = (k+1) % 3``, ``g = (k+1) // 3 % 3``, ``b = (k+1) // 9 % 3``
  (see :func:`band_color`). Black (all zero) is never a code, so black
  padding decodes as ``None``.

The wall clock in the band changes exactly at whole UTC seconds: the frame
shown ``t`` seconds into a clip exported from ``start`` carries
``second_code(start + t)``. Sample frames away from a second boundary (for
example mid-second) and compare codes with :func:`code_distance`; a code
identifies the second uniquely within ±13 s (:func:`nearest_wall_second`).

To read a band back from a rendered video use :func:`band_second_at` and
:func:`band_camera_at` (or :func:`read_band_at` for both), passing the pixel
rectangle where the clip's picture was drawn (a grid tile) as ``region``.
"""

from __future__ import annotations

import asyncio
import math
import os
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from .config import CameraConfig, Config
from .gateway import ExportError
from .models import Detection, DetectionSignal, PlateRead, ProtectCamera
from .protect.cameras import CameraMap, map_cameras
from .protect.events import detection_from_raw, event_camera_id
from .protect.plates import extract_plate_reads
from .timeutil import ensure_utc, utc_now

__all__ = [
    "BAND_HEIGHT",
    "BAND_MODULUS",
    "BAND_TOP",
    "DEFAULT_FONT",
    "BandReading",
    "ExportCall",
    "FakeClock",
    "FakeProtectGateway",
    "Frame",
    "ScriptedDetection",
    "ScriptedPlate",
    "band_camera_at",
    "band_color",
    "band_second_at",
    "camera_code",
    "code_distance",
    "decode_band_color",
    "fake_camera_id",
    "frame_at",
    "nearest_wall_second",
    "read_band",
    "read_band_at",
    "second_code",
    "synthetic_clip_args",
    "ups_scenario",
    "webhook_payload",
    "write_synthetic_clip",
    "write_synthetic_clip_sync",
]

DEFAULT_FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")

BAND_MODULUS = 26
BAND_TOP = 0.55  # fraction of the picture height where the band starts
BAND_HEIGHT = 0.25  # fraction of the picture height the band covers
_LEVELS = (0, 127, 255)
_LEVEL_TOLERANCE = 48


# ---------------------------------------------------------------------------
# Band encoding
# ---------------------------------------------------------------------------


def band_color(code: int) -> tuple[int, int, int]:
    """The RGB color that encodes ``code`` (0..25)."""
    if not 0 <= code < BAND_MODULUS:
        raise ValueError(f"band code out of range: {code}")
    c = code + 1
    return (_LEVELS[c % 3], _LEVELS[c // 3 % 3], _LEVELS[c // 9 % 3])


def decode_band_color(rgb: tuple[float, float, float]) -> int | None:
    """The code of a sampled color, or ``None`` for black or an unclear color."""
    digits: list[int] = []
    for value in rgb:
        idx = min(range(3), key=lambda i: abs(_LEVELS[i] - value))
        if abs(_LEVELS[idx] - value) > _LEVEL_TOLERANCE:
            return None
        digits.append(idx)
    c = digits[0] + 3 * digits[1] + 9 * digits[2]
    return None if c == 0 else c - 1


def second_code(t: datetime) -> int:
    """The band code of the wall-clock second containing ``t``."""
    return math.floor(ensure_utc(t).timestamp()) % BAND_MODULUS


def camera_code(order: int) -> int:
    """The band code that marks a camera with this ``order`` (1-based)."""
    return (order - 1) % BAND_MODULUS


def code_distance(a: int, b: int) -> int:
    """Circular distance between two second codes (0..13)."""
    d = (a - b) % BAND_MODULUS
    return min(d, BAND_MODULUS - d)


def nearest_wall_second(code: int, around: datetime) -> datetime:
    """The whole UTC second nearest ``around`` whose code is ``code``."""
    base = math.floor(ensure_utc(around).timestamp())
    best: int | None = None
    for k in range(-(BAND_MODULUS // 2), BAND_MODULUS // 2 + 1):
        s = base + k
        if s % BAND_MODULUS == code and (best is None or abs(k) < abs(best - base)):
            best = s
    assert best is not None
    return datetime.fromtimestamp(best, tz=UTC)


# ---------------------------------------------------------------------------
# Synthetic clips
# ---------------------------------------------------------------------------


def _quoted(value: str) -> str | None:
    """A filter option value in single quotes, or ``None`` if it cannot be quoted."""
    if "'" in value:
        return None
    return f"'{value}'"


def synthetic_clip_args(
    dest: Path,
    start: datetime,
    end: datetime,
    *,
    label: str | None,
    label_file: Path | None,
    cam_code: int,
    width: int = 320,
    height: int = 180,
    fps: int = 5,
    font_path: Path | None = DEFAULT_FONT,
    ffmpeg: str = "ffmpeg",
) -> list[str]:
    """The ffmpeg argument list for one synthetic clip (see the module docstring).

    ``label_file`` holds the camera label (drawtext reads it from a file so no
    escaping is needed); text is skipped when ``font_path`` is missing.
    """
    duration = (ensure_utc(end) - ensure_utc(start)).total_seconds()
    if duration <= 0:
        raise ValueError("clip end must be after start")
    epoch = ensure_utc(start).timestamp()
    offset = epoch % BAND_MODULUS
    filters: list[str] = []

    font = _quoted(str(font_path)) if font_path is not None and font_path.is_file() else None
    if font is not None:
        size = max(8, height // 12)
        style = f"fontsize={size}:fontcolor=white:box=1:boxcolor=black@0.6:boxborderw=2"
        textfile = _quoted(str(label_file)) if label_file is not None else None
        if label and textfile is not None:
            filters.append(f"drawtext=fontfile={font}:textfile={textfile}:x=4:y=4:{style}")
        clock = rf"%{{pts\:gmtime\:{epoch:.6f}\:%H\\\:%M\\\:%S}} UTC"
        filters.append(f"drawtext=fontfile={font}:text='{clock}':x=w-tw-4:y=4:{style}")

    band = f"y=ih*{BAND_TOP}:h=ih*{BAND_HEIGHT}"
    for k in range(BAND_MODULUS):
        r, g, b = band_color(k)
        filters.append(
            f"drawbox=x=0:{band}:w=iw/2:color=0x{r:02X}{g:02X}{b:02X}:t=fill:"
            f"enable='eq(mod(floor(t+{offset:.6f})\\,{BAND_MODULUS})\\,{k})'"
        )
    r, g, b = band_color(cam_code)
    filters.append(f"drawbox=x=iw/2:{band}:w=iw/2:color=0x{r:02X}{g:02X}{b:02X}:t=fill")

    dur = f"{duration:.6f}"
    return [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=size={width}x{height}:rate={fps}:duration={dur}",
        "-vf",
        ",".join(filters),
        "-t",
        dur,
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-g",
        str(fps),
        "-threads",
        "1",
        "-fflags",
        "+bitexact",
        "-flags:v",
        "+bitexact",
        "-map_metadata",
        "-1",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(dest),
    ]


def _write_label(tmp: str, label: str | None) -> Path | None:
    if not label:
        return None
    path = Path(tmp) / "label.txt"
    path.write_text(label, encoding="utf-8")
    return path


async def write_synthetic_clip(
    dest: Path,
    start: datetime,
    end: datetime,
    *,
    label: str | None,
    cam_code: int,
    width: int = 320,
    height: int = 180,
    fps: int = 5,
    font_path: Path | None = DEFAULT_FONT,
    ffmpeg: str = "ffmpeg",
) -> None:
    """Write a synthetic clip for ``[start, end]`` to ``dest`` (async). Raises ``ExportError``."""
    with tempfile.TemporaryDirectory(prefix="pv-fakeclip-") as tmp:
        args = synthetic_clip_args(
            dest,
            start,
            end,
            label=label,
            label_file=_write_label(tmp, label),
            cam_code=cam_code,
            width=width,
            height=height,
            fps=fps,
            font_path=font_path,
            ffmpeg=ffmpeg,
        )
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        _, err = await proc.communicate()
    if proc.returncode != 0:
        raise ExportError(f"ffmpeg failed: {err.decode(errors='replace').strip()[-500:]}")


def write_synthetic_clip_sync(
    dest: Path,
    start: datetime,
    end: datetime,
    *,
    label: str | None,
    cam_code: int,
    width: int = 320,
    height: int = 180,
    fps: int = 5,
    font_path: Path | None = DEFAULT_FONT,
    ffmpeg: str = "ffmpeg",
) -> None:
    """Synchronous :func:`write_synthetic_clip`."""
    with tempfile.TemporaryDirectory(prefix="pv-fakeclip-") as tmp:
        args = synthetic_clip_args(
            dest,
            start,
            end,
            label=label,
            label_file=_write_label(tmp, label),
            cam_code=cam_code,
            width=width,
            height=height,
            fps=fps,
            font_path=font_path,
            ffmpeg=ffmpeg,
        )
        result = subprocess.run(args, capture_output=True, check=False)
    if result.returncode != 0:
        raise ExportError(f"ffmpeg failed: {result.stderr.decode(errors='replace').strip()[-500:]}")


# ---------------------------------------------------------------------------
# Reading frames back
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Frame:
    """One decoded RGB24 video frame."""

    width: int
    height: int
    data: bytes

    def pixel(self, x: int, y: int) -> tuple[int, int, int]:
        i = (y * self.width + x) * 3
        return (self.data[i], self.data[i + 1], self.data[i + 2])

    def patch_mean(self, cx: float, cy: float, radius: int) -> tuple[float, float, float]:
        """Mean color of the square patch of ``radius`` around ``(cx, cy)``."""
        x0 = max(0, int(cx) - radius)
        x1 = min(self.width - 1, int(cx) + radius)
        y0 = max(0, int(cy) - radius)
        y1 = min(self.height - 1, int(cy) + radius)
        totals = [0, 0, 0]
        n = 0
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                px = self.pixel(x, y)
                totals[0] += px[0]
                totals[1] += px[1]
                totals[2] += px[2]
                n += 1
        return (totals[0] / n, totals[1] / n, totals[2] / n)


def _video_info(path: Path, ffprobe: str) -> tuple[int, int, float]:
    """Width, height and frame rate of the first video stream."""
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,r_frame_rate",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        check=False,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise ValueError(f"ffprobe could not read {path}: {result.stderr.strip()}")
    w, h, rate = result.stdout.strip().splitlines()[0].split(",")[:3]
    num, _, den = rate.partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 0.0
    return int(w), int(h), fps


def frame_at(path: Path, t: float, *, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> Frame:
    """Decode the frame a player shows ``t`` seconds into ``path``, as RGB24.

    That is the last frame whose timestamp is at or before ``t`` (constant
    frame rate assumed). Raises ``ValueError`` if no frame exists at ``t``.
    """
    width, height, fps = _video_info(path, ffprobe)
    seek = t
    if fps > 0:
        index = math.floor(t * fps + 1e-6)
        seek = max(0.0, (index - 0.5) / fps)
    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-v",
            "error",
            "-ss",
            f"{seek:.6f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ],
        capture_output=True,
        check=False,
    )
    expected = width * height * 3
    if result.returncode != 0 or len(result.stdout) < expected:
        raise ValueError(
            f"no frame at {t:.3f} s in {path}: {result.stderr.decode(errors='replace').strip()}"
        )
    return Frame(width=width, height=height, data=result.stdout[:expected])


@dataclass(frozen=True)
class BandReading:
    second: int | None  # second code (wall-clock second % 26), None if black/unclear
    camera: int | None  # camera code, None if black/unclear


Region = tuple[float, float, float, float]  # x, y, width, height in pixels


def read_band(frame: Frame, region: Region | None = None) -> BandReading:
    """Decode both halves of the color band of a clip drawn in ``region`` of ``frame``.

    ``region`` is the rectangle where the clip's picture was drawn (for a grid,
    the tile's picture area without letterbox bars); default: the whole frame.
    """
    x, y, w, h = region if region is not None else (0.0, 0.0, frame.width, frame.height)
    cy = y + h * (BAND_TOP + BAND_HEIGHT / 2)
    radius = max(1, int(min(w, h) * 0.02))
    left = frame.patch_mean(x + w * 0.25, cy, radius)
    right = frame.patch_mean(x + w * 0.75, cy, radius)
    return BandReading(second=decode_band_color(left), camera=decode_band_color(right))


def read_band_at(path: Path, t: float, region: Region | None = None) -> BandReading:
    """:func:`read_band` on the frame shown ``t`` seconds into ``path``."""
    return read_band(frame_at(path, t), region)


def band_second_at(path: Path, t: float, region: Region | None = None) -> int | None:
    """The second code shown ``t`` seconds into ``path`` (``None`` for black)."""
    return read_band_at(path, t, region).second


def band_camera_at(path: Path, t: float, region: Region | None = None) -> int | None:
    """The camera code shown ``t`` seconds into ``path`` (``None`` for black)."""
    return read_band_at(path, t, region).camera


# ---------------------------------------------------------------------------
# Scripting
# ---------------------------------------------------------------------------


class FakeClock:
    """A settable clock; pass it (it is callable) as ``clock=``."""

    def __init__(self, start: datetime) -> None:
        self._now = ensure_utc(start)

    def __call__(self) -> datetime:
        return self._now

    def now(self) -> datetime:
        return self._now

    def set(self, when: datetime) -> None:
        self._now = ensure_utc(when)

    def advance(self, seconds: float) -> datetime:
        self._now = self._now + timedelta(seconds=seconds)
        return self._now


@dataclass
class ScriptedPlate:
    """A plate Protect will report on a detection."""

    raw: str
    confidence: int | None = 90
    matched_name: str | None = None
    at_offset_seconds: float = 0.0  # read time, relative to the detection start
    thumbnail_type: str = "vehicle"  # "vehicle" or "licensePlate"


@dataclass
class ScriptedDetection:
    """One Protect smart-detect event on a configured camera.

    ``end=None`` means the detection never ends. Before ``end`` the event is
    reported with ``end: null`` (ongoing). The event is invisible to
    ``get_event``/``list_events`` until ``start + visible_after_seconds``.
    """

    camera_key: str
    start: datetime
    end: datetime | None
    types: Sequence[str] = ("vehicle",)
    event_id: str | None = None  # assigned by the fake when None
    plates: Sequence[ScriptedPlate | str] = ()
    visible_after_seconds: float = 0.0
    event_type: str = "smartDetectZone"


def ups_scenario(base: datetime) -> list[ScriptedDetection]:
    """Spec C3 test 1 (the UPS delivery), offsets in seconds from ``base``.

    gate vehicle 0-8, driveway vehicle 6-15 (plate ``abc-123``), circle vehicle
    14-200 (parked), porch person 30-150, driveway vehicle 205-212, gate vehicle
    210-218 (plate ``ABC 123``). Event ids are ``ups-1`` .. ``ups-6``.
    """

    def s(sec: float) -> datetime:
        return base + timedelta(seconds=sec)

    return [
        ScriptedDetection("gate", s(0), s(8), event_id="ups-1"),
        ScriptedDetection(
            "driveway",
            s(6),
            s(15),
            ("vehicle", "licensePlate"),
            event_id="ups-2",
            plates=[ScriptedPlate("abc-123", confidence=88, at_offset_seconds=3)],
        ),
        ScriptedDetection("circle", s(14), s(200), event_id="ups-3"),
        ScriptedDetection("porch", s(30), s(150), ("person",), event_id="ups-4"),
        ScriptedDetection("driveway", s(205), s(212), event_id="ups-5"),
        ScriptedDetection(
            "gate",
            s(210),
            s(218),
            ("vehicle", "licensePlate"),
            event_id="ups-6",
            plates=[ScriptedPlate("ABC 123", confidence=81, at_offset_seconds=2)],
        ),
    ]


def fake_camera_id(camera_key: str) -> str:
    """The Protect id the fake gives a configured camera."""
    return f"cam-{camera_key}"


def _ms(dt: datetime) -> int:
    return int(round(ensure_utc(dt).timestamp() * 1000))


def webhook_payload(
    camera_protect_id: str,
    event_id: str | None,
    kind: str = "vehicle",
    timestamp: datetime | None = None,
) -> dict[str, Any]:
    """An Alarm Manager webhook body (spec 3.2) for one trigger."""
    trigger: dict[str, Any] = {
        "device": camera_protect_id,
        "key": kind,
        "zones": {"line": [], "loiter": [], "zone": [1]},
    }
    if event_id is not None:
        trigger["eventId"] = event_id
    return {
        "alarm": {
            "name": "protect-visits",
            "sources": [{"device": camera_protect_id, "type": "include"}],
            "conditions": [{"condition": {"source": kind, "type": "is"}}],
            "triggers": [trigger],
        },
        "timestamp": _ms(timestamp or utc_now()),
    }


@dataclass
class ExportCall:
    """One ``export_clip`` call, as recorded by the fake."""

    camera_key: str | None
    camera_protect_id: str
    start: datetime
    end: datetime
    dest: Path
    part: Path
    attempt: int  # 1-based, per camera
    ok: bool = False
    error: str | None = None


FailSpec = Literal["always"] | Iterable[int]


class FakeProtectGateway:
    """A scripted :class:`~protect_visits.gateway.ProtectGateway`.

    Args:
        cameras: the configured cameras (a ``Config`` or its ``cameras``).
        detections: scripted events; more can be added with :meth:`add_detection`.
        clock: returns "now" (default: real UTC time); see :class:`FakeClock`.
        clip_width, clip_height, clip_fps: size and rate of exported clips.
        font_path: font for burned-in text (skipped if the file is missing).
        fail_exports: camera key -> ``"always"`` or the 1-based attempt numbers
            (counted per camera) on which ``export_clip`` raises ``ExportError``.
        export_delay_seconds: ``asyncio.sleep`` before each export, so tests can
            observe concurrency (``max_concurrent_exports``).
        missing_cameras: configured keys left out of ``list_cameras`` (so
            ``connect`` fails with ``CameraMappingError``).
        extra_cameras: more Protect cameras to list (not in scope).
    """

    def __init__(
        self,
        cameras: Config | Sequence[CameraConfig],
        detections: Iterable[ScriptedDetection] = (),
        *,
        clock: Callable[[], datetime] | None = None,
        clip_width: int = 320,
        clip_height: int = 180,
        clip_fps: int = 5,
        font_path: Path | None = DEFAULT_FONT,
        fail_exports: Mapping[str, FailSpec] | None = None,
        export_delay_seconds: float = 0.0,
        missing_cameras: Iterable[str] = (),
        extra_cameras: Iterable[ProtectCamera] = (),
        ffmpeg: str = "ffmpeg",
    ) -> None:
        cams = cameras.cameras_by_order if isinstance(cameras, Config) else list(cameras)
        self.cameras: list[CameraConfig] = sorted(cams, key=lambda c: c.order)
        self.clock: Callable[[], datetime] = clock or utc_now
        self.clip_width = clip_width
        self.clip_height = clip_height
        self.clip_fps = clip_fps
        self.font_path = font_path
        self.export_delay_seconds = export_delay_seconds
        self.ffmpeg = ffmpeg
        self._fail: dict[str, Literal["always"] | frozenset[int]] = {}
        for key, spec in (fail_exports or {}).items():
            self._fail[key] = "always" if spec == "always" else frozenset(spec)
        self._missing = set(missing_cameras)
        self._extra = list(extra_cameras)
        self.camera_map: CameraMap = map_cameras(
            self.cameras,
            [ProtectCamera(id=fake_camera_id(c.key), name=c.protect_name) for c in self.cameras],
        )

        self._detections: dict[str, ScriptedDetection] = {}
        self._next_id = 1
        for d in detections:
            self.add_detection(d)

        # instrumentation
        self.connected = False
        self.connect_calls = 0
        self.get_event_calls: list[str] = []
        self.list_events_calls: list[tuple[datetime, datetime, frozenset[str]]] = []
        self.plate_calls: list[str] = []
        self.export_calls: list[ExportCall] = []
        self.export_attempts: dict[str, int] = {}
        self.current_exports = 0
        self.max_concurrent_exports = 0

    # -- scripting ----------------------------------------------------------

    def protect_id(self, camera_key: str) -> str:
        return self.camera_map.protect_id(camera_key)

    def camera(self, camera_key: str) -> CameraConfig:
        return self.camera_map.camera(camera_key)

    def add_detection(self, detection: ScriptedDetection) -> str:
        """Add a scripted event; returns its event id."""
        if detection.camera_key not in self.camera_map.key_to_id:
            raise KeyError(f"unknown camera key {detection.camera_key!r}")
        if detection.event_id is None:
            detection.event_id = f"fakeev{self._next_id:04d}"
            self._next_id += 1
        if detection.event_id in self._detections:
            raise ValueError(f"duplicate event id {detection.event_id!r}")
        self._detections[detection.event_id] = detection
        return detection.event_id

    def detection(self, event_id: str) -> ScriptedDetection:
        return self._detections[event_id]

    def set_end(self, event_id: str, end: datetime | None) -> None:
        """Change when a scripted detection ends (``None``: never)."""
        self._detections[event_id].end = end

    @property
    def event_ids(self) -> list[str]:
        """Every scripted event id, ordered by start."""
        ds = sorted(self._detections.values(), key=lambda d: (d.start, d.event_id or ""))
        return [d.event_id for d in ds if d.event_id is not None]

    def expected_detection(self, event_id: str) -> Detection:
        """The detection once it has fully ended (what the grouper ends up with)."""
        d = self._detections[event_id]
        return Detection(
            event_id=event_id,
            camera_key=d.camera_key,
            types=list(d.types),
            start=d.start,
            end=d.end,
        )

    def signal_for(
        self,
        event_id: str,
        *,
        source: Literal["webhook", "reconcile"] = "webhook",
        received_at: datetime | None = None,
        with_event_id: bool = True,
    ) -> DetectionSignal:
        """The signal the webhook receiver would make for a scripted event."""
        d = self._detections[event_id]
        return DetectionSignal(
            camera_protect_id=self.protect_id(d.camera_key),
            event_id=event_id if with_event_id else None,
            kind=d.types[0] if d.types else "unknown",
            received_at=received_at or d.start,
            source=source,
        )

    def webhook_payload(self, event_id: str, *, with_event_id: bool = True) -> dict[str, Any]:
        """The Alarm Manager webhook body Protect would POST for a scripted event."""
        d = self._detections[event_id]
        return webhook_payload(
            self.protect_id(d.camera_key),
            event_id if with_event_id else None,
            d.types[0] if d.types else "vehicle",
            d.start,
        )

    # -- what Protect would report now ---------------------------------------

    def _visible(self, d: ScriptedDetection, now: datetime) -> bool:
        return now >= d.start + timedelta(seconds=d.visible_after_seconds)

    def raw_event(self, event_id: str, now: datetime | None = None) -> dict[str, Any] | None:
        """The private-API JSON for an event as Protect would return it at ``now``."""
        d = self._detections.get(event_id)
        now = ensure_utc(now) if now is not None else self.clock()
        if d is None or not self._visible(d, now):
            return None
        ended = d.end is not None and d.end <= now
        thumbs: list[dict[str, Any]] = [
            {
                "type": t,
                "confidence": 90,
                "clockBestWall": _ms(d.start),
                "attributes": {"zone": [1]},
            }
            for t in d.types
            if t != "licensePlate"
        ]
        for p in d.plates:
            plate = ScriptedPlate(p) if isinstance(p, str) else p
            at = d.start + timedelta(seconds=plate.at_offset_seconds)
            if at > now:
                continue
            thumb: dict[str, Any] = {
                "type": plate.thumbnail_type,
                "name": plate.raw,
                "clockBestWall": _ms(at),
                "attributes": {"zone": [1]},
            }
            if plate.confidence is not None:
                thumb["confidence"] = plate.confidence
            if plate.matched_name is not None:
                thumb["group"] = {"id": f"group-{plate.raw}", "matchedName": plate.matched_name}
            thumbs.append(thumb)
        return {
            "id": event_id,
            "modelKey": "event",
            "type": d.event_type,
            "start": _ms(d.start),
            "end": _ms(d.end) if ended and d.end is not None else None,
            "score": 90,
            "camera": self.protect_id(d.camera_key),
            "smartDetectTypes": list(d.types),
            "smartDetectEvents": [],
            "metadata": {"detectedThumbnails": thumbs},
        }

    # -- ProtectGateway -------------------------------------------------------

    async def connect(self) -> None:
        self.connect_calls += 1
        self.camera_map = map_cameras(self.cameras, await self.list_cameras())
        self.connected = True

    async def list_cameras(self) -> list[ProtectCamera]:
        cams = [
            ProtectCamera(id=fake_camera_id(c.key), name=c.protect_name)
            for c in self.cameras
            if c.key not in self._missing
        ]
        return cams + list(self._extra)

    async def get_event(self, event_id: str) -> Detection | None:
        self.get_event_calls.append(event_id)
        raw = self.raw_event(event_id)
        if raw is None:
            return None
        camera_id = event_camera_id(raw)
        key = self.camera_map.key_for(camera_id) if camera_id else None
        if key is None:
            return None
        return detection_from_raw(raw, key)

    async def list_events(
        self, start: datetime, end: datetime, camera_ids: set[str]
    ) -> list[Detection]:
        """Events visible now on ``camera_ids`` that overlap ``[start, end]``."""
        self.list_events_calls.append((start, end, frozenset(camera_ids)))
        now = self.clock()
        out: list[Detection] = []
        for event_id, d in self._detections.items():
            if self.protect_id(d.camera_key) not in camera_ids:
                continue
            raw = self.raw_event(event_id, now)
            if raw is None:
                continue
            det = detection_from_raw(raw, d.camera_key)
            if det.start > end or (det.end is not None and det.end < start):
                continue
            out.append(det)
        out.sort(key=lambda x: (x.start, x.event_id))
        return out

    async def get_plate_reads(self, event_id: str) -> list[PlateRead]:
        self.plate_calls.append(event_id)
        raw = self.raw_event(event_id)
        if raw is None:
            return []
        d = self._detections[event_id]
        return extract_plate_reads(raw, self.camera(d.camera_key))

    def _should_fail(self, key: str, attempt: int) -> bool:
        spec = self._fail.get(key)
        if spec is None:
            return False
        return spec == "always" or attempt in spec

    async def export_clip(
        self, camera_protect_id: str, start: datetime, end: datetime, dest: Path
    ) -> None:
        """Write a synthetic clip of ``[start, end]`` via ``dest.with_suffix(".part")``."""
        key = self.camera_map.key_for(camera_protect_id)
        attempt = self.export_attempts.get(key or camera_protect_id, 0) + 1
        self.export_attempts[key or camera_protect_id] = attempt
        part = dest.with_suffix(".part")
        call = ExportCall(key, camera_protect_id, start, end, dest, part, attempt)
        self.export_calls.append(call)
        self.current_exports += 1
        self.max_concurrent_exports = max(self.max_concurrent_exports, self.current_exports)
        try:
            if self.export_delay_seconds > 0:
                await asyncio.sleep(self.export_delay_seconds)
            if key is None:
                raise ExportError(f"unknown camera {camera_protect_id}")
            if self._should_fail(key, attempt):
                raise ExportError(f"fake export failure for camera {key!r} (attempt {attempt})")
            if end <= start:
                raise ExportError(f"export window is empty ({start} to {end})")
            cam = self.camera(key)
            dest.parent.mkdir(parents=True, exist_ok=True)
            await write_synthetic_clip(
                part,
                start,
                end,
                label=cam.name,
                cam_code=camera_code(cam.order),
                width=self.clip_width,
                height=self.clip_height,
                fps=self.clip_fps,
                font_path=self.font_path,
                ffmpeg=self.ffmpeg,
            )
            os.replace(part, dest)
            call.ok = True
        except BaseException as exc:
            call.error = str(exc)
            part.unlink(missing_ok=True)
            raise
        finally:
            self.current_exports -= 1
