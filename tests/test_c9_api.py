"""C9 acceptance 1 and 4: visits API (list, filters, paging, detail, delete) and traversal."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from c0_samples import make_visit
from protect_visits import db
from protect_visits.config import Config
from protect_visits.models import Detection, Visit, VisitState
from protect_visits.timeutil import to_iso_z
from protect_visits.visitfile import visit_rel_dir
from protect_visits.web.api import safe_visit_dir
from protect_visits.web.context import WebContext
from test_c9_support import (
    NOW,
    POSTER_BYTES,
    build_client,
    catalog,
    open_config,
    seed_visit,
)


@dataclass
class Seeded:
    config: Config
    client: TestClient
    r1: Visit  # ready, plates, gate/driveway/porch
    r2: Visit  # ready, no plates, circle only
    f3: Visit  # failed, no plates, no media
    b4: Visit  # rendering, no final dir yet
    m5: Visit  # ready but its directory is missing
    r6: Visit  # ready, plates
    c7: Visit  # closed, no dir


def circle_only(visit: Visit, prefix: str) -> Visit:
    s = visit.start
    return visit.model_copy(
        update={
            "detections": [
                Detection(
                    event_id=f"{prefix}-c",
                    camera_key="circle",
                    types=["vehicle"],
                    start=s,
                    end=s + timedelta(seconds=10),
                )
            ],
            "end": s + timedelta(seconds=10),
        }
    )


@pytest.fixture
def seeded(tmp_path: Path) -> Seeded:
    config = open_config(tmp_path)
    _, client = build_client(config)
    h = timedelta(hours=1)
    r1 = make_visit(NOW - h, event_prefix="r1")
    r2 = circle_only(make_visit(NOW - 2 * h, event_prefix="r2", with_plates=False), "r2")
    f3 = make_visit(
        NOW - 3 * h, event_prefix="f3", with_plates=False, state=VisitState.FAILED
    ).model_copy(update={"error": "render failed: ffmpeg exited 1"})
    b4 = make_visit(NOW - 4 * h, event_prefix="b4", state=VisitState.RENDERING)
    m5 = make_visit(NOW - 5 * h, event_prefix="m5")
    r6 = make_visit(NOW - 6 * h, event_prefix="r6")
    c7 = make_visit(NOW - h / 2, event_prefix="c7", with_plates=False, state=VisitState.CLOSED)
    seed_visit(config, r1)
    seed_visit(config, r2)
    seed_visit(config, f3, files={})
    tmp_dir = seed_visit(config, b4, with_dir=False)
    tmp_dir.with_name(tmp_dir.name + ".tmp").mkdir(parents=True)
    seed_visit(config, m5, with_dir=False)
    seed_visit(config, r6)
    seed_visit(config, c7, with_dir=False)
    return Seeded(config, client, r1, r2, f3, b4, m5, r6, c7)


def ids(response_json: dict[str, object]) -> list[str]:
    visits = response_json["visits"]
    assert isinstance(visits, list)
    return [v["id"] for v in visits]


# -- list ------------------------------------------------------------------------------


def test_list_newest_first_only_finished_visits_on_disk(seeded: Seeded) -> None:
    response = seeded.client.get("/api/visits")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert ids(body) == [seeded.r1.id, seeded.r2.id, seeded.f3.id, seeded.r6.id]
    assert body["next_before"] is None


def test_list_summary_shape(seeded: Seeded) -> None:
    visits = seeded.client.get("/api/visits").json()["visits"]
    r1 = visits[0]
    assert r1 == {
        "id": seeded.r1.id,
        "state": "ready",
        "start": to_iso_z(seeded.r1.start),
        "end": to_iso_z(seeded.r1.end),  # type: ignore[arg-type]
        "duration_seconds": 218.0,
        "capped": False,
        "replayed": False,
        "cameras": [
            {"key": "gate", "name": "Gate"},
            {"key": "driveway", "name": "Driveway"},
            {"key": "porch", "name": "Porch"},
        ],
        "plates": ["ABC123", "XYZ789"],
        "plate_count": 2,
        "poster_url": f"/media/{seeded.r1.id}/poster.jpg",
        "error": None,
    }
    f3 = visits[2]
    assert f3["state"] == "failed"
    assert f3["error"] == "render failed: ffmpeg exited 1"
    assert f3["poster_url"] is None
    assert f3["plates"] == []


def test_list_paging(seeded: Seeded) -> None:
    first = seeded.client.get("/api/visits", params={"limit": 2}).json()
    assert ids(first) == [seeded.r1.id, seeded.r2.id]
    assert first["next_before"] == seeded.r2.id
    second = seeded.client.get(
        "/api/visits", params={"limit": 2, "before": first["next_before"]}
    ).json()
    assert ids(second) == [seeded.f3.id, seeded.r6.id]
    assert second["next_before"] is None
    third = seeded.client.get("/api/visits", params={"limit": 1, "before": seeded.f3.id}).json()
    assert ids(third) == [seeded.r6.id]
    assert third["next_before"] is None


def test_list_paging_skips_many_hidden_visits(tmp_path: Path) -> None:
    config = open_config(tmp_path)
    _, client = build_client(config)
    visible = make_visit(NOW - timedelta(days=2), event_prefix="vis")
    seed_visit(config, visible)
    for i in range(130):  # more than one scan batch of in-progress visits
        v = make_visit(
            NOW - timedelta(minutes=i + 1), event_prefix=f"busy{i}", state=VisitState.EXPORTING
        )
        seed_visit(config, v, with_dir=False)
    body = client.get("/api/visits", params={"limit": 5}).json()
    assert ids(body) == [visible.id]
    assert body["next_before"] is None


def test_list_filters(seeded: Seeded) -> None:
    get = seeded.client.get
    assert ids(get("/api/visits", params={"camera": "circle"}).json()) == [seeded.r2.id]
    assert ids(get("/api/visits", params={"camera": "gate"}).json()) == [
        seeded.r1.id,
        seeded.f3.id,
        seeded.r6.id,
    ]
    assert ids(get("/api/visits", params={"has_plate": "true"}).json()) == [
        seeded.r1.id,
        seeded.r6.id,
    ]
    assert ids(get("/api/visits", params={"has_plate": "false"}).json()) == [
        seeded.r2.id,
        seeded.f3.id,
    ]
    assert ids(get("/api/visits", params={"has_plate": "false", "camera": "gate"}).json()) == [
        seeded.f3.id
    ]
    assert ids(get("/api/visits", params={"camera": "nope"}).json()) == []


def test_list_bad_parameters(seeded: Seeded) -> None:
    get = seeded.client.get
    response = get("/api/visits", params={"before": "not-a-ulid"})
    assert response.status_code == 400
    assert response.json() == {"detail": "invalid 'before' cursor"}
    assert get("/api/visits", params={"limit": 0}).status_code == 422
    assert get("/api/visits", params={"limit": 101}).status_code == 422
    assert get("/api/visits", params={"has_plate": "maybe"}).status_code == 422


def test_list_with_deleted_cursor_uses_ulid_time(seeded: Seeded) -> None:
    gone = make_visit(NOW - timedelta(hours=2, minutes=30), event_prefix="gone")
    body = seeded.client.get("/api/visits", params={"before": gone.id}).json()
    assert ids(body) == [seeded.f3.id, seeded.r6.id]


# -- detail ------------------------------------------------------------------------------


def test_detail_of_a_ready_visit(seeded: Seeded) -> None:
    v = seeded.r1
    response = seeded.client.get(f"/api/visits/{v.id}")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == v.id
    assert body["opened_at"] == to_iso_z(v.opened_at)
    assert body["closed_at"] == to_iso_z(v.closed_at)  # type: ignore[arg-type]
    assert [d["event_id"] for d in body["detections"]] == ["r1-1", "r1-2", "r1-3", "r1-4"]
    assert body["detections"][2] == {
        "event_id": "r1-3",
        "camera_key": "porch",
        "camera_name": "Porch",
        "types": ["person"],
        "start": to_iso_z(v.start + timedelta(seconds=30)),
        "end": None,
    }
    assert body["plate_reads"][0] == {
        "plate": "ABC123",
        "raw": "abc-123",
        "camera_key": "gate",
        "camera_name": "Gate",
        "event_id": "r1-1",
        "at": to_iso_z(v.start + timedelta(seconds=2)),
        "confidence": 87,
        "matched_name": "UPS truck",
        "direction_hint": "outgoing",
    }
    assert body["cameras"] == [
        {
            "key": "gate",
            "name": "Gate",
            "plate_direction": "outgoing",
            "has_clip": True,
            "clip_start": to_iso_z(v.start - timedelta(seconds=5)),
            "clip_end": to_iso_z(v.start + timedelta(seconds=223)),
            "error": None,
        },
        {
            "key": "driveway",
            "name": "Driveway",
            "plate_direction": "incoming",
            "has_clip": True,
            "clip_start": to_iso_z(v.start - timedelta(seconds=5)),
            "clip_end": to_iso_z(v.start + timedelta(seconds=223)),
            "error": None,
        },
        {
            "key": "porch",
            "name": "Porch",
            "plate_direction": "unknown",
            "has_clip": False,
            "clip_start": None,
            "clip_end": None,
            "error": "export refused",
        },
    ]
    assert body["window"] == {
        "start": to_iso_z(v.start - timedelta(seconds=5)),
        "end": to_iso_z(v.start + timedelta(seconds=223)),
    }
    assert [s["camera_key"] for s in body["sequence_plan"]] == ["gate", "driveway"]
    assert body["outputs"] == {
        "grid": f"/media/{v.id}/grid.mp4",
        "sequence": f"/media/{v.id}/sequence.mp4",
        "poster": f"/media/{v.id}/poster.jpg",
    }
    assert body["rendered_at"] is not None
    assert body["app_version"] == "0.1.0"
    assert body["plates"] == ["ABC123", "XYZ789"]


def test_detail_of_an_unfinished_visit_has_no_media(seeded: Seeded) -> None:
    body = seeded.client.get(f"/api/visits/{seeded.b4.id}").json()
    assert body["state"] == "rendering"
    assert body["outputs"] == {"grid": None, "sequence": None, "poster": None}
    assert body["window"] is None
    assert body["sequence_plan"] == []
    assert body["rendered_at"] is None
    assert body["poster_url"] is None


def test_detail_survives_a_broken_visit_json(seeded: Seeded) -> None:
    directory = seeded.config.paths.data_dir / visit_rel_dir(seeded.r6.id, seeded.r6.start)
    (directory / "visit.json").write_text("{nope")
    body = seeded.client.get(f"/api/visits/{seeded.r6.id}").json()
    assert body["window"] is None
    assert body["outputs"]["grid"] == f"/media/{seeded.r6.id}/grid.mp4"


def test_detail_not_found(seeded: Seeded) -> None:
    assert seeded.client.get("/api/visits/01ZZZZZZZZZZZZZZZZZZZZZZZZ").status_code == 404
    assert seeded.client.get("/api/visits/bad%20id").status_code == 404
    assert seeded.client.get("/api/visits/..%2F..%2Fetc").status_code == 404


# -- delete --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "state", [VisitState.OPEN, VisitState.CLOSED, VisitState.EXPORTING, VisitState.RENDERING]
)
def test_delete_conflicts_while_in_progress(tmp_path: Path, state: VisitState) -> None:
    config = open_config(tmp_path)
    _, client = build_client(config)
    visit = make_visit(NOW, state=state)
    directory = seed_visit(config, visit)
    response = client.delete(f"/api/visits/{visit.id}")
    assert response.status_code == 409
    assert state.value in response.json()["detail"]
    assert (directory / "grid.mp4").is_file()
    with catalog(config) as conn:
        assert db.get_visit_row(conn, visit.id) is not None


def test_delete_ready_visit_removes_files_and_rows(seeded: Seeded) -> None:
    v = seeded.r1
    directory = seeded.config.paths.data_dir / visit_rel_dir(v.id, v.start)
    with catalog(seeded.config) as conn:
        db.upsert_job(conn, db.Job(v.id, db.JobStage.NOTIFY, 3, NOW, "push failed"))
    response = seeded.client.delete(f"/api/visits/{v.id}")
    assert response.status_code == 204
    assert not directory.exists()
    assert directory.parent.is_dir()  # only the visit's own directory goes
    with catalog(seeded.config) as conn:
        assert db.get_visit_row(conn, v.id) is None
        assert db.get_job(conn, v.id) is None
        assert (
            conn.execute("SELECT COUNT(*) FROM detections WHERE visit_id = ?", (v.id,)).fetchone()[
                0
            ]
            == 0
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM plates WHERE visit_id = ?", (v.id,)).fetchone()[0]
            == 0
        )
        assert db.get_visit_row(conn, seeded.r2.id) is not None
    assert seeded.client.get(f"/api/visits/{v.id}").status_code == 404
    assert seeded.client.get(f"/media/{v.id}/grid.mp4").status_code == 404
    assert seeded.client.delete(f"/api/visits/{v.id}").status_code == 404
    assert v.id not in ids(seeded.client.get("/api/visits").json())


def test_delete_failed_visit_also_removes_leftover_tmp_dir(seeded: Seeded) -> None:
    v = seeded.f3
    directory = seeded.config.paths.data_dir / visit_rel_dir(v.id, v.start)
    leftover = directory.with_name(directory.name + ".tmp")
    leftover.mkdir()
    (leftover / "partial.mp4").write_bytes(b"x")
    assert seeded.client.delete(f"/api/visits/{v.id}").status_code == 204
    assert not directory.exists()
    assert not leftover.exists()


def test_delete_visit_without_directory(seeded: Seeded) -> None:
    assert seeded.client.delete(f"/api/visits/{seeded.m5.id}").status_code == 204
    with catalog(seeded.config) as conn:
        assert db.get_visit_row(conn, seeded.m5.id) is None


def test_delete_refuses_a_directory_outside_the_visits_tree(tmp_path: Path) -> None:
    config = open_config(tmp_path)
    _, client = build_client(config)
    visit = make_visit(NOW)
    outside = seed_visit(config, visit, dir_override="visits/../../outside")
    assert outside.resolve() == (tmp_path / "outside").resolve()
    response = client.delete(f"/api/visits/{visit.id}")
    assert response.status_code == 500
    assert (tmp_path / "outside" / "grid.mp4").is_file()
    with catalog(config) as conn:
        assert db.get_visit_row(conn, visit.id) is not None
    # Nor is it listed or served.
    assert ids(client.get("/api/visits").json()) == []
    assert client.get(f"/media/{visit.id}/grid.mp4").status_code == 404


# -- traversal (acceptance 4) ---------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/media/..%2F..%2F..%2Fetc/grid.mp4",
        "/media/%2e%2e/%2e%2e/state/pv.sqlite",
        "/media/{id}/..%2Fvisit.json",
        "/media/{id}/visit.json",
        "/media/{id}/clips%2Fgate.mp4",
        "/media/{id}/..",
        "/media/..%2Fvisits/grid.mp4",
        "/media/{id}%2F..%2F..%2F../grid.mp4",
        "/api/visits/..%2F..%2Fstate",
        "/..%2F..%2Fpyproject.toml",
        "/%2e%2e/app.py",
        "/visits/..%2F..%2Fapp.py",
        "/.hidden",
    ],
)
def test_path_traversal_is_not_found(seeded: Seeded, path: str) -> None:
    response = seeded.client.get(path.format(id=seeded.r1.id))
    assert response.status_code == 404


def test_media_of_a_visit_still_works(seeded: Seeded) -> None:
    response = seeded.client.get(f"/media/{seeded.r1.id}/poster.jpg")
    assert response.status_code == 200
    assert response.content == POSTER_BYTES


def test_safe_visit_dir(seeded: Seeded) -> None:
    ctx = seeded.client.app.state.web  # type: ignore[attr-defined]
    assert isinstance(ctx, WebContext)
    root = (seeded.config.paths.data_dir / "visits").resolve()
    assert safe_visit_dir(ctx, "visits/2026/12/17/ABC") == root / "2026/12/17/ABC"
    assert safe_visit_dir(ctx, None) is None
    assert safe_visit_dir(ctx, "") is None
    assert safe_visit_dir(ctx, "visits") is None
    assert safe_visit_dir(ctx, "visits/../state") is None
    assert safe_visit_dir(ctx, "/etc") is None
    assert safe_visit_dir(ctx, "visits/2026/../../../x") is None
