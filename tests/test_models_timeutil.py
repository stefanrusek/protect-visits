from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from protect_visits.models import Detection, DetectionSignal, Visit, VisitState
from protect_visits.timeutil import ensure_utc, parse_iso, to_iso_z, utc_now


def test_utc_now_is_aware_utc() -> None:
    now = utc_now()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)


def test_to_iso_z_fixed_width_and_sortable() -> None:
    a = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
    b = a + timedelta(microseconds=500_000)
    assert to_iso_z(a) == "2026-12-17T10:00:00.000000Z"
    assert to_iso_z(b) == "2026-12-17T10:00:00.500000Z"
    assert sorted([to_iso_z(b), to_iso_z(a)]) == [to_iso_z(a), to_iso_z(b)]
    est = timezone(timedelta(hours=-5))
    assert to_iso_z(datetime(2026, 12, 17, 5, 0, tzinfo=est)) == "2026-12-17T10:00:00.000000Z"


def test_parse_iso_round_trip_and_offsets() -> None:
    dt = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
    assert parse_iso(to_iso_z(dt)) == dt
    assert parse_iso("2026-01-02T03:04:05Z") == dt.replace(microsecond=0)
    assert parse_iso("2026-01-01T22:04:05-05:00") == dt.replace(microsecond=0)
    assert parse_iso("2026-01-02T03:04:05Z").tzinfo is UTC
    with pytest.raises(ValueError):
        parse_iso("2026-01-02T03:04:05")
    with pytest.raises(ValueError):
        parse_iso("yesterday")


def test_ensure_utc_rejects_naive() -> None:
    with pytest.raises(ValueError):
        ensure_utc(datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        to_iso_z(datetime(2026, 1, 1))


def test_models_reject_naive_and_normalize_to_utc() -> None:
    with pytest.raises(ValidationError):
        Detection(
            event_id="e", camera_key="gate", types=["vehicle"], start=datetime(2026, 1, 1), end=None
        )
    est = timezone(timedelta(hours=-5))
    d = Detection(
        event_id="e",
        camera_key="gate",
        types=["vehicle"],
        start=datetime(2026, 1, 1, 7, 0, tzinfo=est),
        end=None,
    )
    assert d.start.tzinfo is UTC and d.start.hour == 12
    assert d.model_dump(mode="json")["start"] == "2026-01-01T12:00:00.000000Z"
    assert Detection.model_validate_json(d.model_dump_json()) == d


def test_signal_and_visit_state() -> None:
    s = DetectionSignal(
        camera_protect_id="cam1",
        event_id=None,
        kind="vehicle",
        received_at=utc_now(),
        source="webhook",
    )
    assert s.event_id is None
    with pytest.raises(ValidationError):
        DetectionSignal.model_validate({**s.model_dump(), "source": "carrier-pigeon"})
    assert [v.value for v in VisitState] == [
        "open",
        "closed",
        "exporting",
        "rendering",
        "ready",
        "failed",
    ]
    assert VisitState("ready") is VisitState.READY
    assert set(Visit.model_fields) == {
        "id",
        "state",
        "opened_at",
        "closed_at",
        "start",
        "end",
        "capped",
        "detections",
        "plates",
        "error",
        "replayed",
    }
