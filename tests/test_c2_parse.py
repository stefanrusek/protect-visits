"""C2: pure payload parsing and camera resolution."""

from __future__ import annotations

from typing import Any

import pytest

from protect_visits.models import ProtectCamera
from protect_visits.worker.webhook import (
    CameraDirectory,
    PayloadError,
    parse_alarm,
    parse_alarm_payload,
)
from test_c2_support import (
    BACKYARD_ID,
    DRIVEWAY_ID,
    GATE_ID,
    GATE_MAC,
    NOW,
    PROTECT_CAMERAS,
    config,
    directory,
    example_payload,
)


def test_spec_example_yields_one_signal() -> None:  # acceptance 1
    signals = parse_alarm_payload(example_payload(), NOW, directory())
    assert len(signals) == 1
    s = signals[0]
    assert s.camera_protect_id == GATE_ID
    assert s.event_id == "67b0c0ffee"
    assert s.kind == "vehicle"
    assert s.received_at == NOW
    assert s.source == "webhook"


def test_parse_alarm_reports_camera_key() -> None:
    parsed = parse_alarm(example_payload(), NOW, directory())
    assert [a.camera_key for a in parsed.accepted] == ["gate"]
    assert parsed.dropped_devices == []


def test_multiple_triggers_and_out_of_scope_dropped() -> None:  # acceptance 2
    payload = example_payload()
    payload["alarm"]["triggers"] = [
        {"device": GATE_ID, "eventId": "e1", "key": "vehicle"},
        {"device": BACKYARD_ID, "eventId": "e2", "key": "vehicle"},
        {"device": DRIVEWAY_ID, "eventId": "e3", "key": "person"},
        {"device": "000000000000000000000000", "eventId": "e4", "key": "vehicle"},
    ]
    parsed = parse_alarm(payload, NOW, directory())
    assert [(s.camera_protect_id, s.event_id, s.kind) for s in parsed.signals] == [
        (GATE_ID, "e1", "vehicle"),
        (DRIVEWAY_ID, "e3", "person"),
    ]
    assert [a.camera_key for a in parsed.accepted] == ["gate", "driveway"]
    assert parsed.dropped_devices == [BACKYARD_ID, "000000000000000000000000"]


def test_trigger_without_event_id() -> None:
    payload = example_payload()
    del payload["alarm"]["triggers"][0]["eventId"]
    payload["alarm"]["triggers"].append({"device": DRIVEWAY_ID, "eventId": "", "key": "vehicle"})
    signals = parse_alarm_payload(payload, NOW, directory())
    assert [s.event_id for s in signals] == [None, None]


def test_trigger_without_key_uses_condition_then_unknown() -> None:
    payload = example_payload()
    del payload["alarm"]["triggers"][0]["key"]
    assert parse_alarm_payload(payload, NOW, directory())[0].kind == "vehicle"
    del payload["alarm"]["conditions"]
    assert parse_alarm_payload(payload, NOW, directory())[0].kind == "unknown"


@pytest.mark.parametrize("triggers", ["missing", [], None, "junk", [{"eventId": "x"}]])
def test_no_triggers_falls_back_to_sources(triggers: object) -> None:
    payload = example_payload()
    alarm = payload["alarm"]
    alarm["sources"] = [
        {"device": GATE_ID, "type": "include"},
        {"device": DRIVEWAY_ID},
        {"device": GATE_ID, "type": "include"},  # duplicate device: one signal
        {"device": BACKYARD_ID, "type": "include"},  # out of scope
        {"device": "65a1000000000000000000a4", "type": "exclude"},  # porch, excluded
        "junk",
    ]
    if triggers == "missing":
        del alarm["triggers"]
    else:
        alarm["triggers"] = triggers
    parsed = parse_alarm(payload, NOW, directory())
    assert [(s.camera_protect_id, s.event_id, s.kind) for s in parsed.signals] == [
        (GATE_ID, None, "vehicle"),
        (DRIVEWAY_ID, None, "vehicle"),
    ]
    assert parsed.dropped_devices == [BACKYARD_ID]


def test_sources_fallback_kind_unknown_without_conditions() -> None:
    payload: dict[str, Any] = {"alarm": {"sources": [{"device": GATE_ID}]}}
    signals = parse_alarm_payload(payload, NOW, directory())
    assert [(s.kind, s.event_id) for s in signals] == [("unknown", None)]


def test_unknown_fields_and_junk_entries_ignored() -> None:
    payload = example_payload()
    payload["extra"] = {"anything": [1, 2]}
    payload["alarm"]["new_field"] = True
    payload["alarm"]["conditions"] = "junk"
    payload["alarm"]["triggers"] += [
        "junk",
        None,
        {"device": None},
        {"device": 12, "eventId": "x"},  # numeric device: stringified, unknown
        {"device": GATE_ID, "eventId": 12345, "key": "licensePlate", "zones": "?"},
    ]
    parsed = parse_alarm(payload, NOW, directory())
    assert [(s.event_id, s.kind) for s in parsed.signals] == [
        ("67b0c0ffee", "vehicle"),
        ("12345", "licensePlate"),
    ]
    assert parsed.dropped_devices == ["12"]


def test_empty_alarm_yields_nothing() -> None:
    assert parse_alarm_payload({"alarm": {}}, NOW, directory()) == []


@pytest.mark.parametrize("payload", [None, [], "x", 1, {}, {"alarm": None}, {"alarm": []}])
def test_not_an_alarm_payload(payload: object) -> None:
    with pytest.raises(PayloadError):
        parse_alarm_payload(payload, NOW, directory())


def test_naive_received_at_rejected() -> None:
    with pytest.raises(ValueError):
        parse_alarm_payload(example_payload(), NOW.replace(tzinfo=None), directory())


# -- CameraDirectory ----------------------------------------------------------------


def test_directory_resolves_by_id_alias_and_name() -> None:
    d = directory()
    for device in (
        GATE_ID,
        GATE_ID.upper(),
        f"  {GATE_ID} ",
        GATE_MAC,  # alias, with separators
        GATE_MAC.replace(":", "").lower(),
        "gate",  # Protect camera name, case-insensitive
    ):
        resolved = d(device)
        assert resolved is not None, device
        assert resolved.protect_id == GATE_ID
        assert resolved.camera.key == "gate"
    assert d(BACKYARD_ID) is None
    assert d("Backyard") is None
    assert d("") is None


def test_directory_empty_until_updated_and_reports_missing() -> None:
    cfg = config()
    d = CameraDirectory(cfg)
    assert d(GATE_ID) is None
    assert d("Gate") is None
    missing = d.update(
        [ProtectCamera(id="x1", name="GATE"), ProtectCamera(id="x2", name="Shed")],
        aliases={"mac-of-nothing": "nope", "": "x1"},
    )
    assert missing == ["driveway", "circle", "porch", "garage"]
    resolved = d("x1")
    assert resolved is not None and resolved.camera.key == "gate"
    assert d("macofnothing") is None
    assert d.update(PROTECT_CAMERAS) == []
    assert d("x1") is None  # replaced, not merged
