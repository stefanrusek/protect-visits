"""``visit.json``, the durable record of a visit on the NAS (spec 4.3).

The file is the :class:`~protect_visits.models.Visit` fields at the top level plus
``schema`` (always 1), ``cameras``, ``outputs``, ``window``, ``sequence_plan``,
``rendered_at`` and ``app_version``. All times are ISO 8601 UTC with ``Z``.
Writes are atomic (temp file in the same directory, fsync, rename).
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from . import __version__
from .models import UtcDatetime, Visit
from .timeutil import ensure_utc

__all__ = [
    "SCHEMA_VERSION",
    "VISIT_JSON",
    "SequencePlanEntry",
    "VisitCamera",
    "VisitFileError",
    "VisitOutputs",
    "VisitRecord",
    "VisitWindow",
    "read_visit_json",
    "visit_dir",
    "visit_rel_dir",
    "visit_to_json_dict",
    "write_visit_json",
]

SCHEMA_VERSION = 1
VISIT_JSON = "visit.json"


class VisitFileError(Exception):
    """A ``visit.json`` file is unreadable, malformed or has an unknown schema."""


class VisitCamera(BaseModel):
    """One camera of the visit as exported. ``clip`` is relative to the visit dir.

    A camera whose export failed keeps ``clip=None`` and records ``error``.
    """

    key: str
    name: str
    clip: str | None = None
    clip_start: UtcDatetime | None = None
    clip_end: UtcDatetime | None = None
    error: str | None = None


class VisitOutputs(BaseModel):
    """Rendered files, relative to the visit dir; ``None`` when not produced."""

    grid: str | None = "grid.mp4"
    sequence: str | None = "sequence.mp4"
    poster: str | None = "poster.jpg"


class VisitWindow(BaseModel):
    start: UtcDatetime
    end: UtcDatetime


class SequencePlanEntry(BaseModel):
    camera_key: str
    start: UtcDatetime
    end: UtcDatetime


class VisitRecord(BaseModel):
    """Everything ``visit.json`` holds."""

    visit: Visit
    cameras: list[VisitCamera] = []
    outputs: VisitOutputs | None = None
    window: VisitWindow | None = None
    sequence_plan: list[SequencePlanEntry] = []
    rendered_at: UtcDatetime | None = None
    app_version: str = __version__


_EXTRA_KEYS = ("cameras", "outputs", "window", "sequence_plan", "rendered_at", "app_version")


def visit_to_json_dict(record: VisitRecord) -> dict[str, Any]:
    """The JSON object written to ``visit.json``."""
    out: dict[str, Any] = record.visit.model_dump(mode="json")
    out["schema"] = SCHEMA_VERSION
    extras = record.model_dump(mode="json", include=set(_EXTRA_KEYS))
    for key in _EXTRA_KEYS:
        out[key] = extras[key]
    return out


def _record_from_dict(data: Any, source: str) -> VisitRecord:
    if not isinstance(data, dict):
        raise VisitFileError(f"{source}: top level must be a JSON object")
    schema = data.get("schema")
    if schema != SCHEMA_VERSION:
        raise VisitFileError(f"{source}: unsupported schema {schema!r} (expected {SCHEMA_VERSION})")
    visit_fields = set(Visit.model_fields)
    visit_data = {k: v for k, v in data.items() if k in visit_fields}
    extra_data = {k: data[k] for k in _EXTRA_KEYS if k in data and data[k] is not None}
    try:
        visit = Visit.model_validate(visit_data)
        return VisitRecord.model_validate({"visit": visit, **extra_data})
    except ValidationError as exc:
        raise VisitFileError(f"{source}: invalid visit record: {exc}") from None


def read_visit_json(path: str | Path) -> VisitRecord:
    """Read a ``visit.json`` file, or the ``visit.json`` inside a visit directory."""
    p = Path(path)
    if p.is_dir():
        p = p / VISIT_JSON
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise VisitFileError(f"{p}: cannot read: {exc.strerror or exc}") from None
    except json.JSONDecodeError as exc:
        raise VisitFileError(f"{p}: not valid JSON: {exc}") from None
    return _record_from_dict(data, str(p))


def write_visit_json(directory: str | Path, record: VisitRecord) -> Path:
    """Atomically write ``directory/visit.json`` and return its path.

    The directory must exist. Data is written to a temp file in the same
    directory, fsynced, then renamed over the target.
    """
    d = Path(directory)
    target = d / VISIT_JSON
    payload = json.dumps(visit_to_json_dict(record), indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".visit.json.", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise
    return target


def visit_rel_dir(visit_id: str, start: datetime) -> str:
    """``visits/YYYY/MM/DD/<visit_id>`` (UTC date of ``start``), relative to ``data_dir``.

    This is the value stored in the ``visits.dir`` column.
    """
    s = ensure_utc(start)
    return f"visits/{s:%Y}/{s:%m}/{s:%d}/{visit_id}"


def visit_dir(data_dir: str | Path, visit: Visit) -> Path:
    """Absolute final directory of ``visit`` under ``data_dir``."""
    return Path(data_dir) / visit_rel_dir(visit.id, visit.start)
