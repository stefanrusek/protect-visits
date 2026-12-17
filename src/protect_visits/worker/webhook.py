"""Alarm Manager webhook receiver (spec 3.2 and chunk C2).

Protect's Alarm Manager POSTs JSON to ``/hooks/protect/<secret>`` when a
detection starts. Each request is turned into :class:`DetectionSignal`\\ s and
handed to a non-blocking ``sink`` (the grouper's input queue); the response is
``204`` and never waits on Protect.

Public API (wired by C7):

- :func:`create_webhook_app` builds the FastAPI app (``POST /hooks/protect/{secret}``,
  ``GET /healthz`` and, when a ``replay`` handler is given, C12's
  ``POST /admin/replay/{secret}``).
- :func:`create_webhook_server` wraps it in a ``uvicorn.Server`` on
  ``webhook.listen`` with logging left to :func:`protect_visits.logging_setup.setup_logging`
  and the webhook path redacted from the access log.
- :class:`CameraDirectory` is the usual ``camera_resolver``: it maps the
  webhook's ``device`` (a Protect camera id, a MAC given as an alias, or a
  camera name) to an in-scope camera. Call :meth:`CameraDirectory.update` with
  ``gateway.list_cameras()`` once Protect is reachable; until then every device
  is unknown and its triggers are dropped (the reconciler catches up).
- :func:`parse_alarm_payload` / :func:`parse_alarm` are the pure parsers.

Responses: wrong secret (or a present ``X-Protect-Visits-Token`` header that
does not match) ``404`` with the same body as an unknown route; body over
64 KB ``413``; malformed JSON, or JSON without an ``alarm`` object, ``400``;
a sink that raises (e.g. ``queue.Full``) ``503``; otherwise ``204``. Any other
method on the hook route is also ``404``, so the route is never revealed.

Replay (C12): ``POST /admin/replay/{secret}`` takes a
:class:`~protect_visits.replay.ReplayRequest` and awaits the ``replay``
handler on the server's event loop. Same secret check and ``404`` as the hook;
no handler wired ``503``; body over 4 KB ``413``; malformed JSON, an invalid
body, ``to`` not after ``from``, a window over 6 hours or an unknown camera key
``400``; a :class:`ReplayRefusedError` from the handler gives its status (``409``
while a visit is open); any other handler error ``502``; otherwise ``200`` with
the handler's JSON.

Secrets: the factory registers ``webhook.secret`` with every
:class:`~protect_visits.logging_setup.JsonFormatter` on the root logger and adds
:class:`WebhookPathRedactor` to the ``uvicorn.access`` logger, which rewrites
``/hooks/protect/<anything>`` to ``/hooks/protect/***`` (and the same for
``/admin/replay/``) before any handler sees the record. Both are idempotent.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from .. import __version__
from ..config import CameraConfig, Config
from ..logging_setup import JsonFormatter
from ..models import DetectionSignal, ProtectCamera
from ..replay import MAX_WINDOW, REPLAY_PATH, ReplayRequest
from ..timeutil import to_iso_z, utc_now

__all__ = [
    "BUILD_COMMIT_ENV",
    "HOOK_PATH",
    "MAX_BODY_BYTES",
    "MAX_REPLAY_BODY_BYTES",
    "REPLAY_PATH",
    "TOKEN_HEADER",
    "UNKNOWN_KIND",
    "AcceptedSignal",
    "AlarmParse",
    "CameraDirectory",
    "CameraResolver",
    "HealthProvider",
    "PayloadError",
    "ReplayHandler",
    "ReplayRefusedError",
    "ResolvedCamera",
    "SignalSink",
    "WebhookPathRedactor",
    "WebhookStats",
    "create_webhook_app",
    "create_webhook_server",
    "install_log_redaction",
    "parse_alarm",
    "parse_alarm_payload",
]

log = logging.getLogger(__name__)

HOOK_PATH = "/hooks/protect/{secret}"
TOKEN_HEADER = "X-Protect-Visits-Token"
MAX_BODY_BYTES = 64 * 1024
MAX_REPLAY_BODY_BYTES = 4 * 1024
UNKNOWN_KIND = "unknown"
BUILD_COMMIT_ENV = "PV_BUILD_COMMIT"

_NOT_FOUND_BODY = {"detail": "Not Found"}  # what FastAPI returns for an unknown route


# -- camera resolution ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResolvedCamera:
    """An in-scope camera as seen by the webhook: its Protect id and its config."""

    protect_id: str
    camera: CameraConfig


CameraResolver = Callable[[str], ResolvedCamera | None]
"""Maps a webhook ``device`` string to an in-scope camera, or ``None`` (out of scope/unknown)."""

SignalSink = Callable[[DetectionSignal], None]
"""Receives each signal on the server's event loop; must not block (e.g. ``queue.put_nowait``)."""

HealthProvider = Callable[[], Mapping[str, object]]
"""Extra fields for ``GET /healthz`` (Protect connectivity, reconcile time, queue depth, ...)."""

ReplayHandler = Callable[[ReplayRequest], Awaitable[Mapping[str, object]]]
"""Does a C12 replay on the server's event loop and returns the JSON answer."""


class ReplayRefusedError(Exception):
    """Raised by a :data:`ReplayHandler` to answer ``status_code`` with ``detail``."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _norm_id(value: str) -> str:
    # Protect ids are hex; MACs come as AABBCCDDEEFF or aa:bb:cc:dd:ee:ff.
    return value.strip().replace(":", "").replace("-", "").casefold()


def _norm_name(value: str) -> str:
    return value.strip().casefold()


class CameraDirectory:
    """A :data:`CameraResolver` built from Protect's camera list and the config.

    A Protect camera is in scope when its name matches a configured camera's
    ``protect_name`` (case-insensitive). A device then resolves by Protect id,
    by an alias (e.g. the camera's MAC, mapped to its Protect id), or by
    Protect camera name, in that order. Id and alias matching ignores case and
    ``:``/``-`` separators. Empty until :meth:`update` is called.

    :meth:`update` swaps the lookup tables in one assignment, so it is safe to
    call from another thread while requests are being served.
    """

    def __init__(
        self,
        config: Config,
        protect_cameras: Iterable[ProtectCamera] = (),
        *,
        aliases: Mapping[str, str] | None = None,
    ) -> None:
        self._config = config
        self._tables: tuple[dict[str, ResolvedCamera], dict[str, ResolvedCamera]] = ({}, {})
        self.update(protect_cameras, aliases=aliases)

    def update(
        self,
        protect_cameras: Iterable[ProtectCamera],
        *,
        aliases: Mapping[str, str] | None = None,
    ) -> list[str]:
        """Replace the mapping. ``aliases`` maps extra device strings to Protect ids.

        Returns the keys of configured cameras that Protect did not list.
        """
        by_id: dict[str, ResolvedCamera] = {}
        by_name: dict[str, ResolvedCamera] = {}
        for pc in protect_cameras:
            cam = self._config.camera_by_protect_name(pc.name)
            if cam is None:
                continue
            resolved = ResolvedCamera(protect_id=pc.id, camera=cam)
            by_id[_norm_id(pc.id)] = resolved
            by_name[_norm_name(pc.name)] = resolved
        for alias, protect_id in (aliases or {}).items():
            target = by_id.get(_norm_id(protect_id))
            if target is not None and alias.strip():
                by_id.setdefault(_norm_id(alias), target)
        self._tables = (by_id, by_name)
        mapped = {r.camera.key for r in by_id.values()}
        return [c.key for c in self._config.cameras_by_order if c.key not in mapped]

    def resolve(self, device: str) -> ResolvedCamera | None:
        by_id, by_name = self._tables
        return by_id.get(_norm_id(device)) or by_name.get(_norm_name(device))

    def __call__(self, device: str) -> ResolvedCamera | None:
        return self.resolve(device)


# -- payload parsing --------------------------------------------------------------


class PayloadError(ValueError):
    """Valid JSON that is not an Alarm Manager payload (no ``alarm`` object)."""


@dataclass(frozen=True, slots=True)
class AcceptedSignal:
    signal: DetectionSignal
    camera_key: str


@dataclass(frozen=True, slots=True)
class AlarmParse:
    """Result of :func:`parse_alarm`: accepted signals and devices that were dropped."""

    accepted: list[AcceptedSignal]
    dropped_devices: list[str]

    @property
    def signals(self) -> list[DetectionSignal]:
        return [a.signal for a in self.accepted]


def _as_dict(value: object) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: object) -> str | None:
    """A non-empty string from a JSON value (numbers are accepted and stringified)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float | str):
        text = str(value).strip()
        return text or None
    return None


def _condition_kind(alarm: Mapping[str, Any]) -> str:
    conditions = _as_list(alarm.get("conditions"))
    first = _as_dict(conditions[0]) if conditions else None
    condition = _as_dict(first.get("condition")) if first else None
    kind = _text(condition.get("source")) if condition else None
    return kind or UNKNOWN_KIND


def parse_alarm(
    payload: object,
    received_at: datetime,
    camera_resolver: CameraResolver,
) -> AlarmParse:
    """Turn an Alarm Manager payload into signals (spec C2 rules).

    - Each ``alarm.triggers[]`` entry with a ``device`` becomes one signal;
      ``kind`` is its ``key`` (else the first condition's ``source``, else
      ``"unknown"``); ``eventId`` may be missing (``event_id=None``).
    - With no usable triggers, one signal per distinct ``alarm.sources[].device``
      (sources with ``type == "exclude"`` are skipped), ``kind`` from
      ``alarm.conditions[0].condition.source`` or ``"unknown"``, no event id.
    - Devices the resolver does not know (out of scope) are dropped.
    - Unknown fields and malformed entries are ignored.

    Raises :class:`PayloadError` if ``payload`` has no ``alarm`` object.
    """
    root = _as_dict(payload)
    alarm = _as_dict(root.get("alarm")) if root is not None else None
    if alarm is None:
        raise PayloadError("payload has no 'alarm' object")

    condition_kind = _condition_kind(alarm)
    candidates: list[tuple[str, str | None, str]] = []  # (device, event_id, kind)
    for entry in _as_list(alarm.get("triggers")):
        trigger = _as_dict(entry)
        device = _text(trigger.get("device")) if trigger else None
        if trigger is None or device is None:
            continue
        kind = _text(trigger.get("key")) or condition_kind
        candidates.append((device, _text(trigger.get("eventId")), kind))
    if not candidates:
        seen: set[str] = set()
        for entry in _as_list(alarm.get("sources")):
            source = _as_dict(entry)
            device = _text(source.get("device")) if source else None
            if source is None or device is None or device in seen:
                continue
            if _text(source.get("type")) == "exclude":
                continue
            seen.add(device)
            candidates.append((device, None, condition_kind))

    accepted: list[AcceptedSignal] = []
    dropped: list[str] = []
    for device, event_id, kind in candidates:
        resolved = camera_resolver(device)
        if resolved is None:
            dropped.append(device)
            continue
        signal = DetectionSignal(
            camera_protect_id=resolved.protect_id,
            event_id=event_id,
            kind=kind,
            received_at=received_at,
            source="webhook",
        )
        accepted.append(AcceptedSignal(signal=signal, camera_key=resolved.camera.key))
    return AlarmParse(accepted=accepted, dropped_devices=dropped)


def parse_alarm_payload(
    payload: object,
    received_at: datetime,
    camera_resolver: CameraResolver,
) -> list[DetectionSignal]:
    """The signals of :func:`parse_alarm` (raises :class:`PayloadError` likewise)."""
    return parse_alarm(payload, received_at, camera_resolver).signals


# -- logging redaction ----------------------------------------------------------------

_HOOK_PATH_RE = re.compile(r"(/hooks/protect/|/admin/replay/)[^?\s\"']*")


def _redact(value: object) -> object:
    return _HOOK_PATH_RE.sub(r"\1***", value) if isinstance(value, str) else value


class WebhookPathRedactor(logging.Filter):
    """Rewrites ``/hooks/protect/<anything>`` to ``/hooks/protect/***`` in a record.

    Attached to the ``uvicorn.access`` logger, so the access log never shows the
    secret path segment, whatever handler or formatter is in use.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _HOOK_PATH_RE.sub(r"\1***", record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact(a) for a in record.args)
        elif isinstance(record.args, Mapping):
            record.args = {k: _redact(v) for k, v in record.args.items()}
        return True


def install_log_redaction(secret: str | None = None) -> None:
    """Redact the webhook path in uvicorn's access log; register ``secret`` for JSON logs.

    Idempotent. ``secret`` is added to every :class:`JsonFormatter` currently on
    the root logger's handlers (``setup_logging`` already does this when given
    the secret, as the CLI does).
    """
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, WebhookPathRedactor) for f in access.filters):
        access.addFilter(WebhookPathRedactor())
    if secret:
        for handler in logging.getLogger().handlers:
            if isinstance(handler.formatter, JsonFormatter):
                handler.formatter.add_secret(secret)


# -- the app ------------------------------------------------------------------------------


@dataclass(slots=True)
class WebhookStats:
    """Counters shown by ``/healthz``; available to C7 as ``app.state.webhook_stats``."""

    last_webhook_at: datetime | None = None
    webhooks_accepted: int = 0
    signals_delivered: int = 0
    signals_dropped: int = 0  # out-of-scope or unknown devices

    def as_json(self) -> dict[str, object]:
        return {
            "last_at": to_iso_z(self.last_webhook_at) if self.last_webhook_at else None,
            "accepted": self.webhooks_accepted,
            "signals": self.signals_delivered,
            "dropped": self.signals_dropped,
        }


def _not_found() -> JSONResponse:
    return JSONResponse(_NOT_FOUND_BODY, status_code=404)


def _error(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)


def create_webhook_app(
    config: Config,
    sink: SignalSink,
    *,
    camera_resolver: CameraResolver,
    health: HealthProvider | None = None,
    clock: Callable[[], datetime] = utc_now,
    replay: ReplayHandler | None = None,
) -> FastAPI:
    """The worker's HTTP app: ``POST /hooks/protect/{secret}``, ``GET /healthz`` and
    ``POST /admin/replay/{secret}``.

    ``sink`` gets each in-scope signal, on the event loop, and must not block.
    ``camera_resolver`` maps webhook devices to cameras (usually a
    :class:`CameraDirectory`). ``health`` adds fields to ``/healthz`` (it may
    override the defaults). ``clock`` gives ``received_at`` (aware UTC).
    ``replay`` does a C12 replay (without it the replay route answers ``503``
    to a correct secret). ``PV_BUILD_COMMIT`` is read when the app is created.
    """
    expected = config.webhook.secret.encode("utf-8")
    install_log_redaction(config.webhook.secret)
    build_commit = os.environ.get(BUILD_COMMIT_ENV) or None
    stats = WebhookStats()

    app = FastAPI(
        title="protect-visits worker",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.webhook_stats = stats

    def authorized(path_secret: str, header_token: str | None) -> bool:
        ok = hmac.compare_digest(path_secret.encode("utf-8", "surrogateescape"), expected)
        if header_token is not None:
            ok &= hmac.compare_digest(header_token.encode("utf-8", "surrogateescape"), expected)
        return ok

    @app.post(HOOK_PATH, include_in_schema=False)
    async def protect_hook(secret: str, request: Request) -> Response:
        if not authorized(secret, request.headers.get(TOKEN_HEADER)):
            return _not_found()
        received_at = clock()

        declared = request.headers.get("content-length")
        if declared is not None:
            declared = declared.strip()
            if not (declared.isascii() and declared.isdigit()):
                return _error(400, "Bad Content-Length")
            if int(declared) > MAX_BODY_BYTES:
                log.warning("webhook rejected: body too large", extra={"bytes": int(declared)})
                return _error(413, "Payload Too Large")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                log.warning("webhook rejected: body too large", extra={"bytes": len(body)})
                return _error(413, "Payload Too Large")

        try:
            payload = json.loads(bytes(body))
        except ValueError:
            log.warning("webhook rejected: malformed JSON", extra={"bytes": len(body)})
            return _error(400, "Malformed JSON")
        try:
            parsed = parse_alarm(payload, received_at, camera_resolver)
        except PayloadError as exc:
            keys = sorted(map(str, payload)) if isinstance(payload, dict) else []
            log.warning(
                "webhook rejected: not an Alarm Manager payload",
                extra={"reason": str(exc), "payload_keys": keys},
            )
            return _error(400, "Not an Alarm Manager payload")

        stats.last_webhook_at = received_at
        stats.webhooks_accepted += 1
        stats.signals_dropped += len(parsed.dropped_devices)
        if parsed.dropped_devices:
            log.info(
                "webhook triggers dropped: camera not in scope or not known yet",
                extra={"devices": parsed.dropped_devices},
            )
        failed = 0
        for item in parsed.accepted:
            signal = item.signal
            try:
                sink(signal)
            except Exception:
                failed += 1
                log.exception(
                    "webhook signal not queued",
                    extra={"camera_key": item.camera_key, "event_id": signal.event_id},
                )
                continue
            stats.signals_delivered += 1
            log.info(
                "webhook accepted",
                extra={
                    "camera_key": item.camera_key,
                    "kind": signal.kind,
                    "event_id": signal.event_id,
                },
            )
        if not parsed.accepted:
            log.info("webhook accepted with no in-scope triggers")
        if failed:
            return _error(503, "Queue unavailable")
        return Response(status_code=204)

    @app.api_route(
        HOOK_PATH,
        methods=["GET", "PUT", "PATCH", "DELETE", "OPTIONS"],
        include_in_schema=False,
    )
    async def hook_other_methods() -> Response:
        return _not_found()

    @app.post(REPLAY_PATH, include_in_schema=False)
    async def admin_replay(secret: str, request: Request) -> Response:
        if not authorized(secret, request.headers.get(TOKEN_HEADER)):
            return _not_found()
        if replay is None:
            return _error(503, "Replay is not available in this process")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_REPLAY_BODY_BYTES:
                return _error(413, "Payload Too Large")
        try:
            payload = json.loads(bytes(body))
        except ValueError:
            return _error(400, "Malformed JSON")
        try:
            req = ReplayRequest.model_validate(payload)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'body'}: {e['msg']}" for e in exc.errors()
            )
            return _error(400, f"Invalid replay request: {problems}")
        if req.end <= req.start:
            return _error(400, "'to' must be after 'from'")
        if req.end - req.start > MAX_WINDOW:
            hours = MAX_WINDOW.total_seconds() / 3600
            return _error(400, f"The window is longer than {hours:g} hours")
        if req.cameras is not None:
            known = {c.key for c in config.cameras}
            unknown = [k for k in req.cameras if k not in known]
            if not req.cameras:
                return _error(400, "'cameras' must name at least one camera, or be null for all")
            if unknown:
                return _error(400, f"Unknown camera key(s): {', '.join(unknown)}")
        log.info(
            "replay requested",
            extra={
                "from": to_iso_z(req.start),
                "to": to_iso_z(req.end),
                "cameras": req.cameras,
                "dry_run": req.dry_run,
            },
        )
        try:
            answer = await replay(req)
        except ReplayRefusedError as exc:
            log.info("replay refused", extra={"status": exc.status_code, "reason": exc.detail})
            return _error(exc.status_code, exc.detail)
        except Exception as exc:
            log.exception("replay failed")
            return _error(502, f"Replay failed: {exc}")
        return JSONResponse(jsonable_encoder(answer), status_code=200)

    @app.api_route(
        REPLAY_PATH,
        methods=["GET", "PUT", "PATCH", "DELETE", "OPTIONS"],
        include_in_schema=False,
    )
    async def replay_other_methods() -> Response:
        return _not_found()

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> JSONResponse:
        data: dict[str, object] = {"status": "ok", "version": __version__}
        if build_commit:
            data["build_commit"] = build_commit
        data["webhook"] = stats.as_json()
        status = 200
        if health is not None:
            try:
                data.update(health())
            except Exception:
                log.exception("health provider failed")
                data["status"] = "error"
                status = 503
        return JSONResponse(jsonable_encoder(data), status_code=status)

    return app


def create_webhook_server(
    app: FastAPI,
    config: Config,
    *,
    host: str | None = None,
    port: int | None = None,
) -> uvicorn.Server:
    """A ``uvicorn.Server`` for ``app`` on ``webhook.listen`` (``host``/``port`` override it).

    Uses ``log_config=None`` so records go through the root logger set up by
    ``setup_logging``, keeps the access log (with the hook path redacted), and
    sends no ``Server`` header. Run it with ``await server.serve()``.
    """
    install_log_redaction(config.webhook.secret)
    uv_config = uvicorn.Config(
        app,
        host=config.webhook.listen_host if host is None else host,
        port=config.webhook.listen_port if port is None else port,
        log_config=None,
        access_log=True,
        server_header=False,
        proxy_headers=False,
    )
    return uvicorn.Server(uv_config)
