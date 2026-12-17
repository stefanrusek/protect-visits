"""JSON API and media routes of the web app (spec C9).

Routes (all behind the Access check, see :mod:`protect_visits.web.access`):

- ``GET /api/visits`` — newest-first list. Query: ``before`` (visit id cursor),
  ``limit`` (1–100, default 30), ``camera`` (camera key), ``has_plate`` (bool).
  Only visits in state ``ready`` or ``failed`` whose directory exists under
  ``data_dir/visits`` are listed (the worker renames ``<id>.tmp`` to ``<id>``
  only when a visit is done). ``next_before`` is the cursor for the next page,
  or ``null`` when there is none.
- ``GET /api/visits/{id}`` — one visit with detections, plate reads, cameras,
  window, sequence plan and media URLs (from the catalog plus ``visit.json``).
  Any visit in the catalog is returned, whatever its state; media URLs are
  ``null`` for files that do not exist.
- ``DELETE /api/visits/{id}`` — ``409`` while the visit is ``open``,
  ``closed``, ``exporting`` or ``rendering``; otherwise removes the visit
  directory (and a leftover ``<id>.tmp``) after checking it lies under
  ``data_dir/visits``, then the catalog rows (job, detections, plates, visit).
  ``204`` on success.
- ``GET /api/stats/plates?days=30`` — see :mod:`protect_visits.web.stats`.
- ``POST /api/push/subscriptions`` — body is the browser's
  ``PushSubscription.toJSON()``: ``{"endpoint", "keys": {"p256dh", "auth"}}``.
- ``DELETE /api/push/subscriptions`` — body ``{"endpoint"}``.
- ``GET /api/push/vapid-public-key``.
- ``POST /api/push/test`` — body ``{"endpoint"}``; sends the test payload to
  that stored subscription.
- ``GET|HEAD /media/{id}/{grid.mp4|sequence.mp4|poster.jpg}`` — the file of a
  visit in the catalog, with Range support (:func:`~.files.file_response`).

Errors are ``{"detail": "<message>"}``. Path parameters never reach the
filesystem: a visit is looked up by id in the catalog and its stored directory
is checked to lie under ``data_dir/visits``; the media file name must be one of
the three fixed names. Anything else is ``404``.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import logging
import re
import shutil
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, Final
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from .. import db
from ..models import PlateRead, Visit, VisitState
from ..push import SubscriptionNotFoundError, send_test_notification
from ..timeutil import to_iso_z
from ..visitfile import VisitFileError, VisitRecord, read_visit_json
from .context import WebContext, get_context
from .files import file_response
from .stats import LISTED_STATES, plate_stats

__all__ = [
    "BUSY_STATES",
    "MAX_PUSH_BODY_BYTES",
    "MEDIA_CACHE_CONTROL",
    "MEDIA_FILES",
    "NO_STORE",
    "read_json_body",
    "router",
    "safe_visit_dir",
]

log = logging.getLogger(__name__)

router = APIRouter()

Ctx = Annotated[WebContext, Depends(get_context)]

BUSY_STATES: Final = frozenset(
    {VisitState.OPEN, VisitState.CLOSED, VisitState.EXPORTING, VisitState.RENDERING}
)
MEDIA_FILES: Final = {
    "grid.mp4": "video/mp4",
    "sequence.mp4": "video/mp4",
    "poster.jpg": "image/jpeg",
}
MEDIA_CACHE_CONTROL: Final = "private, max-age=86400"
MAX_PUSH_BODY_BYTES: Final = 4096
MAX_ENDPOINT_LENGTH: Final = 2048
MAX_USER_AGENT_LENGTH: Final = 256
_SCAN_BATCH: Final = 100
_VISIT_ID_RE = re.compile(r"^[0-9A-Za-z]{1,64}$")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")

NO_STORE: Final = {"Cache-Control": "no-store"}


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _iso(value: Any) -> str | None:
    return None if value is None else to_iso_z(value)


# -- paths ------------------------------------------------------------------------


def safe_visit_dir(ctx: WebContext, rel: str | None) -> Path | None:
    """The absolute visit directory for a stored ``visits.dir``, or ``None``.

    ``None`` when ``rel`` is empty or resolves outside ``data_dir/visits`` (or to
    that directory itself). Existence is not checked.
    """
    if not rel:
        return None
    root = ctx.visits_root.resolve()
    candidate = (ctx.data_dir / rel).resolve()
    if candidate == root or not candidate.is_relative_to(root):
        log.warning("visit directory outside the visits tree", extra={"dir": rel})
        return None
    return candidate


def _existing_dir(ctx: WebContext, rel: str | None) -> Path | None:
    path = safe_visit_dir(ctx, rel)
    return path if path is not None and path.is_dir() else None


def _media_url(visit_id: str, directory: Path | None, name: str) -> str | None:
    if directory is None or not (directory / name).is_file():
        return None
    return f"/media/{visit_id}/{name}"


def _check_id(visit_id: str) -> None:
    if not _VISIT_ID_RE.match(visit_id):
        raise HTTPException(status_code=404, detail="visit not found")


# -- shapes ------------------------------------------------------------------------


def _unique_plates(reads: Sequence[PlateRead]) -> list[str]:
    seen: list[str] = []
    for read in reads:
        if read.plate not in seen:
            seen.append(read.plate)
    return seen


def _camera_keys(ctx: WebContext, keys: Sequence[str]) -> list[str]:
    return sorted(dict.fromkeys(keys), key=ctx.camera_order)


def _summary(
    ctx: WebContext, row: db.VisitRow, reads: Sequence[PlateRead], directory: Path | None
) -> dict[str, Any]:
    return {
        "id": row.id,
        "state": row.state.value,
        "start": _iso(row.start),
        "end": _iso(row.end),
        "duration_seconds": row.duration_seconds,
        "capped": row.capped,
        "replayed": row.replayed,
        "cameras": [{"key": k, "name": ctx.camera_name(k)} for k in _camera_keys(ctx, row.cameras)],
        "plates": _unique_plates(reads),
        "plate_count": row.plate_count,
        "poster_url": _media_url(row.id, directory, "poster.jpg"),
        "error": row.error,
    }


def _plate_json(ctx: WebContext, read: PlateRead) -> dict[str, Any]:
    return {
        "plate": read.plate,
        "raw": read.raw,
        "camera_key": read.camera_key,
        "camera_name": ctx.camera_name(read.camera_key),
        "event_id": read.event_id,
        "at": _iso(read.at),
        "confidence": read.confidence,
        "matched_name": read.matched_name,
        "direction_hint": read.direction_hint,
    }


def _detail(
    ctx: WebContext,
    row: db.VisitRow,
    visit: Visit,
    record: VisitRecord | None,
    directory: Path | None,
) -> dict[str, Any]:
    out = _summary(ctx, row, visit.plates, directory)
    file_cameras = {c.key: c for c in (record.cameras if record else [])}
    keys = _camera_keys(ctx, [*row.cameras, *file_cameras])
    cameras: list[dict[str, Any]] = []
    for key in keys:
        cfg = ctx.cameras.get(key)
        fc = file_cameras.get(key)
        cameras.append(
            {
                "key": key,
                "name": cfg.name if cfg else (fc.name if fc else key),
                "plate_direction": cfg.plate_direction.value if cfg else "unknown",
                "has_clip": bool(fc and fc.clip),
                "clip_start": _iso(fc.clip_start) if fc else None,
                "clip_end": _iso(fc.clip_end) if fc else None,
                "error": fc.error if fc else None,
            }
        )
    out["cameras"] = cameras
    out.update(
        {
            "opened_at": _iso(visit.opened_at),
            "closed_at": _iso(visit.closed_at),
            "detections": [
                {
                    "event_id": d.event_id,
                    "camera_key": d.camera_key,
                    "camera_name": ctx.camera_name(d.camera_key),
                    "types": list(d.types),
                    "start": _iso(d.start),
                    "end": _iso(d.end),
                }
                for d in visit.detections
            ],
            "plate_reads": [_plate_json(ctx, p) for p in visit.plates],
            "window": (
                {"start": _iso(record.window.start), "end": _iso(record.window.end)}
                if record and record.window
                else None
            ),
            "sequence_plan": [
                {"camera_key": s.camera_key, "start": _iso(s.start), "end": _iso(s.end)}
                for s in (record.sequence_plan if record else [])
            ],
            "outputs": {
                "grid": _media_url(row.id, directory, "grid.mp4"),
                "sequence": _media_url(row.id, directory, "sequence.mp4"),
                "poster": _media_url(row.id, directory, "poster.jpg"),
            },
            "rendered_at": _iso(record.rendered_at) if record else None,
            "app_version": record.app_version if record else None,
        }
    )
    return out


# -- visits ------------------------------------------------------------------------


@router.get("/api/visits")
def list_visits(
    ctx: Ctx,
    before: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    camera: Annotated[str | None, Query(max_length=64)] = None,
    has_plate: bool | None = None,
) -> JSONResponse:
    found: list[tuple[db.VisitRow, Path]] = []
    cursor = before or None
    with ctx.connection() as conn:
        while len(found) <= limit:
            try:
                batch = db.list_visits(
                    conn,
                    before=cursor,
                    limit=_SCAN_BATCH,
                    camera=camera or None,
                    has_plate=has_plate,
                )
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid 'before' cursor") from None
            for row in batch:
                if row.state.value not in LISTED_STATES:
                    continue
                directory = _existing_dir(ctx, row.dir)
                if directory is None:
                    continue
                found.append((row, directory))
                if len(found) > limit:
                    break
            if len(batch) < _SCAN_BATCH:
                break
            cursor = batch[-1].id
        page = found[:limit]
        reads = db.list_plates_for_visits(conn, [row.id for row, _ in page])
    return _json(
        {
            "visits": [_summary(ctx, row, reads[row.id], d) for row, d in page],
            "next_before": page[-1][0].id if len(found) > limit else None,
        }
    )


@router.get("/api/visits/{visit_id}")
def get_visit(visit_id: str, ctx: Ctx) -> JSONResponse:
    _check_id(visit_id)
    with ctx.connection() as conn:
        row = db.get_visit_row(conn, visit_id)
        visit = db.get_visit(conn, visit_id) if row else None
    if row is None or visit is None:
        raise HTTPException(status_code=404, detail="visit not found")
    directory = _existing_dir(ctx, row.dir)
    record: VisitRecord | None = None
    if directory is not None and (directory / "visit.json").is_file():
        try:
            record = read_visit_json(directory)
        except VisitFileError as exc:
            log.warning("unreadable visit.json", extra={"visit_id": visit_id, "error": str(exc)})
    return _json(_detail(ctx, row, visit, record, directory))


def _remove_tree(ctx: WebContext, path: Path) -> None:
    root = ctx.visits_root.resolve()
    resolved = path.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise RuntimeError("refusing to delete outside the visits tree")
    if resolved.is_dir():
        shutil.rmtree(resolved)


@router.delete("/api/visits/{visit_id}")
def delete_visit(visit_id: str, ctx: Ctx) -> Response:
    _check_id(visit_id)
    with ctx.connection() as conn:
        row = db.get_visit_row(conn, visit_id)
        if row is None:
            raise HTTPException(status_code=404, detail="visit not found")
        if row.state in BUSY_STATES:
            raise HTTPException(
                status_code=409,
                detail=f"visit is {row.state.value}; it can be deleted once ready or failed",
            )
        if row.dir:
            directory = safe_visit_dir(ctx, row.dir)
            if directory is None:
                log.error(
                    "not deleting a visit whose directory is outside the visits tree",
                    extra={"visit_id": visit_id},
                )
                raise HTTPException(status_code=500, detail="visit directory is not deletable")
            try:
                _remove_tree(ctx, directory)
                _remove_tree(ctx, directory.with_name(directory.name + ".tmp"))
            except (OSError, RuntimeError) as exc:
                log.error(
                    "could not delete visit files",
                    extra={"visit_id": visit_id, "error": type(exc).__name__},
                )
                raise HTTPException(
                    status_code=500, detail="could not delete visit files"
                ) from None
        with db.transaction(conn):
            current = db.get_visit_row(conn, visit_id)
            if current is not None and current.state in BUSY_STATES:
                # The worker picked it up again meanwhile (e.g. a re-render).
                raise HTTPException(status_code=409, detail=f"visit is {current.state.value}")
            db.delete_job(conn, visit_id)
            db.delete_visit(conn, visit_id)
    log.info("visit deleted", extra={"visit_id": visit_id})
    return Response(status_code=204)


# -- stats ---------------------------------------------------------------------------


@router.get("/api/stats/plates")
def stats_plates(ctx: Ctx, days: Annotated[int, Query(ge=1, le=3650)] = 30) -> JSONResponse:
    now = ctx.clock()
    since = now - timedelta(days=days)
    with ctx.connection() as conn:
        with db.transaction(conn, immediate=False):
            data = plate_stats(conn, since=since, until=now, days=days, cameras=ctx.config.cameras)
    return _json(data)


# -- push ----------------------------------------------------------------------------


async def read_json_body(request: Request) -> dict[str, Any]:
    """The request's JSON object body (at most :data:`MAX_PUSH_BODY_BYTES`), else 400/413."""
    length = request.headers.get("content-length")
    if length is not None and (not length.isdigit() or int(length) > MAX_PUSH_BODY_BYTES):
        raise HTTPException(status_code=413, detail="request body too large")
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_PUSH_BODY_BYTES:
            raise HTTPException(status_code=413, detail="request body too large")
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="body must be JSON") from None
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return data


def _valid_endpoint(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_ENDPOINT_LENGTH:
        raise HTTPException(status_code=400, detail="'endpoint' must be an https URL")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise HTTPException(status_code=400, detail="'endpoint' must be an https URL") from None
    del port
    if parts.scheme != "https" or not host or parts.username or parts.password:
        raise HTTPException(status_code=400, detail="'endpoint' must be an https URL")
    if any(ch.isspace() for ch in value):
        raise HTTPException(status_code=400, detail="'endpoint' must be an https URL")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise HTTPException(status_code=400, detail="'endpoint' must name a push service host")
    if "." not in host or host == "localhost" or host.endswith(".localhost"):
        raise HTTPException(status_code=400, detail="'endpoint' must name a push service host")
    return value


def _b64url_key(value: Any, name: str, length: int) -> str:
    message = f"'keys.{name}' must be base64url of {length} bytes"
    if not isinstance(value, str) or not _B64URL_RE.match(value) or len(value) > 128:
        raise HTTPException(status_code=400, detail=message)
    try:
        raw = base64.urlsafe_b64decode(value.rstrip("=") + "=" * (-len(value.rstrip("=")) % 4))
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail=message) from None
    if len(raw) != length or (name == "p256dh" and raw[0] != 0x04):
        raise HTTPException(status_code=400, detail=message)
    return value


@router.post("/api/push/subscriptions")
async def add_subscription(request: Request, ctx: Ctx) -> JSONResponse:
    data = await read_json_body(request)
    endpoint = _valid_endpoint(data.get("endpoint"))
    keys = data.get("keys")
    if not isinstance(keys, dict):
        raise HTTPException(status_code=400, detail="'keys' must be an object")
    p256dh = _b64url_key(keys.get("p256dh"), "p256dh", 65)
    auth = _b64url_key(keys.get("auth"), "auth", 16)
    user_agent = (request.headers.get("user-agent") or "")[:MAX_USER_AGENT_LENGTH] or None

    def store() -> None:
        with ctx.connection() as conn:
            db.add_push_subscription(conn, endpoint, p256dh, auth, user_agent)

    await run_in_threadpool(store)
    log.info("push subscription stored", extra={"push_host": urlsplit(endpoint).hostname})
    return _json({"subscribed": True}, status_code=201)


@router.delete("/api/push/subscriptions")
async def remove_subscription(request: Request, ctx: Ctx) -> JSONResponse:
    data = await read_json_body(request)
    endpoint = data.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > MAX_ENDPOINT_LENGTH:
        raise HTTPException(status_code=400, detail="'endpoint' is required")

    def remove() -> bool:
        with ctx.connection() as conn:
            return db.remove_push_subscription(conn, endpoint)

    removed = await run_in_threadpool(remove)
    return _json({"removed": removed})


@router.get("/api/push/vapid-public-key")
def vapid_public_key(ctx: Ctx) -> JSONResponse:
    return _json({"public_key": ctx.vapid_keys.public_key})


@router.post("/api/push/test")
async def push_test(request: Request, ctx: Ctx) -> JSONResponse:
    data = await read_json_body(request)
    endpoint = data.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > MAX_ENDPOINT_LENGTH:
        raise HTTPException(status_code=400, detail="'endpoint' is required")
    # send_test_notification uses the connection on this (the event loop's) thread.
    with ctx.connection() as conn:
        try:
            result = await send_test_notification(
                conn, endpoint, ctx.config, ctx.vapid_keys, sender=ctx.push_sender
            )
        except SubscriptionNotFoundError:
            raise HTTPException(status_code=404, detail="subscription not found") from None
    return _json(
        {
            "ok": result.outcome.value == "sent",
            "outcome": result.outcome.value,
            "status": result.status,
            "error": result.error,
        }
    )


# -- media -------------------------------------------------------------------------------


def _media_path(ctx: WebContext, visit_id: str, name: str) -> Path | None:
    with ctx.connection() as conn:
        row = db.get_visit_row(conn, visit_id)
    if row is None:
        return None
    directory = safe_visit_dir(ctx, row.dir)
    return None if directory is None else directory / name


@router.api_route("/media/{visit_id}/{name}", methods=["GET", "HEAD"])
async def media(visit_id: str, name: str, request: Request, ctx: Ctx) -> Response:
    media_type = MEDIA_FILES.get(name)
    if media_type is None or not _VISIT_ID_RE.match(visit_id):
        raise HTTPException(status_code=404, detail="not found")
    path = await run_in_threadpool(_media_path, ctx, visit_id, name)
    response = None
    if path is not None:
        response = await file_response(
            request, path, media_type=media_type, cache_control=MEDIA_CACHE_CONTROL
        )
    if response is None:
        raise HTTPException(status_code=404, detail="not found")
    return response
