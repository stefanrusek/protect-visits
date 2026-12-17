"""File responses with single-range HTTP Range support, and the security headers.

:func:`file_response` serves one regular file:

- ``ETag`` (``"<mtime_ns hex>-<size hex>"``), ``Last-Modified``,
  ``Accept-Ranges: bytes`` and the given ``Cache-Control`` on every answer.
- ``Range: bytes=a-b`` / ``bytes=a-`` / ``bytes=-n`` gives ``206`` with
  ``Content-Range``. Only one range is supported: several ranges, another unit,
  a malformed header or a range that starts past the end of the file give
  ``416`` with ``Content-Range: bytes */<size>``. An end past the file is
  clamped. ``If-Range`` that does not match the ETag or ``Last-Modified``
  makes the server ignore ``Range`` and send the whole file.
- ``If-None-Match`` matching the ETag (without ``Range``) gives ``304``.
- ``HEAD`` gets the same headers and no body.
- The body is streamed in :data:`CHUNK_BYTES` pieces, read in a worker thread.

:class:`SecurityHeadersMiddleware` adds :data:`SECURITY_HEADERS` to every HTTP
response that does not already set them.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import AsyncIterator, Mapping
from email.utils import formatdate
from pathlib import Path
from typing import BinaryIO, Final

import anyio.to_thread
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = [
    "CHUNK_BYTES",
    "CONTENT_SECURITY_POLICY",
    "SECURITY_HEADERS",
    "RangeNotSatisfiable",
    "SecurityHeadersMiddleware",
    "file_response",
    "parse_range",
]

CHUNK_BYTES: Final = 256 * 1024

# Self-contained PWA: everything from our own origin, nothing inline, no frames.
CONTENT_SECURITY_POLICY: Final = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "manifest-src 'self'; "
    "worker-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

SECURITY_HEADERS: Final[Mapping[str, str]] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
}

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class RangeNotSatisfiable(Exception):
    """The ``Range`` header cannot be served (answer ``416``)."""


def parse_range(header: str, size: int) -> tuple[int, int]:
    """The inclusive ``(first, last)`` byte positions of a single-range header.

    Raises :class:`RangeNotSatisfiable` for anything else (see module docstring).
    """
    match = _RANGE_RE.match(header.strip().replace(" ", ""))
    if match is None:
        raise RangeNotSatisfiable("unsupported or malformed Range")
    first_text, last_text = match.groups()
    if not first_text and not last_text:
        raise RangeNotSatisfiable("empty range")
    if not first_text:  # suffix range: the last n bytes
        n = int(last_text)
        if n == 0 or size == 0:
            raise RangeNotSatisfiable("empty suffix range")
        return max(0, size - n), size - 1
    first = int(first_text)
    last = int(last_text) if last_text else size - 1
    if first >= size or last < first:
        raise RangeNotSatisfiable("range outside the file")
    return first, min(last, size - 1)


def _etag(st: os.stat_result) -> str:
    return f'"{st.st_mtime_ns:x}-{st.st_size:x}"'


def _etag_matches(header: str, etag: str) -> bool:
    candidates = [c.strip() for c in header.split(",")]
    weak = "W/" + etag
    return any(c in ("*", etag, weak) for c in candidates)


async def _stream(handle: BinaryIO, first: int, length: int) -> AsyncIterator[bytes]:
    try:
        await anyio.to_thread.run_sync(handle.seek, first)
        remaining = length
        while remaining > 0:
            chunk = await anyio.to_thread.run_sync(handle.read, min(CHUNK_BYTES, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        handle.close()


def _open_regular(path: Path) -> tuple[BinaryIO, os.stat_result] | None:
    try:
        handle = open(path, "rb")  # noqa: SIM115 - closed by the stream or below
    except OSError:
        return None
    try:
        st = os.fstat(handle.fileno())
    except OSError:
        handle.close()
        return None
    if not stat.S_ISREG(st.st_mode):
        handle.close()
        return None
    return handle, st


async def file_response(
    request: Request,
    path: Path,
    *,
    media_type: str,
    cache_control: str,
    headers: Mapping[str, str] | None = None,
) -> Response | None:
    """A response for the regular file at ``path``, or ``None`` if it is not one."""
    opened = await anyio.to_thread.run_sync(_open_regular, path)
    if opened is None:
        return None
    handle, st = opened
    size = st.st_size
    etag = _etag(st)
    last_modified = formatdate(st.st_mtime, usegmt=True)
    base = {
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Last-Modified": last_modified,
        "Cache-Control": cache_control,
        **(headers or {}),
    }
    req = Headers(scope=request.scope)
    range_header = req.get("range")
    if_range = req.get("if-range")
    if range_header is not None and if_range is not None:
        if if_range.strip() not in (etag, last_modified):
            range_header = None  # the client's copy is outdated: send it all

    def bodiless(status: int, extra: Mapping[str, str] | None = None) -> Response:
        handle.close()
        return Response(status_code=status, headers={**base, **(extra or {})})

    if range_header is None:
        if_none_match = req.get("if-none-match")
        if if_none_match is not None and _etag_matches(if_none_match, etag):
            return bodiless(304)
        first, last, status = 0, size - 1, 200
    else:
        try:
            first, last = parse_range(range_header, size)
        except RangeNotSatisfiable:
            return bodiless(416, {"Content-Range": f"bytes */{size}", "Content-Length": "0"})
        status = 206
        base["Content-Range"] = f"bytes {first}-{last}/{size}"
    length = last - first + 1 if size else 0
    base["Content-Length"] = str(length)
    if request.method == "HEAD":
        handle.close()
        return Response(status_code=status, headers=base, media_type=media_type)
    return StreamingResponse(
        _stream(handle, first, length), status_code=status, headers=base, media_type=media_type
    )


class SecurityHeadersMiddleware:
    """Adds :data:`SECURITY_HEADERS` to every HTTP response (keeping ones already set)."""

    def __init__(self, app: ASGIApp, headers: Mapping[str, str] = SECURITY_HEADERS) -> None:
        self.app = app
        self.headers = dict(headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                for name, value in self.headers.items():
                    if name not in response_headers:
                        response_headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)
