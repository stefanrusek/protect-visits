"""Renderer (spec C6): ``grid.mp4``, ``sequence.mp4`` and ``poster.jpg`` with ffmpeg.

Every ffmpeg call is an argument list run with :func:`asyncio.create_subprocess_exec`
(no shell). Outputs are written to a temporary name in the destination directory
and renamed into place only when ffmpeg succeeded, so a reader never sees a
half-written file. On failure :class:`RenderError` carries the tail of ffmpeg's
stderr. The functions know nothing about the database; the orchestrator (C7)
calls them and records state.

Encoding (all video outputs): libx264 with ``render.crf`` and ``render.preset``,
High profile, yuv420p, constant ``render.fps``, no audio, ``-movflags +faststart``
(moov atom first, so browsers can start playing before the download ends).
``-profile:v high`` is a ceiling: x264 reports High for every preset except
``ultrafast``, which turns off CABAC and 8x8 transforms and so produces
Constrained Baseline (also playable in Chrome, but not Main/High).

Grid (:func:`render_grid`)
--------------------------
- The frame is ``render.grid_width`` x ``render.grid_height`` (each rounded down
  to an even number, which yuv420p needs). A top bar of :func:`top_bar_height`
  pixels holds the local date and running clock on the left and
  ``Plates: ...`` on the right when the visit has plates. The rest is split into
  equal cells by :func:`grid_layout`: 1 -> 1x1, 2 -> 2x1, 3-4 -> 2x2, 5-6 -> 3x2
  (beyond six: ``ceil(sqrt(n))`` columns). Unused cells stay black.
- Each camera's clip is scaled to fit its cell keeping its aspect ratio
  (centered, black bars) and placed at its offset in the window: the grid frame
  at output time ``t`` shows the clip's frame for wall time ``window.start + t``.
  Before the clip starts and after it ends the cell is black. The camera name
  is drawn in the cell's bottom-left corner over everything, so an empty cell is
  "black with the camera name".
- The output lasts exactly the window (``round(length * fps)`` frames).

Sequence (:func:`render_sequence`)
----------------------------------
- One input per shot, seeked to ``shot.start - clip_start`` and limited to the
  shot's length. Each shot is converted to the output rate, letterboxed to
  ``render.sequence_width`` x ``render.sequence_height``, padded with black
  where its clip has no footage (clip starts late or ends early; a shot with
  no footage at all is black throughout), cut to its
  exact planned length, labelled with the camera name and the shot's real
  local clock in the bottom-left corner, and the shots are concatenated with
  hard cuts.

Burned-in clocks
----------------
ffmpeg's ``localtime`` uses the process ``TZ``, so the renderer never relies on
it. It computes the UTC offset of ``render.timezone`` itself and draws
``gmtime(pts + epoch + offset)``. A DST change inside a window or shot is
handled: the span is split at each offset change (found by bisection to 1 ms)
and each part gets its own drawtext with its own offset and zone abbreviation,
enabled only for that part. Limitation: two offset changes closer together than
a window would both be found only if they are separated by a point with a
different offset at both ends of a bisection; real zones never do this within
the minutes a visit lasts.

Text uses ``render.overlay_font``; when that file does not exist (or its path
contains a ``'``, which a filter option cannot quote) all text is skipped and
the video is otherwise the same. Camera names and plates are passed to drawtext
through files with ``expansion=none``, so no user text is ever parsed by the
filtergraph.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import re
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

from .config import CameraConfig, Config
from .models import Detection, PlateRead
from .planner import Shot
from .timeutil import ensure_utc
from .visitfile import VisitWindow

__all__ = [
    "POSTER_WIDTH",
    "Cell",
    "ClipInput",
    "EmptyPlanError",
    "GridLayout",
    "RenderError",
    "RenderResult",
    "fit_rect",
    "grid_dimensions",
    "grid_layout",
    "plate_labels",
    "poster_offset",
    "render_grid",
    "render_poster",
    "render_sequence",
    "top_bar_height",
]

POSTER_WIDTH = 640
_STDERR_TAIL = 2000


class RenderError(Exception):
    """A render failed. ``stderr`` holds the tail of ffmpeg's stderr, if any."""

    def __init__(self, message: str, stderr: str = "") -> None:
        self.stderr = stderr
        super().__init__(f"{message}: {stderr}" if stderr else message)


class EmptyPlanError(RenderError):
    """``render_sequence`` was given no shots (the planner found nothing to show)."""


class ClipInput(NamedTuple):
    """One camera's exported clip: ``path`` covers wall time from ``start`` (aware)."""

    camera: CameraConfig
    path: Path
    start: datetime


@dataclass(frozen=True, slots=True)
class RenderResult:
    """A finished output: where it is, its probed duration (s) and frame size."""

    path: Path
    duration: float
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class Cell:
    """A rectangle in pixels: top-left ``(x, y)`` and size ``w`` x ``h``."""

    x: int
    y: int
    w: int
    h: int


@dataclass(frozen=True, slots=True)
class GridLayout:
    """Where the grid's parts are drawn. ``cells`` has ``columns * rows`` entries,
    row by row; camera ``i`` (in ``order``) uses ``cells[i]``."""

    width: int
    height: int
    bar_height: int
    columns: int
    rows: int
    cells: tuple[Cell, ...]


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------


def _even(n: int) -> int:
    return max(2, n - n % 2)


def grid_dimensions(count: int) -> tuple[int, int]:
    """``(columns, rows)`` for ``count`` tiles (spec C6, extended past six)."""
    if count < 1:
        raise ValueError("a grid needs at least one tile")
    if count == 1:
        return (1, 1)
    if count == 2:
        return (2, 1)
    if count <= 4:
        return (2, 2)
    if count <= 6:
        return (3, 2)
    cols = math.ceil(math.sqrt(count))
    return (cols, math.ceil(count / cols))


def top_bar_height(height: int) -> int:
    """Height of the grid's top bar for a frame ``height`` pixels tall (even)."""
    return _even(max(12, round(height * 0.05)))


def grid_layout(count: int, width: int, height: int) -> GridLayout:
    """The layout of a ``width`` x ``height`` grid with ``count`` tiles.

    Width and height are rounded down to even numbers. Cells split the area
    below the top bar as evenly as whole pixels allow.
    """
    w, h = _even(width), _even(height)
    bar = top_bar_height(h)
    cols, rows = grid_dimensions(count)
    area_h = h - bar
    cells: list[Cell] = []
    for r in range(rows):
        y0 = bar + area_h * r // rows
        y1 = bar + area_h * (r + 1) // rows
        for c in range(cols):
            x0 = w * c // cols
            x1 = w * (c + 1) // cols
            cells.append(Cell(x0, y0, x1 - x0, y1 - y0))
    return GridLayout(w, h, bar, cols, rows, tuple(cells))


def fit_rect(src_w: int, src_h: int, box: Cell) -> tuple[float, float, float, float]:
    """Approximate rectangle ``(x, y, w, h)`` where a ``src_w`` x ``src_h`` picture is
    drawn when fitted (aspect kept, centered) into ``box``. Accurate to a pixel."""
    scale = min(box.w / src_w, box.h / src_h)
    w, h = src_w * scale, src_h * scale
    return (box.x + (box.w - w) / 2, box.y + (box.h - h) / 2, w, h)


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def plate_labels(plates: Iterable[str | PlateRead]) -> list[str]:
    """Distinct plate strings in first-seen order (``PlateRead`` gives ``.plate``)."""
    out: list[str] = []
    for p in plates:
        text = (p.plate if isinstance(p, PlateRead) else p).strip()
        if text and text not in out:
            out.append(text)
    return out


def poster_offset(detections: Iterable[Detection], window: VisitWindow) -> float:
    """Seconds into the window of the poster frame: the midpoint of the first
    detection (earliest start; ``end=None`` counts as ``window.end``), clipped to
    the window. With no detection, the middle of the window."""
    w_start = ensure_utc(window.start)
    w_end = ensure_utc(window.end)
    length = max(0.0, (w_end - w_start).total_seconds())
    dets = sorted(detections, key=lambda d: (d.start, d.event_id))
    if not dets:
        mid = length / 2
    else:
        first = dets[0]
        start = max(ensure_utc(first.start), w_start)
        end = min(w_end if first.end is None else ensure_utc(first.end), w_end)
        if end < start:
            end = start
        mid = ((start - w_start) + (end - start) / 2).total_seconds()
    # Keep clear of the very last frame so a frame always exists at that time.
    return max(0.0, min(mid, length - 0.1))


@dataclass(frozen=True, slots=True)
class _OffsetSpan:
    """``[a, b)`` seconds into a span during which the zone's UTC offset is constant."""

    a: float
    b: float
    offset: float  # seconds east of UTC
    abbrev: str


def _offset_at(tz: ZoneInfo, at: datetime) -> tuple[float, str]:
    local = at.astimezone(tz)
    off = local.utcoffset()
    return (off.total_seconds() if off is not None else 0.0, local.tzname() or "")


def _offset_spans(start: datetime, duration: float, tz: ZoneInfo) -> list[_OffsetSpan]:
    """Split ``[start, start + duration)`` where ``tz``'s UTC offset changes."""
    spans: list[_OffsetSpan] = []
    a = 0.0
    while True:
        off, abbrev = _offset_at(tz, start + timedelta(seconds=a))
        end_off, _ = _offset_at(tz, start + timedelta(seconds=duration))
        if end_off == off or duration - a <= 0.001:
            spans.append(_OffsetSpan(a, duration, off, abbrev))
            return spans
        lo, hi = a, duration  # offset(lo) == off, offset(hi) != off
        while hi - lo > 0.001:
            mid = (lo + hi) / 2
            if _offset_at(tz, start + timedelta(seconds=mid))[0] == off:
                lo = mid
            else:
                hi = mid
        spans.append(_OffsetSpan(a, hi, off, abbrev))
        a = hi


# ---------------------------------------------------------------------------
# Filter building
# ---------------------------------------------------------------------------

_SAFE_ABBREV = re.compile(r"[^A-Za-z0-9+-]")


def _font(config: Config) -> str | None:
    """The quoted font path for drawtext, or ``None`` to skip text."""
    path = config.render.overlay_font
    if "'" in path or not Path(path).is_file():
        return None
    return f"'{path}'"


class _TextFiles:
    """Writes literal overlay texts to files that drawtext reads with ``textfile``."""

    def __init__(self, directory: Path) -> None:
        self._dir = directory
        self._n = 0

    def add(self, text: str) -> str | None:
        """The quoted path of a file holding ``text``, or ``None`` if unusable."""
        path = self._dir / f"text{self._n}.txt"
        self._n += 1
        path.write_text(text.replace("\n", " ").replace("\r", " "), encoding="utf-8")
        s = str(path)
        return None if "'" in s else f"'{s}'"


def _style(size: int) -> str:
    border = max(1, size // 6)
    return f"fontsize={size}:fontcolor=white:box=1:boxcolor=black@0.6:boxborderw={border}"


def _label_filter(font: str, textfile: str | None, x: str, y: str, size: int) -> list[str]:
    if textfile is None:
        return []
    return [
        f"drawtext=fontfile={font}:textfile={textfile}:expansion=none:x={x}:y={y}:{_style(size)}"
    ]


def _clock_filters(
    font: str,
    start: datetime,
    duration: float,
    tz: ZoneInfo,
    *,
    fmt: str,
    x: str,
    y: str,
    size: int,
) -> list[str]:
    """drawtext filters showing local time ``start + t`` in ``tz`` as ``fmt``.

    ``fmt`` is a strftime format without ``:`` (``:`` is written as ``{c}``).
    One filter per constant-offset span, each enabled only inside its span.
    """
    epoch = ensure_utc(start).timestamp()
    spans = _offset_spans(ensure_utc(start), duration, tz)
    out: list[str] = []
    colon = r"\\\:"
    for i, span in enumerate(spans):
        base = epoch + span.offset
        abbrev = _SAFE_ABBREV.sub("", span.abbrev)
        text = rf"%{{pts\:gmtime\:{base:.6f}\:{fmt.format(c=colon)}}}"
        if abbrev:
            text += f" {abbrev}"
        enable = ""
        if len(spans) > 1:
            last = i == len(spans) - 1
            cond = f"gte(t\\,{span.a:.3f})" + ("" if last else f"*lt(t\\,{span.b:.3f})")
            enable = f":enable='{cond}'"
        out.append(f"drawtext=fontfile={font}:text='{text}':x={x}:y={y}:{_style(size)}{enable}")
    return out


def _encode_args(config: Config, threads: int) -> list[str]:
    r = config.render
    return [
        "-an",
        "-sn",
        "-dn",
        "-c:v",
        "libx264",
        "-preset",
        r.preset,
        "-crf",
        str(r.crf),
        "-profile:v",
        "high",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(r.fps),
        "-g",
        str(max(1, 2 * r.fps)),
        "-threads",
        str(threads),
        "-map_metadata",
        "-1",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
    ]


def _default_threads() -> int:
    return max(1, min(8, os.cpu_count() or 2))


# ---------------------------------------------------------------------------
# Running ffmpeg
# ---------------------------------------------------------------------------


def _tail(data: bytes) -> str:
    return data.decode(errors="replace").strip()[-_STDERR_TAIL:]


async def _run(args: Sequence[str], what: str) -> bytes:
    """Run a command, returning stdout. Raises :class:`RenderError` on failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise RenderError(f"{what}: cannot run {args[0]!r} ({exc})") from exc
    try:
        out, err = await proc.communicate()
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise
    if proc.returncode != 0:
        raise RenderError(f"{what} failed (exit {proc.returncode})", _tail(err))
    return out


def _temp_path(dest: Path) -> Path:
    fd, name = tempfile.mkstemp(
        prefix=f".{dest.stem}.", suffix=f".tmp{dest.suffix}", dir=dest.parent
    )
    os.close(fd)
    return Path(name)


async def _render_to(dest: Path, build: list[str], what: str) -> None:
    """Run ffmpeg ``build`` + a temp output path, then rename the temp to ``dest``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = _temp_path(dest)
    try:
        await _run([*build, str(tmp)], what)
        if tmp.stat().st_size == 0:
            raise RenderError(f"{what} produced an empty file")
        os.replace(tmp, dest)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


async def _probe(path: Path, ffprobe: str) -> tuple[float | None, int, int]:
    out = await _run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height:format=duration",
            "-of",
            "default=noprint_wrappers=1",
            str(path),
        ],
        f"ffprobe {path.name}",
    )
    values: dict[str, str] = {}
    for line in out.decode(errors="replace").splitlines():
        key, _, value = line.partition("=")
        values.setdefault(key.strip(), value.strip())
    try:
        width, height = int(values["width"]), int(values["height"])
    except (KeyError, ValueError) as exc:
        raise RenderError(f"ffprobe could not read {path.name}") from exc
    try:
        duration: float | None = float(values.get("duration", ""))
    except ValueError:
        duration = None
    return (duration, width, height)


def _ffmpeg_base(ffmpeg: str) -> list[str]:
    return [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y"]


def _num(value: float) -> str:
    return f"{value:.6f}"


# ---------------------------------------------------------------------------
# Grid
# ---------------------------------------------------------------------------


async def render_grid(
    inputs: Sequence[ClipInput],
    window: VisitWindow,
    config: Config,
    dest: Path,
    *,
    plates: Iterable[str | PlateRead] = (),
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    threads: int | None = None,
) -> RenderResult:
    """Render the time-synced grid of ``inputs`` over ``window`` to ``dest``.

    ``inputs`` are the cameras that have clips (idle cameras are left out); they
    are placed in ``camera.order``. See the module docstring for the layout.
    """
    if not inputs:
        raise RenderError("grid: no camera clips to render")
    w_start = ensure_utc(window.start)
    duration = (ensure_utc(window.end) - w_start).total_seconds()
    if duration <= 0:
        raise RenderError("grid: window is empty")
    for inp in inputs:
        if not inp.path.is_file():
            raise RenderError(f"grid: clip for camera {inp.camera.key!r} not found: {inp.path}")

    ordered = sorted(inputs, key=lambda i: i.camera.order)
    r = config.render
    layout = grid_layout(len(ordered), r.grid_width, r.grid_height)
    fps = r.fps
    font = _font(config)
    labels = plate_labels(plates)

    with tempfile.TemporaryDirectory(prefix="pv-render-") as tmpdir:
        texts = _TextFiles(Path(tmpdir))
        parts: list[str] = [
            f"color=c=black:s={layout.width}x{layout.height}:r={fps}:d={_num(duration)},"
            f"format=yuv420p,"
            f"drawbox=x=0:y=0:w=iw:h={layout.bar_height}:color=0x202020:t=fill[bg0]"
        ]
        prev = "bg0"
        for i, inp in enumerate(ordered):
            cell = layout.cells[i]
            offset = (ensure_utc(inp.start) - w_start).total_seconds()
            parts.append(
                f"[{i}:v]setpts=PTS-STARTPTS+({_num(offset)})/TB,"
                f"trim=end={_num(duration)},"
                f"scale=w={cell.w}:h={cell.h}:force_original_aspect_ratio=decrease,"
                f"setsar=1,format=yuv420p[c{i}]"
            )
            parts.append(
                f"[{prev}][c{i}]overlay=x={cell.x}+({cell.w}-overlay_w)/2:"
                f"y={cell.y}+({cell.h}-overlay_h)/2:eof_action=pass:format=yuv420[o{i}]"
            )
            prev = f"o{i}"

        text_filters: list[str] = []
        if font is not None:
            name_size = max(8, min(layout.cells[0].h // 12, layout.height // 24))
            for i, inp in enumerate(ordered):
                cell = layout.cells[i]
                text_filters += _label_filter(
                    font,
                    texts.add(inp.camera.name),
                    str(cell.x + 6),
                    f"{cell.y + cell.h - 6}-th",
                    name_size,
                )
            bar_size = max(8, int(layout.bar_height * 0.6))
            bar_y = f"({layout.bar_height}-th)/2"
            text_filters += _clock_filters(
                font,
                w_start,
                duration,
                r.tz,
                fmt="%Y-%m-%d %H{c}%M{c}%S",
                x="8",
                y=bar_y,
                size=bar_size,
            )
            if labels:
                text_filters += _label_filter(
                    font, texts.add("Plates: " + ", ".join(labels)), "w-tw-8", bar_y, bar_size
                )
        if text_filters:
            parts.append(f"[{prev}]" + ",".join(text_filters) + "[out]")
        else:
            parts.append(f"[{prev}]null[out]")

        args = _ffmpeg_base(ffmpeg)
        for inp in ordered:
            args += ["-i", str(inp.path)]
        args += [
            "-filter_complex",
            ";".join(parts),
            "-map",
            "[out]",
            "-t",
            _num(duration),
            *_encode_args(config, threads or _default_threads()),
        ]
        await _render_to(dest, args, "grid render")

    got, width, height = await _probe(dest, ffprobe)
    return RenderResult(dest, got if got is not None else duration, width, height)


# ---------------------------------------------------------------------------
# Sequence
# ---------------------------------------------------------------------------


async def render_sequence(
    shots: Sequence[Shot],
    clips: Iterable[ClipInput] | Mapping[str, ClipInput],
    config: Config,
    dest: Path,
    *,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    threads: int | None = None,
) -> RenderResult:
    """Render the single-view sequence: ``shots`` (from ``plan_sequence``) cut from
    ``clips`` (one per camera, keyed by ``camera.key``) and concatenated.

    Raises :class:`EmptyPlanError` for an empty plan and :class:`RenderError` when
    a shot's camera has no clip or ffmpeg fails.
    """
    if not shots:
        raise EmptyPlanError("sequence: the plan has no shots (nothing to show)")
    by_key: dict[str, ClipInput] = (
        dict(clips) if isinstance(clips, Mapping) else {c.camera.key: c for c in clips}
    )
    for shot in shots:
        clip = by_key.get(shot.camera_key)
        if clip is None:
            raise RenderError(f"sequence: no clip for camera {shot.camera_key!r}")
        if not clip.path.is_file():
            raise RenderError(f"sequence: clip for camera {shot.camera_key!r} not found")

    used = sorted({s.camera_key for s in shots})
    probed = await asyncio.gather(*(_probe(by_key[k].path, ffprobe) for k in used))
    clip_len = {k: p[0] for k, p in zip(used, probed, strict=True)}

    r = config.render
    width, height, fps = _even(r.sequence_width), _even(r.sequence_height), r.fps
    font = _font(config)
    size = max(8, height // 22)
    margin = max(4, height // 60)

    with tempfile.TemporaryDirectory(prefix="pv-render-") as tmpdir:
        texts = _TextFiles(Path(tmpdir))
        args = _ffmpeg_base(ffmpeg)
        parts: list[str] = []
        n_inputs = 0
        for i, shot in enumerate(shots):
            clip = by_key[shot.camera_key]
            length = shot.duration.total_seconds()
            into = (shot.start - ensure_utc(clip.start)).total_seconds()
            lead = max(0.0, -into)  # clip starts after the shot does: black first
            seek = max(0.0, into)
            read = length - lead
            available = clip_len[shot.camera_key]
            if available is not None:
                read = min(read, available - seek)
            # Less than a frame of footage left: ffmpeg would yield no frames at all.
            if read > 1.0 / fps:
                args += ["-ss", _num(seek), "-t", _num(read + 1.0 / fps), "-i", str(clip.path)]
                source = f"[{n_inputs}:v]setpts=PTS-STARTPTS,"
                n_inputs += 1
            else:
                # The clip has nothing for this shot: a black shot of the right length.
                source = f"color=c=black:s={width}x{height}:r={fps}:d={_num(length)},"
            chain = (
                f"{source}fps={fps},"
                f"scale=w={width}:h={height}:force_original_aspect_ratio=decrease,"
                f"pad=w={width}:h={height}:x=(ow-iw)/2:y=(oh-ih)/2:color=black,"
                f"setsar=1,format=yuv420p,"
                f"tpad=start_duration={_num(lead)}:stop_duration={_num(length)}:color=black,"
                f"trim=duration={_num(length)},setpts=PTS-STARTPTS"
            )
            text: list[str] = []
            if font is not None:
                clock_y = f"h-th-{margin}"
                name_y = f"h-{2 * size + 2 * margin + size // 3}"
                text += _label_filter(font, texts.add(clip.camera.name), str(margin), name_y, size)
                text += _clock_filters(
                    font,
                    shot.start,
                    length,
                    r.tz,
                    fmt="%H{c}%M{c}%S",
                    x=str(margin),
                    y=clock_y,
                    size=size,
                )
            if text:
                chain += "," + ",".join(text)
            parts.append(f"{chain}[s{i}]")
        concat_in = "".join(f"[s{i}]" for i in range(len(shots)))
        parts.append(f"{concat_in}concat=n={len(shots)}:v=1:a=0[out]")
        total = sum(s.duration.total_seconds() for s in shots)
        args += [
            "-filter_complex",
            ";".join(parts),
            "-map",
            "[out]",
            "-t",
            _num(total),
            *_encode_args(config, threads or _default_threads()),
        ]
        await _render_to(dest, args, "sequence render")

    got, w, h = await _probe(dest, ffprobe)
    return RenderResult(dest, got if got is not None else total, w, h)


# ---------------------------------------------------------------------------
# Poster
# ---------------------------------------------------------------------------


async def render_poster(
    grid_path: Path,
    at_seconds: float,
    dest: Path,
    *,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
) -> RenderResult:
    """Write a :data:`POSTER_WIDTH`-pixel-wide JPEG of ``grid_path`` at ``at_seconds``.

    Use :func:`poster_offset` for the time. A time past the end falls back to the
    last frame ffmpeg can decode near it (the seek is clamped to the file).
    """
    if not grid_path.is_file():
        raise RenderError(f"poster: grid not found: {grid_path}")
    length, _, _ = await _probe(grid_path, ffprobe)
    at = max(0.0, at_seconds if length is None else min(at_seconds, max(0.0, length - 0.2)))
    args = [
        *_ffmpeg_base(ffmpeg),
        "-ss",
        _num(at),
        "-i",
        str(grid_path),
        "-frames:v",
        "1",
        "-vf",
        f"scale={POSTER_WIDTH}:-2,format=yuvj420p",
        "-an",
        "-c:v",
        "mjpeg",
        "-q:v",
        "3",
        "-map_metadata",
        "-1",
        "-f",
        "image2",
        "-update",
        "1",
    ]
    await _render_to(dest, args, "poster render")
    _, w, h = await _probe(dest, ffprobe)
    return RenderResult(dest, 0.0, w, h)
