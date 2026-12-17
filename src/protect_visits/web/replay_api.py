"""Replay from the web app (spec C12b): the API behind the ``/replay`` page.

Routes (behind the Access check like the rest of the API):

- ``GET /api/replay`` — what the form needs: ``{"timezone", "max_hours",
  "cameras": [{"key", "name"}]}`` (cameras in grid order). Read-only.
- ``POST /api/replay`` — body ``{"from": "YYYY-MM-DDTHH:MM[:SS]", "to": ...,
  "cameras": [keys] or null, "dry_run": bool}`` with local wall-clock times in
  ``PV_TIMEZONE``. Checked exactly as the CLI checks its arguments
  (:func:`protect_visits.replay.parse_window` and
  :func:`~protect_visits.replay.check_cameras`); a bad input is ``400`` with a
  message and nothing is sent. Otherwise the UTC body is posted to the worker's
  ``POST {web.worker_url}/admin/replay/{webhook.secret}`` (60 s timeout) and the
  worker's answer is relayed, with ``"window": {"from", "to"}`` (UTC) added so
  the page can find the replayed visits. The worker's ``400``, ``409`` and
  ``502`` come back with the worker's message; an unreachable or timed-out
  worker is ``502`` "Worker unreachable"; any other worker answer is ``502``
  with a plain reason.

The webhook secret is only ever in the URL sent to the worker: never in a
response or a log line (``httpx`` logs request URLs at INFO, so its logger is
kept at WARNING, as the CLI does).
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, Final
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from ..replay import (
    MAX_WINDOW,
    REPLAY_PATH,
    ReplayInputError,
    check_cameras,
    parse_window,
    replay_body,
)
from ..timeutil import to_iso_z
from .api import NO_STORE, read_json_body
from .context import WebContext, get_context

__all__ = ["RELAYED_STATUSES", "WORKER_TIMEOUT_SECONDS", "router", "worker_replay_url"]

log = logging.getLogger(__name__)

router = APIRouter()

Ctx = Annotated[WebContext, Depends(get_context)]

WORKER_TIMEOUT_SECONDS: Final = 60.0
RELAYED_STATUSES: Final = frozenset({400, 409, 502})
UNREACHABLE: Final = (
    "Worker unreachable: the web app could not reach the worker ({reason}). "
    "Check that the worker container is running, then try again."
)


def _json(data: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers=NO_STORE)


def _bad(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=message[:1].upper() + message[1:])


def worker_replay_url(ctx: WebContext) -> str:
    """The worker's replay URL. It holds the webhook secret: never log or return it."""
    path = REPLAY_PATH.format(secret=quote(ctx.config.webhook.secret, safe=""))
    return ctx.config.web.worker_url + path


def _quiet_http_logs() -> None:
    # httpx logs every request URL at INFO (and httpcore traces at DEBUG); the
    # worker's URL holds the webhook secret.
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        if logger.getEffectiveLevel() < logging.WARNING:
            logger.setLevel(logging.WARNING)


@router.get("/api/replay")
def replay_info(ctx: Ctx) -> JSONResponse:
    hours = MAX_WINDOW.total_seconds() / 3600
    return _json(
        {
            "timezone": ctx.config.render.tz.key,
            "max_hours": int(hours) if hours.is_integer() else hours,
            "cameras": [{"key": c.key, "name": c.name} for c in ctx.config.cameras_by_order],
        }
    )


def _text(data: dict[str, Any], name: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not value.strip():
        raise _bad(f"'{name}' must be a local time like 2026-12-16T14:05")
    return value


def _cameras(data: dict[str, Any]) -> list[str] | None:
    value = data.get("cameras")
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(k, str) for k in value):
        raise _bad("'cameras' must be a list of camera keys, or null for every camera")
    return value


def _worker_detail(response: httpx.Response) -> str | None:
    try:
        data = response.json()
    except ValueError:
        return None
    detail = data.get("detail") if isinstance(data, dict) else None
    return detail if isinstance(detail, str) and detail else None


@router.post("/api/replay")
async def replay(request: Request, ctx: Ctx) -> JSONResponse:
    data = await read_json_body(request)
    unknown = sorted(set(data) - {"from", "to", "cameras", "dry_run"})
    if unknown:
        raise _bad(f"unknown field(s): {', '.join(unknown)}")
    start_text, end_text = _text(data, "from"), _text(data, "to")
    dry_run = data.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise _bad("'dry_run' must be true or false")
    try:
        start, end = parse_window(start_text, end_text, ctx.config.render.tz, labels=("From", "To"))
        cameras = check_cameras(_cameras(data), [c.key for c in ctx.config.cameras_by_order])
    except ReplayInputError as exc:
        raise _bad(str(exc)) from None

    body = replay_body(start, end, cameras, dry_run=dry_run)
    summary = {"from": body["from"], "to": body["to"], "cameras": cameras, "dry_run": dry_run}
    _quiet_http_logs()
    try:
        async with httpx.AsyncClient(
            transport=ctx.worker_transport,
            timeout=WORKER_TIMEOUT_SECONDS,
            follow_redirects=False,
        ) as client:
            response = await client.post(worker_replay_url(ctx), json=body)
    except httpx.HTTPError as exc:
        reason = "timed out" if isinstance(exc, httpx.TimeoutException) else type(exc).__name__
        log.warning("replay: worker unreachable", extra={**summary, "error": type(exc).__name__})
        raise HTTPException(status_code=502, detail=UNREACHABLE.format(reason=reason)) from None

    status = response.status_code
    log.info("replay forwarded to the worker", extra={**summary, "status": status})
    if status == 200:
        try:
            answer = response.json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise HTTPException(status_code=502, detail="The worker's answer could not be read")
        answer["window"] = {"from": to_iso_z(start), "to": to_iso_z(end)}
        return _json(answer)

    detail = _worker_detail(response)
    if status in RELAYED_STATUSES:
        raise HTTPException(status_code=status, detail=detail or f"The worker refused ({status})")
    if status == 404:
        reason = "the worker does not accept this app's webhook secret (PV_WEBHOOK_SECRET differs)"
    elif status == 503:
        reason = detail or "replay is not available in the worker"
    else:
        reason = detail or "no reason given"
    raise HTTPException(status_code=502, detail=f"The worker refused ({status}): {reason}")
