"""C1: FakeProtectGateway and the synthetic clip color band."""

from __future__ import annotations

import asyncio
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from c0_samples import make_config
from protect_visits.gateway import ExportError, ProtectGateway
from protect_visits.models import ProtectCamera
from protect_visits.protect.cameras import CameraMappingError
from protect_visits.testing import (
    BAND_MODULUS,
    FakeClock,
    FakeProtectGateway,
    ScriptedDetection,
    ScriptedPlate,
    band_camera_at,
    band_color,
    band_second_at,
    camera_code,
    code_distance,
    decode_band_color,
    fake_camera_id,
    frame_at,
    nearest_wall_second,
    read_band,
    read_band_at,
    second_code,
    synthetic_clip_args,
    ups_scenario,
    webhook_payload,
)

BASE = datetime(2026, 12, 17, 19, 2, 3, 400000, tzinfo=UTC)
CFG = make_config()


def at(sec: float) -> datetime:
    return BASE + timedelta(seconds=sec)


def fake(clock: FakeClock, *dets: ScriptedDetection, **kwargs: object) -> FakeProtectGateway:
    return FakeProtectGateway(CFG, list(dets), clock=clock, **kwargs)  # type: ignore[arg-type]


# -- band encoding (pure) ----------------------------------------------------


def test_band_palette_round_trips_and_excludes_black() -> None:
    colors = {band_color(k) for k in range(BAND_MODULUS)}
    assert len(colors) == BAND_MODULUS
    assert (0, 0, 0) not in colors
    for k in range(BAND_MODULUS):
        r, g, b = band_color(k)
        assert decode_band_color((r, g, b)) == k
        assert decode_band_color((r + 20 if r < 200 else r - 20, g, b)) == k
    assert decode_band_color((0, 0, 0)) is None
    assert decode_band_color((64, 0, 0)) is None  # halfway between levels
    with pytest.raises(ValueError):
        band_color(26)


def test_second_code_and_recovery() -> None:
    t = datetime(2026, 12, 17, 19, 2, 3, 999999, tzinfo=UTC)
    code = second_code(t)
    assert code == int(t.timestamp()) % 26
    assert second_code(t + timedelta(microseconds=1)) == (code + 1) % 26
    assert nearest_wall_second(code, t + timedelta(seconds=12)) == t.replace(microsecond=0)
    assert nearest_wall_second(code, t - timedelta(seconds=12)) == t.replace(microsecond=0)
    assert code_distance(25, 0) == 1 and code_distance(3, 3) == 0 and code_distance(0, 13) == 13
    assert camera_code(1) == 0 and camera_code(5) == 4


def test_synthetic_clip_args_are_a_list_without_shell() -> None:
    args = synthetic_clip_args(
        Path("/tmp/x.part"), BASE, at(3), label=None, label_file=None, cam_code=2
    )
    assert args[0] == "ffmpeg" and args[-1] == "/tmp/x.part"
    assert "-f" in args and "mp4" in args and "libx264" in args
    assert any("testsrc=size=320x180:rate=5" in a for a in args)
    with pytest.raises(ValueError):
        synthetic_clip_args(Path("x"), BASE, BASE, label=None, label_file=None, cam_code=0)


# -- scripted events ----------------------------------------------------------


async def test_events_become_visible_and_end_with_the_clock() -> None:
    clock = FakeClock(at(-5))
    gw = fake(clock, ScriptedDetection("gate", at(0), at(8), event_id="g1"))
    assert isinstance(gw, ProtectGateway)
    await gw.connect()
    assert await gw.get_event("g1") is None  # not yet started
    clock.set(at(1))
    det = await gw.get_event("g1")
    assert det is not None and det.end is None and det.camera_key == "gate"
    clock.set(at(8))
    det = await gw.get_event("g1")
    assert det is not None and det.end == at(8)
    assert gw.get_event_calls == ["g1", "g1", "g1"]
    assert await gw.get_event("nope") is None


async def test_visible_after_delay_and_never_ending() -> None:
    clock = FakeClock(at(0.5))
    gw = fake(
        clock,
        ScriptedDetection("circle", at(0), None, visible_after_seconds=2, event_id="c1"),
    )
    assert await gw.get_event("c1") is None
    clock.set(at(2))
    det = await gw.get_event("c1")
    assert det is not None and det.end is None
    clock.set(at(10_000))
    det = await gw.get_event("c1")
    assert det is not None and det.end is None
    gw.set_end("c1", at(30))
    det = await gw.get_event("c1")
    assert det is not None and det.end == at(30)


async def test_list_events_overlap_and_camera_filter() -> None:
    clock = FakeClock(at(300))
    gw = fake(clock, *ups_scenario(BASE))
    ids = {gw.protect_id("gate"), gw.protect_id("circle")}
    got = await gw.list_events(at(100), at(209), ids)
    # circle 14-200 overlaps; gate 0-8 ended before; gate 210-218 starts after
    assert [d.event_id for d in got] == ["ups-3"]
    everything = await gw.list_events(at(-60), at(400), gw.camera_map.protect_ids())
    assert [d.event_id for d in everything] == [f"ups-{i}" for i in range(1, 7)]
    assert gw.list_events_calls[0] == (at(100), at(209), frozenset(ids))


async def test_ongoing_events_listed_with_null_end() -> None:
    clock = FakeClock(at(100))
    gw = fake(clock, *ups_scenario(BASE))
    got = await gw.list_events(at(0), at(100), gw.camera_map.protect_ids())
    ends = {d.event_id: d.end for d in got}
    assert ends == {"ups-1": at(8), "ups-2": at(15), "ups-3": None, "ups-4": None}


async def test_plate_reads_go_through_the_real_parser() -> None:
    clock = FakeClock(at(5))
    gw = fake(
        clock,
        ScriptedDetection(
            "driveway",
            at(0),
            at(10),
            ("vehicle", "licensePlate"),
            event_id="d1",
            plates=[
                ScriptedPlate("abc-123", confidence=70, matched_name="UPS", at_offset_seconds=1),
                ScriptedPlate("ABC 123", confidence=90, thumbnail_type="licensePlate"),
                ScriptedPlate("later 1", at_offset_seconds=8),
                "nm 1",
            ],
        ),
    )
    reads = await gw.get_plate_reads("d1")
    assert [(r.plate, r.raw, r.confidence, r.direction_hint) for r in reads] == [
        ("ABC123", "ABC 123", 90, "incoming"),
        ("NM1", "nm 1", 90, "incoming"),
    ]
    clock.set(at(9))
    assert [r.plate for r in await gw.get_plate_reads("d1")] == ["ABC123", "LATER1", "NM1"]
    assert await gw.get_plate_reads("unknown") == []
    raw = gw.raw_event("d1")
    assert raw is not None and raw["camera"] == fake_camera_id("driveway")


async def test_scripting_helpers() -> None:
    gw = fake(FakeClock(BASE))
    eid = gw.add_detection(ScriptedDetection("porch", at(1), at(2), ("person",)))
    assert eid == "fakeev0001"
    assert gw.event_ids == [eid]
    with pytest.raises(ValueError):
        gw.add_detection(ScriptedDetection("porch", at(1), at(2), event_id=eid))
    with pytest.raises(KeyError):
        gw.add_detection(ScriptedDetection("shed", at(1), at(2)))
    sig = gw.signal_for(eid)
    assert (sig.camera_protect_id, sig.event_id, sig.kind, sig.source) == (
        "cam-porch",
        eid,
        "person",
        "webhook",
    )
    assert gw.signal_for(eid, with_event_id=False, source="reconcile").event_id is None
    assert gw.expected_detection(eid).types == ["person"]
    body = gw.webhook_payload(eid)
    trig = body["alarm"]["triggers"][0]
    assert trig == {
        "device": "cam-porch",
        "eventId": eid,
        "key": "person",
        "zones": {"line": [], "loiter": [], "zone": [1]},
    }
    assert body["timestamp"] == int(at(1).timestamp() * 1000)
    assert "eventId" not in webhook_payload("cam-gate", None)["alarm"]["triggers"][0]


async def test_connect_validates_mapping() -> None:
    gw = fake(FakeClock(BASE), missing_cameras=["porch"])
    with pytest.raises(CameraMappingError, match="Porch"):
        await gw.connect()
    gw2 = fake(FakeClock(BASE), extra_cameras=[ProtectCamera(id="x", name="Backyard")])
    await gw2.connect()
    assert gw2.connected and gw2.connect_calls == 1
    assert {c.name for c in await gw2.list_cameras()} >= {"Backyard", "Gate"}


# -- exports ------------------------------------------------------------------


async def test_export_writes_band_encoded_clip_via_part(tmp_path: Path) -> None:
    gw = fake(FakeClock(at(60)))
    dest = tmp_path / "clips" / "driveway.mp4"
    await gw.export_clip(gw.protect_id("driveway"), at(0), at(6), dest)
    [call] = gw.export_calls
    assert call.ok and call.part == tmp_path / "clips" / "driveway.part"
    assert not call.part.exists()
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name,width,height,pix_fmt:format=duration",
            "-of",
            "default=nw=1",
            str(dest),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "codec_name=h264" in out and "width=320" in out and "height=180" in out
    assert "pix_fmt=yuv420p" in out
    duration = float(out.split("duration=")[1].split()[0])
    assert abs(duration - 6.0) < 0.3
    # mid-second samples decode to the wall-clock second and the camera
    for t in (0.1, 1.1, 2.6, 4.6, 5.5):
        reading = read_band_at(dest, t)
        assert reading.second == second_code(at(t)), t
        assert reading.camera == camera_code(CFG.camera("driveway").order)
    frame = frame_at(dest, 3.0)
    assert (frame.width, frame.height) == (320, 180)


async def test_export_is_deterministic(tmp_path: Path) -> None:
    gw = fake(FakeClock(at(60)))
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    await gw.export_clip(gw.protect_id("gate"), at(0), at(2), a)
    await gw.export_clip(gw.protect_id("gate"), at(0), at(2), b)
    assert a.read_bytes() == b.read_bytes()


async def test_export_without_font_still_works(tmp_path: Path) -> None:
    gw = fake(FakeClock(at(60)), font_path=tmp_path / "missing.ttf")
    dest = tmp_path / "porch.mp4"
    await gw.export_clip(gw.protect_id("porch"), at(0), at(2), dest)
    assert band_second_at(dest, 0.5) == second_code(at(0.5))
    assert band_camera_at(dest, 0.5) == camera_code(4)


async def test_fail_exports_by_camera_and_attempt(tmp_path: Path) -> None:
    gw = fake(FakeClock(at(60)), fail_exports={"gate": [1, 2], "circle": "always"})
    gate, circle = gw.protect_id("gate"), gw.protect_id("circle")
    for attempt in (1, 2):
        with pytest.raises(ExportError, match=f"attempt {attempt}"):
            await gw.export_clip(gate, at(0), at(1), tmp_path / "gate.mp4")
    await gw.export_clip(gate, at(0), at(1), tmp_path / "gate.mp4")
    for _ in range(4):
        with pytest.raises(ExportError):
            await gw.export_clip(circle, at(0), at(1), tmp_path / "circle.mp4")
    with pytest.raises(ExportError, match="unknown camera"):
        await gw.export_clip("cam-shed", at(0), at(1), tmp_path / "shed.mp4")
    with pytest.raises(ExportError, match="empty"):
        await gw.export_clip(gate, at(1), at(1), tmp_path / "g2.mp4")
    assert gw.export_attempts["gate"] == 4 and gw.export_attempts["circle"] == 4
    assert [c.ok for c in gw.export_calls if c.camera_key == "gate"] == [
        False,
        False,
        True,
        False,
    ]
    assert not (tmp_path / "circle.mp4").exists()
    assert not list(tmp_path.glob("*.part"))


async def test_concurrency_is_instrumented(tmp_path: Path) -> None:
    gw = fake(FakeClock(at(60)), export_delay_seconds=0.05)
    keys = ["gate", "driveway", "circle"]
    sem = asyncio.Semaphore(2)

    async def one(key: str) -> None:
        async with sem:
            await gw.export_clip(gw.protect_id(key), at(0), at(1), tmp_path / f"{key}.mp4")

    await asyncio.gather(*(one(k) for k in keys))
    assert gw.max_concurrent_exports == 2
    assert gw.current_exports == 0


async def test_band_survives_scaling_into_a_grid_tile(tmp_path: Path) -> None:
    """Decode the band after scaling into a 2x2 grid cell, as the renderer would."""
    gw = fake(FakeClock(at(60)))
    clip = tmp_path / "gate.mp4"
    await gw.export_clip(gw.protect_id("gate"), at(0), at(4), clip)
    grid = tmp_path / "grid.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            str(clip),
            "-vf",
            "scale=480:270,pad=960:540:480:270:black,fps=15",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            str(grid),
        ],
        check=True,
    )
    region = (480.0, 270.0, 480.0, 270.0)
    for t in (0.3, 1.4, 3.5):
        frame = frame_at(grid, t)
        reading = read_band(frame, region)
        assert reading.second == second_code(at(t)), t
        assert reading.camera == camera_code(1)
        # the empty (black) cell decodes as nothing
        assert read_band(frame, (0.0, 0.0, 480.0, 270.0)).second is None


def test_frame_at_past_end_raises(tmp_path: Path) -> None:
    gw = fake(FakeClock(at(60)))
    clip = tmp_path / "gate.mp4"
    asyncio.run(gw.export_clip(gw.protect_id("gate"), at(0), at(1), clip))
    with pytest.raises(ValueError, match="no frame"):
        frame_at(clip, 30.0)
    with pytest.raises(ValueError, match="ffprobe"):
        frame_at(tmp_path / "missing.mp4", 0.0)
