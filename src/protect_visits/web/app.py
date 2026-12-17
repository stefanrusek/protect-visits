"""The ``web`` FastAPI app (spec C9) and ``protect-visits web``.

:func:`create_app` wires everything:

- the JSON API and media routes (:mod:`protect_visits.web.api`);
- the static PWA from ``web/static/`` (built by C10, see below);
- ``GET /healthz`` (liveness, exempt from the Access check): ``{"status": "ok",
  "version": ..., "build_commit": ...}`` (``build_commit`` from
  ``PV_BUILD_COMMIT``, left out when unset, as the worker does), ``503`` with
  ``"status": "error"`` when the catalog cannot be read;
- :class:`~protect_visits.web.access.AccessMiddleware` (when
  ``web.access.enforce_jwt``) and
  :class:`~protect_visits.web.files.SecurityHeadersMiddleware` (outermost, so
  every answer, ``403`` included, carries the security headers).

At creation it migrates the catalog and resolves the VAPID keys once
(:func:`protect_visits.vapid.resolve_vapid_keys`).

Static files (all behind the Access check):

- ``/``, ``/visits/{id}``, ``/plates``, ``/stats``, ``/replay`` and ``/settings`` return
  ``index.html`` (``Cache-Control: no-cache``) for the single-page app;
- ``/sw.js`` is served with ``Service-Worker-Allowed: /`` and
  ``Cache-Control: no-cache``;
- ``/manifest.webmanifest`` as ``application/manifest+json``;
- any other path is a file under ``static/`` (``no-cache``, revalidated by
  ``ETag``); dot-files and paths that leave the directory are ``404``, and so is
  every path that is not a file (no SPA fallback for unknown paths).

Injectable for tests: ``jwks_fetcher`` (the Access JWKS transport),
``push_sender`` (Web Push HTTP layer), ``clock`` (aware UTC now, used for JWT
times and the stats period), ``vapid_keys``, ``static_dir`` and
``worker_transport`` (the ``httpx`` transport the replay API (C12b) uses to
reach the worker at ``web.worker_url``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Final

import httpx
import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from .. import __version__, db
from ..config import Config
from ..push import DEFAULT_SENDER, PushSender
from ..timeutil import utc_now
from ..vapid import VapidKeys, resolve_vapid_keys
from . import api, replay_api
from .access import AccessMiddleware, AccessVerifier, JwksFetcher, fetch_jwks
from .context import WebContext, get_context
from .files import SecurityHeadersMiddleware, file_response

__all__ = [
    "BUILD_COMMIT_ENV",
    "SPA_ROUTES",
    "STATIC_CACHE_CONTROL",
    "STATIC_DIR",
    "create_app",
    "create_server",
    "run",
]

log = logging.getLogger(__name__)

BUILD_COMMIT_ENV: Final = "PV_BUILD_COMMIT"
STATIC_DIR: Final = Path(__file__).resolve().parent / "static"
STATIC_CACHE_CONTROL: Final = "no-cache"
SPA_ROUTES: Final = ("/", "/plates", "/stats", "/replay", "/settings")

_CONTENT_TYPES: Final = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_VISIT_ID_RE = re.compile(r"^[0-9A-Za-z]{1,64}$")


def _content_type(path: Path) -> str:
    return _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


def _static_path(static_dir: Path, rel: str) -> Path | None:
    """The file for URL path ``rel`` inside ``static_dir``, or ``None`` if not allowed."""
    segments = rel.split("/")
    if not rel or not all(_SEGMENT_RE.match(s) for s in segments):
        return None
    root = static_dir.resolve()
    candidate = (root / rel).resolve()
    if not candidate.is_relative_to(root) or candidate == root:
        return None
    return candidate


def _static_router() -> APIRouter:
    router = APIRouter()

    async def serve(
        request: Request,
        rel: str,
        *,
        media_type: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Response:
        ctx = get_context(request)
        path = _static_path(ctx.static_dir, rel)
        response = None
        if path is not None:
            response = await file_response(
                request,
                path,
                media_type=media_type or _content_type(path),
                cache_control=STATIC_CACHE_CONTROL,
                headers=headers,
            )
        if response is None:
            raise HTTPException(status_code=404, detail="Not Found")
        return response

    async def index(request: Request) -> Response:
        return await serve(request, "index.html")

    for route in SPA_ROUTES:
        router.add_api_route(route, index, methods=["GET", "HEAD"], include_in_schema=False)

    @router.api_route("/visits/{visit_id}", methods=["GET", "HEAD"], include_in_schema=False)
    async def visit_page(visit_id: str, request: Request) -> Response:
        if not _VISIT_ID_RE.match(visit_id):
            raise HTTPException(status_code=404, detail="Not Found")
        return await serve(request, "index.html")

    @router.api_route("/sw.js", methods=["GET", "HEAD"], include_in_schema=False)
    async def service_worker(request: Request) -> Response:
        return await serve(request, "sw.js", headers={"Service-Worker-Allowed": "/"})

    @router.api_route("/manifest.webmanifest", methods=["GET", "HEAD"], include_in_schema=False)
    async def manifest(request: Request) -> Response:
        return await serve(request, "manifest.webmanifest", media_type="application/manifest+json")

    @router.api_route("/{rel:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def asset(rel: str, request: Request) -> Response:
        return await serve(request, rel)

    return router


def create_app(
    config: Config,
    *,
    jwks_fetcher: JwksFetcher = fetch_jwks,
    push_sender: PushSender = DEFAULT_SENDER,
    clock: Callable[[], datetime] = utc_now,
    vapid_keys: VapidKeys | None = None,
    static_dir: Path | None = None,
    worker_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build the web app (see module docstring). Migrates the catalog and resolves keys."""
    conn = db.open_db(config.paths.state_db)
    conn.close()
    keys = vapid_keys if vapid_keys is not None else resolve_vapid_keys(config)
    ctx = WebContext(
        config=config,
        vapid_keys=keys,
        push_sender=push_sender,
        clock=clock,
        static_dir=static_dir if static_dir is not None else STATIC_DIR,
        worker_transport=worker_transport,
    )
    build_commit = os.environ.get(BUILD_COMMIT_ENV) or None

    app = FastAPI(
        title="protect-visits web",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.web = ctx

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> JSONResponse:
        data: dict[str, object] = {"status": "ok", "version": __version__}
        if build_commit:
            data["build_commit"] = build_commit

        def check_db() -> int:
            with ctx.connection() as c:
                return db.schema_version(c)

        try:
            await run_in_threadpool(check_db)
        except Exception as exc:
            log.error("health check: catalog unreadable", extra={"error": type(exc).__name__})
            data["status"] = "error"
            return JSONResponse(data, status_code=503, headers={"Cache-Control": "no-store"})
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    app.include_router(api.router)
    app.include_router(replay_api.router)
    app.include_router(_static_router())  # last: it has the catch-all asset route

    access = config.web.access
    verifier: AccessVerifier | None = None
    if access.enforce_jwt:
        verifier = AccessVerifier(access, jwks_fetcher, clock)
    else:
        log.warning("Cloudflare Access JWT checks are OFF (web.access.enforce_jwt is false)")
    app.add_middleware(AccessMiddleware, verifier=verifier, exempt_paths=("/healthz",))
    app.add_middleware(SecurityHeadersMiddleware)  # added last, so outermost
    return app


def create_server(app: FastAPI, config: Config) -> uvicorn.Server:
    """A ``uvicorn.Server`` on ``web.listen`` with logging left to ``setup_logging``."""
    uv_config = uvicorn.Config(
        app,
        host=config.web.listen_host,
        port=config.web.listen_port,
        log_config=None,
        access_log=True,
        server_header=False,
        proxy_headers=False,
    )
    return uvicorn.Server(uv_config)


def run(config: Config) -> int:
    """``protect-visits web``: serve until stopped (own event loop)."""
    app = create_app(config)
    server = create_server(app, config)
    log.info(
        "web app starting",
        extra={"listen": config.web.listen, "version": __version__},
    )
    asyncio.run(server.serve())
    return 0 if server.started else 1
