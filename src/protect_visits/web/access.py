"""Cloudflare Access JWT checks for the web app (spec C9, "Access control").

When ``web.access.enforce_jwt`` is true, every request except the exempt paths
(``/healthz``) must carry a valid Access JWT:

- The token is taken from the ``Cf-Access-Jwt-Assertion`` header if that header
  is present and non-empty, else from the ``CF_Authorization`` cookie. There is
  no app session or cookie of our own: the token is verified on every request.
- Verification: RS256 only; the header's ``kid`` must name a key in the Access
  JWKS (``web.access.jwks_url``); ``aud`` must contain ``web.access.audience``;
  ``iss`` must equal ``https://<team_domain>``; ``exp`` is required and, like
  ``nbf`` when present, is checked with :data:`LEEWAY_SECONDS` (60 s) of leeway
  against the injected clock.
- Anything invalid or missing is ``403`` (body ``{"detail": "Forbidden"}``). A
  JWKS fetch failure is logged and also ``403``, never a pass.

JWKS cache (:class:`JwksCache`):

- The key set is fetched on first use and cached.
- A token whose ``kid`` is not cached triggers a refetch, at most once per
  :data:`REFETCH_INTERVAL_SECONDS` (60 s); within that interval an unknown
  ``kid`` is rejected without a fetch.
- After a failed fetch the next attempt is allowed after
  :data:`FAILED_FETCH_RETRY_SECONDS` (5 s), so one network blip does not lock
  everyone out for a minute (the 60 s limit still applies after a success).
- A cached set older than :data:`MAX_CACHE_AGE_SECONDS` (24 h) is refetched on
  the next request, so keys Cloudflare has retired stop being trusted. If that
  refresh fails the request is ``403``.
- Fetches are serialized by an ``asyncio.Lock``; concurrent requests share one
  fetch.

The HTTP transport is injectable: a :data:`JwksFetcher` is any async callable
taking the JWKS URL and returning the decoded JSON document (raising on any
failure). :func:`fetch_jwks` is the default, using ``httpx``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt.algorithms import RSAAlgorithm
from starlette.requests import cookie_parser
from starlette.types import ASGIApp, Receive, Scope, Send

from ..config import AccessConfig

__all__ = [
    "ACCESS_COOKIE",
    "ACCESS_HEADER",
    "FAILED_FETCH_RETRY_SECONDS",
    "LEEWAY_SECONDS",
    "MAX_CACHE_AGE_SECONDS",
    "MAX_TOKEN_LENGTH",
    "REFETCH_INTERVAL_SECONDS",
    "AccessDenied",
    "AccessMiddleware",
    "AccessVerifier",
    "Clock",
    "JwksCache",
    "JwksFetchError",
    "JwksFetcher",
    "fetch_jwks",
    "token_from_headers",
]

log = logging.getLogger(__name__)

ACCESS_HEADER: Final = "cf-access-jwt-assertion"
ACCESS_COOKIE: Final = "CF_Authorization"
LEEWAY_SECONDS: Final = 60.0
REFETCH_INTERVAL_SECONDS: Final = 60.0
FAILED_FETCH_RETRY_SECONDS: Final = 5.0
MAX_CACHE_AGE_SECONDS: Final = 24 * 3600.0
MAX_TOKEN_LENGTH: Final = 16 * 1024
JWKS_TIMEOUT_SECONDS: Final = 5.0
_ALGORITHM: Final = "RS256"

JwksFetcher = Callable[[str], Awaitable[Any]]
"""Fetches the JWKS document at a URL and returns the decoded JSON; raises on failure."""

Clock = Callable[[], datetime]
"""Returns the current time (aware UTC)."""


class AccessDenied(Exception):
    """The request has no valid Access token. The message is for logs only."""


class JwksFetchError(Exception):
    """The JWKS could not be fetched or holds no usable RS256 key."""


async def fetch_jwks(url: str) -> Any:
    """The default :data:`JwksFetcher`: ``GET url`` with ``httpx`` (5 s timeout, no redirects)."""
    async with httpx.AsyncClient(timeout=JWKS_TIMEOUT_SECONDS, follow_redirects=False) as client:
        response = await client.get(url, headers={"Accept": "application/json"})
        response.raise_for_status()
        return response.json()


def _parse_jwks(document: Any) -> dict[str, RSAPublicKey]:
    """The usable RS256 signing keys of a JWKS document, by ``kid``."""
    if not isinstance(document, Mapping):
        raise JwksFetchError("JWKS is not a JSON object")
    raw_keys = document.get("keys")
    if not isinstance(raw_keys, list):
        raise JwksFetchError("JWKS has no 'keys' list")
    keys: dict[str, RSAPublicKey] = {}
    for entry in raw_keys:
        if not isinstance(entry, Mapping):
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid or entry.get("kty") != "RSA":
            continue
        if entry.get("use", "sig") != "sig" or entry.get("alg", _ALGORITHM) != _ALGORITHM:
            continue
        try:
            key = RSAAlgorithm.from_jwk(json.dumps(dict(entry)))
        except (jwt.InvalidKeyError, ValueError, TypeError, KeyError):
            log.warning("ignoring malformed JWKS key", extra={"kid": kid})
            continue
        if isinstance(key, RSAPublicKey):
            keys[kid] = key
    if not keys:
        raise JwksFetchError("JWKS holds no usable RS256 key")
    return keys


class JwksCache:
    """Cached Access signing keys with rate-limited refetching (see module docstring)."""

    def __init__(self, url: str, fetcher: JwksFetcher, clock: Clock) -> None:
        self.url = url
        self._fetcher = fetcher
        self._clock = clock
        self._keys: dict[str, RSAPublicKey] = {}
        self._fetched_at: float | None = None  # last successful fetch
        self._attempted_at: float | None = None  # last attempt, success or not
        self._last_failed = False
        self._lock = asyncio.Lock()
        self.fetch_count = 0  # attempts made (for tests and /healthz-style diagnostics)

    def _now(self) -> float:
        return self._clock().timestamp()

    def _stale(self, now: float) -> bool:
        return self._fetched_at is None or now - self._fetched_at >= MAX_CACHE_AGE_SECONDS

    def _may_fetch(self, now: float) -> bool:
        if self._attempted_at is None:
            return True
        wait = FAILED_FETCH_RETRY_SECONDS if self._last_failed else REFETCH_INTERVAL_SECONDS
        return now - self._attempted_at >= wait

    async def _fetch(self) -> None:
        self.fetch_count += 1
        self._attempted_at = self._now()
        try:
            document = await self._fetcher(self.url)
            keys = _parse_jwks(document)
        except Exception as exc:
            self._last_failed = True
            # The type only: transport messages may be long; the URL is not secret.
            log.warning(
                "Access JWKS fetch failed",
                extra={"jwks_url": self.url, "error": type(exc).__name__},
            )
            raise JwksFetchError(f"JWKS fetch failed: {type(exc).__name__}") from exc
        self._keys = keys
        self._fetched_at = self._attempted_at
        self._last_failed = False
        log.info("Access JWKS fetched", extra={"jwks_url": self.url, "kids": sorted(keys)})

    async def get_key(self, kid: str) -> RSAPublicKey:
        """The key for ``kid``, fetching or refetching the JWKS when allowed.

        Raises :class:`JwksFetchError` when a needed fetch fails and
        :class:`AccessDenied` when the ``kid`` is unknown.
        """
        now = self._now()
        if not self._stale(now):
            key = self._keys.get(kid)
            if key is not None:
                return key
        async with self._lock:
            now = self._now()
            stale = self._stale(now)
            if not stale and kid in self._keys:
                return self._keys[kid]
            if self._may_fetch(now):
                await self._fetch()
            elif stale:
                # No current key set and the last attempt failed moments ago.
                raise JwksFetchError("no current JWKS; the last fetch failed")
            key = self._keys.get(kid)
        if key is None:
            raise AccessDenied("unknown key id")
        return key


def _numeric(claims: Mapping[str, Any], name: str) -> float | None:
    value = claims.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise AccessDenied(f"'{name}' claim is not a number")
    return float(value)


@dataclass(frozen=True, slots=True)
class _Settings:
    audience: str
    issuer: str


class AccessVerifier:
    """Verifies Cloudflare Access JWTs against a :class:`JwksCache`."""

    def __init__(self, access: AccessConfig, fetcher: JwksFetcher, clock: Clock) -> None:
        if not access.team_domain or not access.audience or not access.jwks_url:
            raise ValueError("Access team domain, audience and JWKS URL are required")
        self._settings = _Settings(audience=access.audience, issuer=f"https://{access.team_domain}")
        self._clock = clock
        self.jwks = JwksCache(access.jwks_url, fetcher, clock)

    async def verify(self, token: str) -> dict[str, Any]:
        """The verified claims. Raises :class:`AccessDenied` (or :class:`JwksFetchError`)."""
        if not token or len(token) > MAX_TOKEN_LENGTH:
            raise AccessDenied("token missing or too long")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AccessDenied(f"malformed token: {type(exc).__name__}") from None
        if header.get("alg") != _ALGORITHM:
            raise AccessDenied("token algorithm is not RS256")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AccessDenied("token has no key id")
        key = await self.jwks.get_key(kid)
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key,
                algorithms=[_ALGORITHM],
                audience=self._settings.audience,
                issuer=self._settings.issuer,
                options={
                    "require": ["exp", "iss", "aud"],
                    # Times are checked below against the injected clock.
                    "verify_exp": False,
                    "verify_nbf": False,
                    "verify_iat": False,
                },
            )
        except jwt.PyJWTError as exc:
            raise AccessDenied(f"invalid token: {type(exc).__name__}") from None
        now = self._clock().timestamp()
        exp = _numeric(claims, "exp")
        if exp is None or now > exp + LEEWAY_SECONDS:
            raise AccessDenied("token expired")
        nbf = _numeric(claims, "nbf")
        if nbf is not None and now < nbf - LEEWAY_SECONDS:
            raise AccessDenied("token not yet valid")
        return claims


def token_from_headers(headers: Iterable[tuple[bytes, bytes]]) -> str | None:
    """The Access token of a request: the assertion header first, else the cookie."""
    cookies: list[str] = []
    for name, value in headers:
        lname = name.lower()
        if lname == ACCESS_HEADER.encode():
            text = value.decode("latin-1").strip()
            if text:
                return text
        elif lname == b"cookie":
            cookies.append(value.decode("latin-1"))
    for cookie_header in cookies:
        cookie = cookie_parser(cookie_header).get(ACCESS_COOKIE)
        if cookie and cookie.strip():
            return cookie.strip()
    return None


_FORBIDDEN_BODY = b'{"detail":"Forbidden"}'


async def _send_forbidden(send: Send) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(_FORBIDDEN_BODY)).encode()),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": _FORBIDDEN_BODY})


class AccessMiddleware:
    """ASGI middleware: ``403`` unless the request carries a valid Access JWT.

    ``verifier=None`` turns the check off (``enforce_jwt: false``). Paths in
    ``exempt_paths`` (exact match) are never checked. Verified claims are put in
    ``scope["state"]["access_claims"]``. WebSocket connections are refused.
    """

    def __init__(
        self,
        app: ASGIApp,
        verifier: AccessVerifier | None,
        *,
        exempt_paths: Iterable[str] = ("/healthz",),
    ) -> None:
        self.app = app
        self.verifier = verifier
        self.exempt_paths = frozenset(exempt_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or self.verifier is None:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and scope.get("path") in self.exempt_paths:
            await self.app(scope, receive, send)
            return
        token = token_from_headers(scope.get("headers", []))
        try:
            if token is None:
                raise AccessDenied("no Access token")
            claims = await self.verifier.verify(token)
        except (AccessDenied, JwksFetchError) as exc:
            log.info(
                "request denied by Access check",
                extra={"path": scope.get("path"), "reason": str(exc)},
            )
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await _send_forbidden(send)
            return
        state = scope.setdefault("state", {})
        state["access_claims"] = claims
        await self.app(scope, receive, send)
