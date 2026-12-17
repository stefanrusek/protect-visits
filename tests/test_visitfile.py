"""C0 acceptance 4 (file half): Visit round-trips through visit.json without loss."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from c0_samples import make_record, make_visit
from protect_visits.models import VisitState
from protect_visits.visitfile import (
    VisitFileError,
    VisitRecord,
    read_visit_json,
    visit_dir,
    visit_rel_dir,
    visit_to_json_dict,
    write_visit_json,
)


def test_full_record_round_trip(tmp_path: Path) -> None:
    record = make_record(make_visit())
    path = write_visit_json(tmp_path, record)
    assert path == tmp_path / "visit.json"
    back = read_visit_json(path)
    assert back == record
    assert back.visit == record.visit
    assert read_visit_json(tmp_path) == record  # directory form


def test_minimal_record_round_trip(tmp_path: Path) -> None:
    visit = make_visit(with_plates=False, state=VisitState.FAILED).model_copy(
        update={"error": "all exports failed", "closed_at": None, "end": None, "capped": True}
    )
    record = VisitRecord(visit=visit)
    write_visit_json(tmp_path, record)
    assert read_visit_json(tmp_path) == record


def test_json_layout_matches_spec(tmp_path: Path) -> None:
    record = make_record(make_visit())
    write_visit_json(tmp_path, record)
    data = json.loads((tmp_path / "visit.json").read_text())
    assert data["schema"] == 1
    for key in (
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
    ):
        assert key in data
    for key in ("cameras", "outputs", "window", "sequence_plan", "rendered_at", "app_version"):
        assert key in data
    assert data["state"] == "ready"
    assert data["outputs"] == {
        "grid": "grid.mp4",
        "sequence": "sequence.mp4",
        "poster": "poster.jpg",
    }
    assert data["cameras"][0]["clip"] == "clips/gate.mp4"
    assert set(data["window"]) == {"start", "end"}
    assert set(data["sequence_plan"][0]) == {"camera_key", "start", "end"}

    def times(obj: object) -> list[str]:
        found: list[str] = []
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in {
                    "opened_at",
                    "closed_at",
                    "start",
                    "end",
                    "at",
                    "clip_start",
                    "clip_end",
                    "rendered_at",
                } and isinstance(v, str):
                    found.append(v)
                else:
                    found += times(v)
        elif isinstance(obj, list):
            for v in obj:
                found += times(v)
        return found

    stamps = times(data)
    assert len(stamps) > 10
    assert all(s.endswith("Z") for s in stamps)


def test_atomic_write_replaces_and_leaves_no_temp_files(tmp_path: Path) -> None:
    v1 = make_visit()
    write_visit_json(tmp_path, VisitRecord(visit=v1))
    v2 = v1.model_copy(update={"state": VisitState.FAILED, "error": "boom"})
    write_visit_json(tmp_path, VisitRecord(visit=v2))
    assert read_visit_json(tmp_path).visit.error == "boom"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["visit.json"]


def test_failed_write_keeps_old_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = VisitRecord(visit=make_visit())
    write_visit_json(tmp_path, record)
    before = (tmp_path / "visit.json").read_bytes()

    def boom(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("protect_visits.visitfile.os.replace", boom)
    with pytest.raises(OSError):
        write_visit_json(tmp_path, VisitRecord(visit=make_visit(with_plates=False)))
    assert (tmp_path / "visit.json").read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["visit.json"]


@pytest.mark.parametrize(
    "content",
    ["not json", "[]", json.dumps({"schema": 2}), json.dumps({"schema": 1, "id": "x"})],
)
def test_bad_files_raise(tmp_path: Path, content: str) -> None:
    (tmp_path / "visit.json").write_text(content)
    with pytest.raises(VisitFileError):
        read_visit_json(tmp_path)


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(VisitFileError):
        read_visit_json(tmp_path / "visit.json")


def test_visit_dirs_use_utc_date() -> None:
    v = make_visit(datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC), visit_id="01JX")
    assert visit_rel_dir(v.id, v.start) == "visits/2026/12/31/01JX"
    assert visit_dir("/data", v) == Path("/data/visits/2026/12/31/01JX")


def test_to_json_dict_is_json_serializable() -> None:
    d = visit_to_json_dict(make_record(make_visit()))
    assert json.loads(json.dumps(d)) == d
