"""C6 renderer acceptance tests (spec C6, 1-6) with synthetic clips and real ffmpeg.

Synthetic clips carry a color band whose left half encodes the wall-clock second
and right half the camera order (``protect_visits.testing``). Every sample is
taken at an output time whose source time is mid-second, so encoding and frame
timing cannot blur a second boundary.
"""

from __future__ import annotations

import asyncio
import json
import struct
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from c0_samples import make_config
from protect_visits.config import CameraConfig, Config
from protect_visits.models import Detection
from protect_visits.planner import PlannerParams, Shot, output_offsets, plan_sequence
from protect_visits.renderer import (
    POSTER_WIDTH,
    ClipInput,
    EmptyPlanError,
    RenderError,
    RenderResult,
    fit_rect,
    grid_layout,
    poster_offset,
    render_grid,
    render_poster,
    render_sequence,
)
from protect_visits.testing import (
    Frame,
    camera_code,
    code_distance,
    frame_at,
    read_band,
    read_band_at,
    second_code,
    write_synthetic_clip_sync,
)
from protect_visits.visitfile import VisitWindow

CLIP_W, CLIP_H = 320, 180
GRID_W, GRID_H = 480, 270
# Fractional on purpose: the window does not start on a whole second.
GRID_BASE = datetime(2026, 12, 17, 14, 2, 3, 300000, tzinfo=UTC)
GRID_LEN = 12.0
# Output times whose source time (GRID_BASE + t) is mid-second: x.5.
GRID_SAMPLES = (1.2, 6.2, 10.2)
SEQ_BASE = datetime(2026, 12, 17, 15, 0, 0, tzinfo=UTC)


def _config(**extra: str) -> Config:
    return make_config(
        PV_RENDER_WIDTH=str(GRID_W),
        PV_RENDER_HEIGHT=str(GRID_H),
        PV_RENDER_FPS="5",
        **extra,
    )


CONFIG = _config()
CAMERAS = CONFIG.cameras_by_order  # gate, driveway, circle, porch, garage


def _clip(directory: Path, cam: CameraConfig, start: datetime, end: datetime) -> ClipInput:
    path = directory / f"{cam.key}-{start.timestamp():.1f}.mp4"
    write_synthetic_clip_sync(
        path,
        start,
        end,
        label=cam.name,
        cam_code=camera_code(cam.order),
        width=CLIP_W,
        height=CLIP_H,
    )
    return ClipInput(cam, path, start)


def _window(start: datetime, seconds: float) -> VisitWindow:
    return VisitWindow(start=start, end=start + timedelta(seconds=seconds))


def _probe(path: Path) -> dict[str, object]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    data: dict[str, object] = json.loads(out)
    return data


def _streams(path: Path) -> list[dict[str, object]]:
    streams = _probe(path)["streams"]
    assert isinstance(streams, list)
    return streams


def _top_level_atoms(path: Path) -> list[str]:
    atoms: list[str] = []
    data = path.read_bytes()
    pos = 0
    while pos + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[pos : pos + 8])
        if size == 1:
            size = struct.unpack(">Q", data[pos + 8 : pos + 16])[0]
        elif size == 0:
            size = len(data) - pos
        atoms.append(kind.decode("latin-1"))
        pos += size
    return atoms


def _is_black(frame: Frame, region: tuple[float, float, float, float]) -> bool:
    x, y, w, h = region
    r, g, b = frame.patch_mean(x + w / 2, y + h * 0.675, max(1, int(min(w, h) * 0.05)))
    return max(r, g, b) < 40


@dataclass
class Grid:
    result: RenderResult
    inputs: list[ClipInput]
    window: VisitWindow


@pytest.fixture(scope="module")
def grids(tmp_path_factory: pytest.TempPathFactory) -> dict[int, Grid]:
    """Grids for 1, 2, 4 and 5 cameras, every clip covering the whole window."""
    directory = tmp_path_factory.mktemp("c6grid")
    window = _window(GRID_BASE, GRID_LEN)
    clips = [_clip(directory, cam, window.start, window.end) for cam in CAMERAS]
    out: dict[int, Grid] = {}
    for count in (1, 2, 4, 5):
        # Pass them out of order: the renderer orders by camera order.
        inputs = list(reversed(clips[:count]))
        dest = directory / f"grid{count}" / "grid.mp4"
        result = asyncio.run(render_grid(inputs, window, CONFIG, dest, plates=["ABC123"]))
        out[count] = Grid(result, sorted(inputs, key=lambda i: i.camera.order), window)
    return out


# -- Acceptance 1 -----------------------------------------------------------


@pytest.mark.parametrize("count", [1, 2, 4, 5])
def test_grid_resolution_duration_and_tiles(grids: dict[int, Grid], count: int) -> None:
    grid = grids[count]
    stream = _streams(grid.result.path)[0]
    assert (stream["width"], stream["height"]) == (GRID_W, GRID_H)
    assert (grid.result.width, grid.result.height) == (GRID_W, GRID_H)
    assert abs(grid.result.duration - GRID_LEN) <= 0.5
    probed = _probe(grid.result.path)["format"]
    assert isinstance(probed, dict)
    assert abs(float(probed["duration"]) - GRID_LEN) <= 0.5

    layout = grid_layout(count, GRID_W, GRID_H)
    expected_cells = {1: 1, 2: 2, 4: 4, 5: 6}[count]
    assert len(layout.cells) == expected_cells
    frame = frame_at(grid.result.path, GRID_SAMPLES[1])
    for i, cell in enumerate(layout.cells):
        region = fit_rect(CLIP_W, CLIP_H, cell)
        reading = read_band(frame, region)
        if i < count:
            # Tile i shows camera i in order.
            assert reading.camera == camera_code(grid.inputs[i].camera.order), (count, i)
        else:
            assert reading.camera is None and reading.second is None
            assert _is_black(frame, region)
    assert not list(grid.result.path.parent.glob(".*tmp*")), "temp file left behind"


# -- Acceptance 2 -----------------------------------------------------------


@pytest.mark.parametrize("count", [2, 5])
def test_grid_tiles_agree_on_time(grids: dict[int, Grid], count: int) -> None:
    grid = grids[count]
    layout = grid_layout(count, GRID_W, GRID_H)
    for t in GRID_SAMPLES:
        frame = frame_at(grid.result.path, t)
        expected = second_code(GRID_BASE + timedelta(seconds=t))
        seconds = []
        for i in range(count):
            reading = read_band(frame, fit_rect(CLIP_W, CLIP_H, layout.cells[i]))
            assert reading.second is not None, (t, i)
            seconds.append(reading.second)
        assert all(code_distance(s, seconds[0]) <= 1 for s in seconds), (t, seconds)
        # And they show the window's own time (the grid is time-synced to the window).
        assert all(s == expected for s in seconds), (t, seconds, expected)


# -- Acceptance 3 -----------------------------------------------------------


def test_grid_late_early_and_offset_clips(tmp_path: Path) -> None:
    window = _window(GRID_BASE, GRID_LEN)
    gate, driveway, circle = CAMERAS[:3]
    inputs = [
        _clip(tmp_path, gate, window.start, window.end),
        # Starts 5 s late.
        _clip(tmp_path, driveway, window.start + timedelta(seconds=5), window.end),
        # Starts 2 s before the window and ends 4 s before it does.
        _clip(
            tmp_path,
            circle,
            window.start - timedelta(seconds=2),
            window.end - timedelta(seconds=4),
        ),
    ]
    result = asyncio.run(render_grid(inputs, window, CONFIG, tmp_path / "grid.mp4"))
    assert abs(result.duration - GRID_LEN) <= 0.5
    layout = grid_layout(3, GRID_W, GRID_H)
    regions = [fit_rect(CLIP_W, CLIP_H, layout.cells[i]) for i in range(3)]
    for t in (0.2, 1.2, 2.2, 3.2, 4.2, 5.2, 6.2, 7.2, 8.2, 9.2, 11.2):
        frame = frame_at(result.path, t)
        expected = second_code(GRID_BASE + timedelta(seconds=t))
        gate_r, drive_r, circle_r = (read_band(frame, r) for r in regions)
        assert gate_r.second == expected
        if t < 5:
            assert drive_r.second is None and drive_r.camera is None, t
            assert _is_black(frame, regions[1]), t
        else:
            assert drive_r.second == expected and drive_r.camera == camera_code(2), t
        if t < GRID_LEN - 4:
            assert circle_r.second == expected and circle_r.camera == camera_code(3), t
        else:
            assert circle_r.second is None and _is_black(frame, regions[2]), t


def test_grid_without_font_still_renders(tmp_path: Path) -> None:
    config = CONFIG.model_copy(
        update={"render": CONFIG.render.model_copy(update={"overlay_font": "/nonexistent.ttf"})}
    )
    window = _window(GRID_BASE, 4.0)
    inputs = [_clip(tmp_path, CAMERAS[0], window.start, window.end)]
    result = asyncio.run(render_grid(inputs, window, config, tmp_path / "g.mp4", plates=["A1"]))
    region = fit_rect(CLIP_W, CLIP_H, grid_layout(1, GRID_W, GRID_H).cells[0])
    assert read_band_at(result.path, 2.2, region).second == second_code(
        GRID_BASE + timedelta(seconds=2.2)
    )


def test_grid_dst_window_renders(tmp_path: Path) -> None:
    # 06:00:00 UTC on 2026-11-01 is the end of DST in America/New_York.
    start = datetime(2026, 11, 1, 5, 59, 58, tzinfo=UTC)
    window = _window(start, 4.0)
    inputs = [_clip(tmp_path, CAMERAS[0], window.start, window.end)]
    result = asyncio.run(render_grid(inputs, window, CONFIG, tmp_path / "g.mp4"))
    assert abs(result.duration - 4.0) <= 0.5


def test_grid_errors(tmp_path: Path) -> None:
    window = _window(GRID_BASE, 4.0)
    with pytest.raises(RenderError, match="no camera clips"):
        asyncio.run(render_grid([], window, CONFIG, tmp_path / "g.mp4"))
    missing = ClipInput(CAMERAS[0], tmp_path / "missing.mp4", window.start)
    with pytest.raises(RenderError, match="not found"):
        asyncio.run(render_grid([missing], window, CONFIG, tmp_path / "g.mp4"))
    with pytest.raises(RenderError, match="window is empty"):
        asyncio.run(render_grid([missing], _window(GRID_BASE, 0), CONFIG, tmp_path / "g.mp4"))


def test_ffmpeg_failure_carries_stderr_and_leaves_nothing(tmp_path: Path) -> None:
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"this is not a video" * 100)
    out = tmp_path / "out"
    window = _window(GRID_BASE, 4.0)
    with pytest.raises(RenderError) as info:
        asyncio.run(
            render_grid([ClipInput(CAMERAS[0], bad, GRID_BASE)], window, CONFIG, out / "g.mp4")
        )
    assert info.value.stderr
    assert info.value.stderr in str(info.value)
    assert "grid render failed" in str(info.value)
    assert list(out.iterdir()) == []


# -- Acceptance 4 -----------------------------------------------------------


def _detection(cam: str, start: float, end: float, ev: str) -> Detection:
    return Detection(
        event_id=ev,
        camera_key=cam,
        types=["vehicle"],
        start=SEQ_BASE + timedelta(seconds=start),
        end=SEQ_BASE + timedelta(seconds=end),
    )


def test_sequence_follows_plan(tmp_path: Path) -> None:
    window = _window(SEQ_BASE, 30.0)
    detections = [
        _detection("gate", 0, 4, "a"),
        _detection("driveway", 3, 9, "b"),
        # 11 s idle (cut down to the hold), then circle.
        _detection("circle", 20, 26, "c"),
    ]
    shots = plan_sequence(detections, window, PlannerParams.from_config(CONFIG))
    assert [s.camera_key for s in shots] == ["gate", "driveway", "circle"]
    assert shots[2].start > shots[1].end  # a cut forward in time
    clips = [_clip(tmp_path, cam, window.start, window.end) for cam in CAMERAS[:3]]
    result = asyncio.run(render_sequence(shots, clips, CONFIG, tmp_path / "sequence.mp4"))

    planned = sum(s.duration.total_seconds() for s in shots)
    assert abs(result.duration - planned) <= 0.5 * len(shots)
    assert (result.width, result.height) == (GRID_W, GRID_H)
    order = {c.key: c.order for c in CAMERAS}
    for shot, offset in zip(shots, output_offsets(shots), strict=True):
        length = shot.duration.total_seconds()
        x = 0.5
        while x < length:
            t = offset.total_seconds() + x
            reading = read_band_at(result.path, t)
            assert reading.camera == camera_code(order[shot.camera_key]), (shot, x)
            assert reading.second == second_code(shot.start + timedelta(seconds=x)), (shot, x)
            x += 1.0


def test_sequence_pads_missing_footage_with_black(tmp_path: Path) -> None:
    gate, driveway = CAMERAS[:2]
    shots = [
        Shot("gate", SEQ_BASE, SEQ_BASE + timedelta(seconds=3)),
        Shot("driveway", SEQ_BASE + timedelta(seconds=3), SEQ_BASE + timedelta(seconds=8)),
    ]
    clips = {
        # Ends 1 s before its shot does.
        "gate": _clip(tmp_path, gate, SEQ_BASE, SEQ_BASE + timedelta(seconds=2)),
        # Starts 2 s into its shot.
        "driveway": _clip(
            tmp_path, driveway, SEQ_BASE + timedelta(seconds=5), SEQ_BASE + timedelta(seconds=9)
        ),
    }
    result = asyncio.run(render_sequence(shots, clips, CONFIG, tmp_path / "s.mp4"))
    assert abs(result.duration - 8.0) <= 1.0
    expect: dict[float, int | None] = {0.5: 0, 1.5: 0, 2.5: None, 3.5: None, 4.5: None, 5.5: 1}
    for t, cam in expect.items():
        reading = read_band_at(result.path, t)
        assert reading.camera == cam, t
        if cam is not None:
            assert reading.second == second_code(SEQ_BASE + timedelta(seconds=t))


def test_sequence_shot_after_clip_end_is_black(tmp_path: Path) -> None:
    gate = CAMERAS[0]
    clip = _clip(tmp_path, gate, SEQ_BASE, SEQ_BASE + timedelta(seconds=3))
    shots = [
        Shot("gate", SEQ_BASE, SEQ_BASE + timedelta(seconds=2)),
        # Cut forward to a stretch the clip does not cover at all.
        Shot("gate", SEQ_BASE + timedelta(seconds=10), SEQ_BASE + timedelta(seconds=13)),
    ]
    result = asyncio.run(render_sequence(shots, [clip], CONFIG, tmp_path / "s.mp4"))
    assert abs(result.duration - 5.0) <= 1.0
    assert read_band_at(result.path, 0.5).camera == 0
    assert read_band_at(result.path, 3.5).camera is None


def test_sequence_errors(tmp_path: Path) -> None:
    clip = _clip(tmp_path, CAMERAS[0], SEQ_BASE, SEQ_BASE + timedelta(seconds=4))
    with pytest.raises(EmptyPlanError, match="no shots"):
        asyncio.run(render_sequence([], [clip], CONFIG, tmp_path / "s.mp4"))
    shot = Shot("porch", SEQ_BASE, SEQ_BASE + timedelta(seconds=2))
    with pytest.raises(RenderError, match="no clip for camera 'porch'"):
        asyncio.run(render_sequence([shot], [clip], CONFIG, tmp_path / "s.mp4"))
    assert not (tmp_path / "s.mp4").exists()


# -- Acceptance 5 -----------------------------------------------------------


def test_poster(grids: dict[int, Grid], tmp_path: Path) -> None:
    grid = grids[4]
    detections = [_detection("gate", 0, 4, "a")]
    at = poster_offset(detections, grid.window)
    dest = tmp_path / "poster.jpg"
    result = asyncio.run(render_poster(grid.result.path, at, dest))
    data = dest.read_bytes()
    assert data[:3] == b"\xff\xd8\xff" and data[-2:] == b"\xff\xd9"
    stream = _streams(dest)[0]
    assert stream["codec_name"] == "mjpeg"
    assert stream["width"] == POSTER_WIDTH == result.width
    assert result.height == 360  # 480x270 scaled to 640 wide
    # A time past the end still yields a frame.
    late = asyncio.run(render_poster(grid.result.path, 999.0, tmp_path / "late.jpg"))
    assert late.width == POSTER_WIDTH
    with pytest.raises(RenderError):
        asyncio.run(render_poster(tmp_path / "nope.mp4", 1.0, tmp_path / "x.jpg"))


# -- Acceptance 6 -----------------------------------------------------------


def test_outputs_play_in_chrome(grids: dict[int, Grid], tmp_path: Path) -> None:
    clips = [_clip(tmp_path, CAMERAS[0], SEQ_BASE, SEQ_BASE + timedelta(seconds=4))]
    shots = [Shot("gate", SEQ_BASE, SEQ_BASE + timedelta(seconds=3))]
    seq = asyncio.run(render_sequence(shots, clips, CONFIG, tmp_path / "s.mp4"))
    for path in (grids[4].result.path, seq.path):
        streams = _streams(path)
        assert len(streams) == 1, "video only, no audio"
        video = streams[0]
        assert video["codec_type"] == "video" and video["codec_name"] == "h264"
        assert video["profile"] in ("High", "Main")
        assert video["pix_fmt"] == "yuv420p"
        assert video["r_frame_rate"] == "5/1"
        atoms = _top_level_atoms(path)
        assert "moov" in atoms and "mdat" in atoms
        assert atoms.index("moov") < atoms.index("mdat"), atoms
