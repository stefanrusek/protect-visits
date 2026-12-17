"""C1: event parsing, plate extraction and camera mapping (pure code)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from c0_samples import make_config
from protect_visits.models import Detection, PlateRead, ProtectCamera
from protect_visits.protect import (
    CameraMappingError,
    detection_from_raw,
    extract_plate_reads,
    map_cameras,
    normalize_plate,
)
from protect_visits.protect.events import event_camera_id, is_smart_detect_event, ms_to_datetime

FIXTURES = Path(__file__).parent / "fixtures" / "protect"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def ms(y: int, mo: int, d: int, h: int, mi: int, s: int, msec: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, s, msec * 1000, tzinfo=UTC)


CFG = make_config()
GATE = CFG.camera("gate")
DRIVEWAY = CFG.camera("driveway")
PORCH = CFG.camera("porch")
CIRCLE = CFG.camera("circle")


# -- acceptance 1: fixtures -> models ---------------------------------------


def test_vehicle_with_plate_detection_and_reads() -> None:
    raw = load("event_vehicle_plate.json")
    assert event_camera_id(raw) == "6763a1f0000000000000c001"
    assert is_smart_detect_event(raw)
    assert detection_from_raw(raw, "gate") == Detection(
        event_id="6763b2a10000000000000e01",
        camera_key="gate",
        types=["vehicle", "licensePlate"],
        start=ms(2026, 12, 17, 19, 2, 3, 123),
        end=ms(2026, 12, 17, 19, 2, 11, 456),
    )
    reads = extract_plate_reads(raw, GATE)
    assert reads == [
        PlateRead(
            plate="ABC123",
            raw="ABC 123",  # the licensePlate thumbnail has the higher confidence
            camera_key="gate",
            event_id="6763b2a10000000000000e01",
            at=ms(2026, 12, 17, 19, 2, 5, 600),
            confidence=93,
            matched_name="UPS truck",
            direction_hint="outgoing",
        ),
        PlateRead(
            plate="XYZ789",
            raw="xyz 789",
            camera_key="gate",
            event_id="6763b2a10000000000000e01",
            at=ms(2026, 12, 17, 19, 2, 8),
            confidence=61,
            matched_name=None,  # group without a match
            direction_hint="outgoing",
        ),
    ]


def test_vehicle_without_plate() -> None:
    raw = load("event_vehicle_no_plate.json")
    det = detection_from_raw(raw, "driveway")
    assert det.types == ["vehicle"]
    assert det.end == ms(2026, 12, 17, 19, 2, 18, 250)
    assert extract_plate_reads(raw, DRIVEWAY) == []


def test_person_event_has_no_plate_even_with_named_face() -> None:
    raw = load("event_person.json")
    det = detection_from_raw(raw, "porch")
    assert det.types == ["person"]
    assert det.start == ms(2026, 12, 17, 19, 2, 33)
    assert extract_plate_reads(raw, PORCH) == []


def test_ongoing_event_has_no_end() -> None:
    raw = load("event_ongoing.json")
    det = detection_from_raw(raw, "circle")
    assert det.end is None
    assert det.start == ms(2026, 12, 17, 19, 2, 17)
    assert extract_plate_reads(raw, CIRCLE) == []


def test_events_list_fixture_has_expected_kinds() -> None:
    events = load("events_list.json")
    smart = [e for e in events if is_smart_detect_event(e)]
    assert len(events) == 6
    assert len(smart) == 5  # the motion event is not a smart detection


# -- acceptance 2: normalization --------------------------------------------


@pytest.mark.parametrize(
    ("raw", "plate"),
    [
        ("abc-123", "ABC123"),
        ("ABC 123", "ABC123"),
        ("  a b-c\t1 2 3 ", "ABC123"),
        ("7xyz--99", "7XYZ99"),
    ],
)
def test_normalize_plate(raw: str, plate: str) -> None:
    assert normalize_plate(raw) == plate


def test_raw_is_kept_and_direction_hint_copied() -> None:
    raw_event = {
        "id": "e1",
        "metadata": {"detectedThumbnails": [{"type": "vehicle", "name": "abc-123"}]},
    }
    [read] = extract_plate_reads(raw_event, DRIVEWAY)
    assert read.plate == "ABC123"
    assert read.raw == "abc-123"
    assert read.direction_hint == "incoming"
    assert read.at is None and read.confidence is None and read.matched_name is None


# -- tolerance ---------------------------------------------------------------


def test_snake_case_payload_is_accepted() -> None:
    raw = {
        "id": "e2",
        "type": "smartDetectZone",
        "start": "2026-12-17T19:02:03.123Z",
        "end": None,
        "camera_id": "cam",
        "smart_detect_types": ["vehicle", "vehicle"],
        "metadata": {
            "detected_thumbnails": [
                {
                    "type": "licensePlate",
                    "name": "ab 12",
                    "confidence": 70.6,
                    "clock_best_wall": 1797534125500,
                    "group": {"matched_name": "Neighbour"},
                }
            ]
        },
    }
    assert event_camera_id(raw) == "cam"
    det = detection_from_raw(raw, "gate")
    assert det.types == ["vehicle"]
    assert det.start == ms(2026, 12, 17, 19, 2, 3, 123)
    [read] = extract_plate_reads(raw, GATE)
    assert (read.plate, read.confidence, read.matched_name) == ("AB12", 71, "Neighbour")


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        {"detectedThumbnails": None},
        {"detectedThumbnails": "nope"},
        {
            "detectedThumbnails": [
                "bad",
                {"type": "vehicle"},
                {"type": "vehicle", "name": None},
                {"type": "vehicle", "name": " - "},
                {"type": "person", "name": "ABC123"},
                {"type": "vehicle", "name": "ABC123", "clockBestWall": "garbage"},
            ]
        },
    ],
)
def test_malformed_thumbnails_are_skipped(metadata: Any) -> None:
    reads = extract_plate_reads({"id": "e3", "metadata": metadata}, GATE)
    assert all(r.plate == "ABC123" and r.at is None for r in reads)
    assert len(reads) <= 1


def test_detection_requires_id_and_start() -> None:
    with pytest.raises(ValueError, match="no id"):
        detection_from_raw({"start": 1}, "gate")
    with pytest.raises(ValueError, match="no start"):
        detection_from_raw({"id": "x"}, "gate")


def test_ms_to_datetime_forms() -> None:
    assert ms_to_datetime(None) is None
    assert ms_to_datetime(0) == datetime(1970, 1, 1, tzinfo=UTC)
    assert ms_to_datetime("1000") == datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)
    assert ms_to_datetime("2026-12-17T19:02:03") == ms(2026, 12, 17, 19, 2, 3)
    with pytest.raises(ValueError):
        ms_to_datetime(["x"])


def test_event_camera_id_embedded_object() -> None:
    assert event_camera_id({"camera": {"id": "abc"}}) == "abc"
    assert event_camera_id({}) is None


# -- acceptance 3: camera mapping -------------------------------------------


def protect_cameras() -> list[ProtectCamera]:
    return [
        ProtectCamera(id=c["id"], name=c["name"]) for c in load("bootstrap_cameras.json")["cameras"]
    ]


def test_mapping_is_case_insensitive() -> None:
    cmap = map_cameras(CFG.cameras_by_order, protect_cameras())
    assert cmap.key_to_id == {
        "gate": "6763a1f0000000000000c001",
        "driveway": "6763a1f0000000000000c002",
        "circle": "6763a1f0000000000000c003",
        "porch": "6763a1f0000000000000c004",
        "garage": "6763a1f0000000000000c005",
    }
    assert cmap.key_for("6763a1f0000000000000c006") is None  # Backyard is out of scope
    assert cmap.protect_ids() == set(cmap.key_to_id.values())
    assert cmap.camera("porch").name == "Porch"
    with pytest.raises(KeyError):
        cmap.camera("nope")


def test_missing_camera_lists_protect_names() -> None:
    cams = [c for c in protect_cameras() if c.name != "Porch"]
    with pytest.raises(CameraMappingError) as info:
        map_cameras(CFG.cameras_by_order, cams)
    msg = str(info.value)
    assert "camera 'porch': no Protect camera named 'Porch'" in msg
    for name in ("Backyard", "circle", "Driveway", "GARAGE", "Gate"):
        assert repr(name) in msg


def test_two_missing_and_no_cameras() -> None:
    with pytest.raises(CameraMappingError, match=r"Protect cameras: \(none\)") as info:
        map_cameras(CFG.cameras_by_order, [])
    assert str(info.value).count("no Protect camera named") == 5


def test_ambiguous_camera_name() -> None:
    cams = [*protect_cameras(), ProtectCamera(id="dup", name="gate ")]
    with pytest.raises(CameraMappingError, match="2 Protect cameras are named 'Gate'"):
        map_cameras(CFG.cameras_by_order, cams)
