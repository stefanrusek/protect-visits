"""C9 acceptance 1 (stats math): plate statistics on a fixture set with known answers.

Fixture (``now`` = NOW, every visit starts 1 hour after the "k days ago" mark):

=====  =========  =====  ==========================================================
visit  state      days   detections (camera: types, plate read)
=====  =========  =====  ==========================================================
V1     ready      1      gate vehicle ABC123 ("ABC 123"); driveway vehicle ABC123 ("abc-123")
V2     ready      2      gate vehicle ABC123 ("ABC123"); porch person
V3     ready      3      gate vehicle A8C123; driveway vehicle+licensePlate ABC123 ("ABC123")
V4     ready      4      circle vehicle; garage vehicle XYZ789 ("XYZ789")
V5     failed     5      driveway vehicle XYZ789 ("XYZ 789")
V6     ready      6      circle vehicle; driveway vehicle
V7     ready      40     gate vehicle ABC123 (outside 30 days)
V8     rendering  1      gate vehicle QQQ111 (not finished)
=====  =========  =====  ==========================================================
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from ulid import ULID

from protect_visits import db
from protect_visits.config import Config
from protect_visits.models import Detection, PlateRead, Visit, VisitState
from protect_visits.timeutil import to_iso_z
from test_c9_support import NOW, build_client, catalog, open_config

DIRECTIONS = {"gate": "outgoing", "driveway": "incoming", "garage": "outgoing"}

# (camera, types, (plate, raw) or None)
Spec = tuple[str, list[str], tuple[str, str] | None]


def start_of(days: int) -> datetime:
    return NOW - timedelta(days=days) + timedelta(hours=1)


def build(name: str, days: int, specs: list[Spec], state: VisitState = VisitState.READY) -> Visit:
    s = start_of(days)
    detections: list[Detection] = []
    plates: list[PlateRead] = []
    for i, (camera, types, plate) in enumerate(specs):
        event_id = f"{name}-{i}"
        detections.append(
            Detection(
                event_id=event_id,
                camera_key=camera,
                types=types,
                start=s + timedelta(seconds=5 * i),
                end=s + timedelta(seconds=5 * i + 4),
            )
        )
        if plate is not None:
            plates.append(
                PlateRead(
                    plate=plate[0],
                    raw=plate[1],
                    camera_key=camera,
                    event_id=event_id,
                    at=s + timedelta(seconds=5 * i + 1),
                    confidence=80,
                    matched_name=None,
                    direction_hint=DIRECTIONS.get(camera, "unknown"),
                )
            )
    return Visit(
        id=str(ULID.from_datetime(s)),
        state=state,
        opened_at=s,
        closed_at=s + timedelta(seconds=60),
        start=s,
        end=s + timedelta(seconds=5 * len(specs)),
        capped=False,
        detections=detections,
        plates=plates,
        error=None if state is not VisitState.FAILED else "render failed",
    )


V = ["vehicle"]
FIXTURE: dict[str, Visit] = {
    "V1": build(
        "V1", 1, [("gate", V, ("ABC123", "ABC 123")), ("driveway", V, ("ABC123", "abc-123"))]
    ),
    "V2": build("V2", 2, [("gate", V, ("ABC123", "ABC123")), ("porch", ["person"], None)]),
    "V3": build(
        "V3",
        3,
        [
            ("gate", V, ("A8C123", "A8C123")),
            ("driveway", ["vehicle", "licensePlate"], ("ABC123", "ABC123")),
        ],
    ),
    "V4": build("V4", 4, [("circle", V, None), ("garage", V, ("XYZ789", "XYZ789"))]),
    "V5": build("V5", 5, [("driveway", V, ("XYZ789", "XYZ 789"))], VisitState.FAILED),
    "V6": build("V6", 6, [("circle", V, None), ("driveway", V, None)]),
    "V7": build("V7", 40, [("gate", V, ("ABC123", "ABC123"))]),
    "V8": build("V8", 1, [("gate", V, ("QQQ111", "QQQ111"))], VisitState.RENDERING),
}


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    config: Config = open_config(tmp_path)
    with catalog(config) as conn:
        for visit in FIXTURE.values():
            db.upsert_visit(conn, visit, None)
    _, c = build_client(config)
    return c


def camera(key: str, name: str, direction: str, n: int, with_plate: int) -> dict[str, Any]:
    return {
        "key": key,
        "name": name,
        "plate_direction": direction,
        "vehicle_detections": n,
        "with_plate": with_plate,
        "share": (with_plate / n) if n else None,
    }


def test_plate_stats_known_answers(client: TestClient) -> None:
    response = client.get("/api/stats/plates")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["days"] == 30
    assert body["since"] == to_iso_z(NOW - timedelta(days=30))
    assert body["until"] == to_iso_z(NOW)
    assert body["visits"] == {"total": 6, "with_plate": 5, "share": pytest.approx(5 / 6)}
    assert body["cameras"] == [
        camera("gate", "Gate", "outgoing", 3, 3),
        camera("driveway", "Driveway", "incoming", 4, 3),
        camera("circle", "Circle", "unknown", 2, 0),
        camera("porch", "Porch", "unknown", 0, 0),
        camera("garage", "Garage", "outgoing", 1, 1),
    ]
    assert body["top_plates"] == [
        {"plate": "ABC123", "visits": 3, "reads": 4, "last_seen": to_iso_z(start_of(1))},
        {"plate": "XYZ789", "visits": 2, "reads": 2, "last_seen": to_iso_z(start_of(4))},
        {"plate": "A8C123", "visits": 1, "reads": 1, "last_seen": to_iso_z(start_of(3))},
    ]
    assert body["repeat_plates"] == [
        {
            "plate": "ABC123",
            "visits": 3,
            "consistent_visits": 2,
            "visit_share": pytest.approx(2 / 3),
            "reads": 5,
            "same_reads": 4,
            "read_share": pytest.approx(0.8),
            "raw_variants": [
                {"raw": "ABC123", "count": 2},
                {"raw": "ABC 123", "count": 1},
                {"raw": "abc-123", "count": 1},
            ],
        },
        {
            "plate": "XYZ789",
            "visits": 2,
            "consistent_visits": 2,
            "visit_share": 1.0,
            "reads": 2,
            "same_reads": 2,
            "read_share": 1.0,
            "raw_variants": [{"raw": "XYZ 789", "count": 1}, {"raw": "XYZ789", "count": 1}],
        },
    ]


def test_plate_stats_shorter_period(client: TestClient) -> None:
    body = client.get("/api/stats/plates", params={"days": 3}).json()
    assert body["visits"] == {"total": 3, "with_plate": 3, "share": 1.0}
    assert [c["vehicle_detections"] for c in body["cameras"]] == [3, 2, 0, 0, 0]
    assert [p["plate"] for p in body["top_plates"]] == ["ABC123", "A8C123"]
    assert [p["plate"] for p in body["repeat_plates"]] == ["ABC123"]


def test_plate_stats_longer_period_includes_old_visit(client: TestClient) -> None:
    body = client.get("/api/stats/plates", params={"days": 60}).json()
    assert body["visits"]["total"] == 7
    abc = body["repeat_plates"][0]
    assert (abc["plate"], abc["visits"], abc["consistent_visits"]) == ("ABC123", 4, 3)


def test_plate_stats_empty_and_bad_days(tmp_path: Path) -> None:
    _, client = build_client(open_config(tmp_path))
    body = client.get("/api/stats/plates").json()
    assert body["visits"] == {"total": 0, "with_plate": 0, "share": None}
    assert all(c["share"] is None for c in body["cameras"])
    assert body["top_plates"] == [] and body["repeat_plates"] == []
    assert client.get("/api/stats/plates", params={"days": 0}).status_code == 422
    assert client.get("/api/stats/plates", params={"days": "x"}).status_code == 422


def test_unconfigured_camera_is_listed_after_configured_ones(tmp_path: Path) -> None:
    config = open_config(tmp_path)
    visit = build("U1", 1, [("backyard", V, ("ABC123", "ABC123")), ("gate", V, None)])
    with catalog(config) as conn:
        db.upsert_visit(conn, visit, None)
    _, client = build_client(config)
    cams = client.get("/api/stats/plates").json()["cameras"]
    assert [c["key"] for c in cams] == ["gate", "driveway", "circle", "porch", "garage", "backyard"]
    assert cams[-1] == camera("backyard", "backyard", "unknown", 1, 1)
    assert cams[0] == camera("gate", "Gate", "outgoing", 1, 0)
