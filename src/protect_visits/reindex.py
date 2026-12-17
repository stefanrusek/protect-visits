"""Rebuild the catalog's ``visits``, ``detections`` and ``plates`` tables from
the ``visit.json`` files on the NAS (``protect-visits reindex``).

- Walks ``data_dir/visits/**/visit.json``; work directories ending in ``.tmp``
  (unfinished visits, see C7) are skipped.
- Every visit found is upserted with ``dir`` relative to ``data_dir``.
- Rows for visits that have no ``visit.json`` are deleted, except visits that
  still have a ``jobs`` row (in-progress work that has not written its file yet).
  Existing rows of visits that do have a file are updated in place, so their
  ``jobs`` rows survive.
- Unreadable files, duplicate visit ids, and files whose detections clash with
  another visit's are skipped with a warning and listed in the result.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import db
from .visitfile import VISIT_JSON, VisitFileError, VisitRecord, read_visit_json

__all__ = ["ReindexResult", "find_visit_files", "reindex"]

log = logging.getLogger(__name__)


@dataclass(slots=True)
class ReindexResult:
    visits: int = 0
    detections: int = 0
    plates: int = 0
    removed: int = 0
    skipped: list[str] = field(default_factory=list)


def find_visit_files(data_dir: str | Path) -> list[Path]:
    """Every final ``visit.json`` under ``data_dir/visits``, sorted by path."""
    root = Path(data_dir) / "visits"
    if not root.is_dir():
        return []
    found = []
    for path in root.rglob(VISIT_JSON):
        rel_parts = path.relative_to(root).parts[:-1]
        if any(part.endswith(".tmp") for part in rel_parts):
            continue
        if path.is_file():
            found.append(path)
    return sorted(found)


def reindex(conn: sqlite3.Connection, data_dir: str | Path) -> ReindexResult:
    """Rebuild ``visits``, ``detections`` and ``plates`` from the files under ``data_dir``."""
    data = Path(data_dir)
    result = ReindexResult()
    records: list[tuple[Path, VisitRecord]] = []
    ids: set[str] = set()
    for path in find_visit_files(data):
        try:
            record = read_visit_json(path)
        except VisitFileError as exc:
            log.warning(
                "skipping unreadable visit file", extra={"path": str(path), "error": str(exc)}
            )
            result.skipped.append(str(path))
            continue
        if record.visit.id in ids:
            log.warning(
                "skipping duplicate visit id",
                extra={"path": str(path), "visit_id": record.visit.id},
            )
            result.skipped.append(str(path))
            continue
        ids.add(record.visit.id)
        records.append((path, record))

    with db.transaction(conn):
        # Visits with neither a file nor a pending job are gone.
        stale = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM visits WHERE id NOT IN (SELECT visit_id FROM jobs)"
            )
            if row["id"] not in ids
        ]
        for visit_id in stale:
            db.delete_visit(conn, visit_id)
        result.removed = len(stale)
        # Clear child rows of every visit that has a file, so they are rebuilt
        # purely from the files (rows are kept so their jobs survive).
        for visit_id in ids:
            conn.execute("DELETE FROM detections WHERE visit_id = ?", (visit_id,))
            conn.execute("DELETE FROM plates WHERE visit_id = ?", (visit_id,))
        for path, record in records:
            visit = record.visit
            rel_dir = path.parent.relative_to(data).as_posix()
            try:
                with db.transaction(conn):
                    db.upsert_visit(conn, visit, rel_dir)
            except sqlite3.IntegrityError as exc:
                log.warning(
                    "skipping visit whose detections clash with another visit",
                    extra={"path": str(path), "visit_id": visit.id, "error": str(exc)},
                )
                result.skipped.append(str(path))
                continue
            result.visits += 1
            result.detections += len(visit.detections)
            result.plates += len(visit.plates)
    log.info(
        "reindex finished",
        extra={
            "visits": result.visits,
            "detections": result.detections,
            "plates": result.plates,
            "removed": result.removed,
            "skipped": len(result.skipped),
        },
    )
    return result
