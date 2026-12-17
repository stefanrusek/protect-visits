"""Plate-reliability statistics for ``GET /api/stats/plates`` (spec C9).

Scope: visits whose ``start`` is at or after ``since`` and whose state is
``ready`` or ``failed`` (the visits the site lists; in-progress visits are left
out until they finish).

Figures (all shares are ``null`` when their denominator is 0):

- ``visits``: how many visits there are, how many have at least one plate read,
  and that share.
- ``cameras``: for each camera, its *vehicle detections* (detections whose
  types include ``vehicle`` or ``licensePlate``), how many of them have at
  least one plate read (a plate row with the same ``event_id``), and that
  share, shown with the camera's ``plate_direction`` hint. Configured cameras
  come first in config order (listed even with no detections), then any other
  camera key found in the data, alphabetically.
- ``top_plates``: normalized plates by the number of distinct visits they were
  read in (then reads, then the plate text), at most :data:`TOP_PLATES`.
- ``repeat_plates``: every plate seen in 2 or more visits, with how often it was
  read the same way. Within the visits where plate ``P`` was read, a read "agrees"
  when its normalized plate equals ``P``:

  - ``consistent_visits`` / ``visit_share``: the visits in which *every* plate
    read equals ``P`` (no other reading, from any camera);
  - ``same_reads`` / ``reads`` / ``read_share``: reads equal to ``P`` among all
    plate reads of those visits;
  - ``raw_variants``: how Protect spelled ``P`` (``raw``) and how often.

  A visit with two different vehicles counts as not consistent for both of
  their plates; this page is for judging reliability, so it errs on the side
  of showing disagreement.
"""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from ..config import CameraConfig
from ..models import VisitState
from ..timeutil import parse_iso, to_iso_z

__all__ = ["LISTED_STATES", "TOP_PLATES", "VEHICLE_TYPES", "plate_stats"]

TOP_PLATES: Final = 20
VEHICLE_TYPES: Final = frozenset({"vehicle", "licensePlate"})
LISTED_STATES: Final = (VisitState.READY.value, VisitState.FAILED.value)


def _share(part: int, whole: int) -> float | None:
    return part / whole if whole else None


@dataclass
class _PlateAgg:
    visits: set[str] = field(default_factory=set)
    reads: int = 0
    raws: Counter[str] = field(default_factory=Counter)
    last_seen: str = ""


def plate_stats(
    conn: sqlite3.Connection,
    *,
    since: datetime,
    until: datetime,
    days: int,
    cameras: Sequence[CameraConfig],
) -> dict[str, Any]:
    """The JSON body of ``/api/stats/plates`` (see module docstring)."""
    since_text = to_iso_z(since)
    marks = ",".join("?" * len(LISTED_STATES))
    period = f"v.start >= ? AND v.state IN ({marks})"
    params: list[object] = [since_text, *LISTED_STATES]

    visit_rows = conn.execute(
        f"SELECT v.id, v.start FROM visits v WHERE {period}", params
    ).fetchall()
    visit_start = {str(r["id"]): str(r["start"]) for r in visit_rows}

    # Plate reads in the period, grouped per visit.
    reads_by_visit: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for r in conn.execute(
        f"""SELECT p.visit_id, p.plate, p.raw FROM plates p JOIN visits v ON v.id = p.visit_id
            WHERE {period} ORDER BY p.id""",
        params,
    ):
        reads_by_visit[str(r["visit_id"])].append((str(r["plate"]), str(r["raw"])))

    with_plate = sum(1 for vid in visit_start if reads_by_visit.get(vid))

    # Per camera: vehicle detections and how many have a plate read.
    detections: Counter[str] = Counter()
    detections_with_plate: Counter[str] = Counter()
    for r in conn.execute(
        f"""SELECT d.camera_key, d.types,
                   EXISTS (SELECT 1 FROM plates p
                           WHERE p.event_id = d.event_id AND p.visit_id = d.visit_id) AS has_plate
            FROM detections d JOIN visits v ON v.id = d.visit_id WHERE {period}""",
        params,
    ):
        types = {t for t in str(r["types"]).split(",") if t}
        if not types & VEHICLE_TYPES:
            continue
        key = str(r["camera_key"])
        detections[key] += 1
        if r["has_plate"]:
            detections_with_plate[key] += 1

    configured = sorted(cameras, key=lambda c: c.order)
    known = {c.key for c in configured}
    camera_stats: list[dict[str, Any]] = [
        {
            "key": c.key,
            "name": c.name,
            "plate_direction": c.plate_direction.value,
            "vehicle_detections": detections[c.key],
            "with_plate": detections_with_plate[c.key],
            "share": _share(detections_with_plate[c.key], detections[c.key]),
        }
        for c in configured
    ]
    for key in sorted(set(detections) - known):
        camera_stats.append(
            {
                "key": key,
                "name": key,
                "plate_direction": "unknown",
                "vehicle_detections": detections[key],
                "with_plate": detections_with_plate[key],
                "share": _share(detections_with_plate[key], detections[key]),
            }
        )

    # Per plate.
    plates: dict[str, _PlateAgg] = defaultdict(_PlateAgg)
    for vid, reads in reads_by_visit.items():
        for plate, raw in reads:
            agg = plates[plate]
            agg.visits.add(vid)
            agg.reads += 1
            agg.raws[raw] += 1
            agg.last_seen = max(agg.last_seen, visit_start[vid])

    def iso(text: str) -> str:
        return to_iso_z(parse_iso(text))

    ranked = sorted(plates.items(), key=lambda kv: (-len(kv[1].visits), -kv[1].reads, kv[0]))
    top_plates = [
        {
            "plate": plate,
            "visits": len(agg.visits),
            "reads": agg.reads,
            "last_seen": iso(agg.last_seen),
        }
        for plate, agg in ranked[:TOP_PLATES]
    ]

    repeat_plates: list[dict[str, Any]] = []
    for plate, agg in ranked:
        if len(agg.visits) < 2:
            continue
        consistent = 0
        all_reads = 0
        for vid in agg.visits:
            visit_reads = reads_by_visit[vid]
            all_reads += len(visit_reads)
            if all(p == plate for p, _ in visit_reads):
                consistent += 1
        repeat_plates.append(
            {
                "plate": plate,
                "visits": len(agg.visits),
                "consistent_visits": consistent,
                "visit_share": _share(consistent, len(agg.visits)),
                "reads": all_reads,
                "same_reads": agg.reads,
                "read_share": _share(agg.reads, all_reads),
                "raw_variants": [
                    {"raw": raw, "count": count}
                    for raw, count in sorted(agg.raws.items(), key=lambda kv: (-kv[1], kv[0]))
                ],
            }
        )

    return {
        "days": days,
        "since": since_text,
        "until": to_iso_z(until),
        "visits": {
            "total": len(visit_start),
            "with_plate": with_plate,
            "share": _share(with_plate, len(visit_start)),
        },
        "cameras": camera_stats,
        "top_plates": top_plates,
        "repeat_plates": repeat_plates,
    }
