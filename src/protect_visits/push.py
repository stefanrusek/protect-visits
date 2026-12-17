"""Web Push sender (spec C8): notification payloads and delivery with ``pywebpush``.

Public API:

- :func:`format_visit_payload` / :func:`format_test_payload` build the JSON
  object the service worker shows; :func:`encode_payload` turns it into the
  compact UTF-8 JSON that is encrypted and sent (always at most
  :data:`MAX_PAYLOAD_BYTES`).
- :func:`send_visit_notification` sends one visit's payload to every stored
  subscription; :func:`send_test_notification` sends a test payload to one
  subscription, by endpoint.

Both senders are **async** (``await`` them from the worker or the web app).
Every database read and write happens on the calling thread, so a
``sqlite3.Connection`` opened with the default ``check_same_thread=True`` is
fine; only the blocking HTTP requests run in worker threads
(:func:`asyncio.to_thread`), concurrently, one per subscription.

Delivery rules: TTL 24 hours, ``Urgency: normal``, VAPID claims
``{"sub": config.push.vapid_subject}`` (``aud`` is the endpoint's origin, ``exp``
12 hours ahead, both set by ``pywebpush``). A ``404`` or ``410`` response deletes
the subscription; any other failure is logged and the subscription kept; a
``2xx`` response records ``last_ok_at``. Logs name a subscription by its id and
the push service's host only: never the full endpoint (its path is a bearer
capability), its keys, or VAPID key material. Transport errors are logged by
exception type only, since their messages can contain the endpoint URL.

The HTTP layer is injectable: pass ``sender=`` any callable taking a
:class:`PushRequest` and returning the HTTP status (raising on a transport
failure). The default, :data:`DEFAULT_SENDER`, is a :class:`PywebpushSender`,
which really calls :func:`pywebpush.webpush`; give it a ``requests.Session`` to
reuse connections (tests give it a fake session that records requests).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final
from urllib.parse import urlsplit

import requests
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from .config import Config
from .db import (
    PushSubscription,
    get_push_subscription,
    list_push_subscriptions,
    mark_push_subscription_ok,
    remove_push_subscription,
)
from .models import Visit
from .vapid import VapidKeys

__all__ = [
    "DEFAULT_SENDER",
    "GONE_STATUSES",
    "MAX_PAYLOAD_BYTES",
    "MAX_PLATES_SHOWN",
    "PUSH_TTL_SECONDS",
    "PUSH_URGENCY",
    "PushOutcome",
    "PushRequest",
    "PushSender",
    "PywebpushSender",
    "SendResult",
    "SubscriptionNotFoundError",
    "SubscriptionResult",
    "encode_payload",
    "format_duration",
    "format_test_payload",
    "format_visit_payload",
    "send_test_notification",
    "send_visit_notification",
]

logger = logging.getLogger(__name__)

PUSH_TTL_SECONDS: Final = 86400  # 24 hours
PUSH_URGENCY: Final = "normal"
# "Under 3 KB" (spec C8): the encoded JSON is at most this many bytes. The push
# services' own limit (4096 bytes of ciphertext) leaves room for encryption.
MAX_PAYLOAD_BYTES: Final = 3000
MAX_PLATES_SHOWN: Final = 3  # more plates are summarized as "+N more"
GONE_STATUSES: Final = frozenset({404, 410})
SEND_TIMEOUT_SECONDS: Final = 10.0

_SEPARATOR = " · "
_ELLIPSIS = "…"


# -- payloads ------------------------------------------------------------------------


def _clock(dt: datetime) -> str:
    """``2:14 PM`` (12-hour clock, no leading zero)."""
    return f"{dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def format_duration(visit: Visit, max_visit_minutes: float) -> str | None:
    """The visit's length for the notification body.

    - capped visit: ``"15+ min"`` (``max_visit_minutes``, without a needless ``.0``);
    - under 60 seconds: ``"< 1 min"``;
    - otherwise whole minutes, rounded to the nearest (half up): ``"4 min"``;
    - ``None`` when the visit has no ``end``.
    """
    if visit.capped:
        return f"{max_visit_minutes:g}+ min"
    if visit.end is None:
        return None
    seconds = max(0.0, (visit.end - visit.start).total_seconds())
    if seconds < 60:
        return "< 1 min"
    return f"{math.floor(seconds / 60 + 0.5)} min"


def _camera_names(visit: Visit, config: Config) -> list[str]:
    """Display names of the cameras that saw something, in grid order.

    A camera key that is not configured (any more) is shown by its key, after
    the configured ones.
    """
    seen = {d.camera_key for d in visit.detections}
    names = [cam.name for cam in config.cameras_by_order if cam.key in seen]
    configured = {cam.key for cam in config.cameras}
    names.extend(sorted(seen - configured))
    return names


def _plates_text(visit: Visit) -> str | None:
    """``Plate ABC123`` / ``Plates ABC123, XYZ789`` / ``Plates A, B, C +2 more``."""
    plates: list[str] = []
    for read in visit.plates:
        if read.plate and read.plate not in plates:
            plates.append(read.plate)
    if not plates:
        return None
    shown = ", ".join(plates[:MAX_PLATES_SHOWN])
    extra = len(plates) - MAX_PLATES_SHOWN
    more = f" +{extra} more" if extra > 0 else ""
    return f"{'Plate' if len(plates) == 1 else 'Plates'} {shown}{more}"


def encode_payload(payload: dict[str, str]) -> str:
    """The payload as sent: compact JSON, non-ASCII kept as UTF-8."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _payload_size(payload: dict[str, str]) -> int:
    return len(encode_payload(payload).encode("utf-8"))


def _fit(payload: dict[str, str]) -> dict[str, str]:
    """Shorten ``body`` (ending it with ``…``) until the payload fits."""
    if _payload_size(payload) <= MAX_PAYLOAD_BYTES:
        return payload
    body = payload["body"]

    def with_body(n: int) -> dict[str, str]:
        return {**payload, "body": body[:n].rstrip() + _ELLIPSIS}

    low, high = 0, len(body)  # the longest prefix that fits, by binary search
    while low < high:
        mid = (low + high + 1) // 2
        if _payload_size(with_body(mid)) <= MAX_PAYLOAD_BYTES:
            low = mid
        else:
            high = mid - 1
    fitted = with_body(low)
    if _payload_size(fitted) > MAX_PAYLOAD_BYTES:
        raise ValueError("notification payload is too large even with an empty body")
    return fitted


def format_visit_payload(visit: Visit, config: Config) -> dict[str, str]:
    """The notification for a finished visit (spec C8).

    ``{"title": "Visit at 2:14 PM", "body": "Gate, Driveway · 4 min · Plate ABC123",
    "url": "/visits/<id>", "image": "/media/<id>/poster.jpg", "tag": "<id>"}``

    The title uses the visit's start in ``render.timezone``, prefixed with
    ``Replay: `` for a replayed visit (C12). The body joins the
    cameras that saw something (display names, grid order), the duration (see
    :func:`format_duration`) and the distinct plates (at most
    :data:`MAX_PLATES_SHOWN`, then ``+N more``) with `` · ``, leaving out a part
    that is empty. URLs are relative to the site. If the encoded payload would
    exceed :data:`MAX_PAYLOAD_BYTES`, the body is cut and ends with ``…``.
    """
    parts = [
        ", ".join(_camera_names(visit, config)),
        format_duration(visit, config.visits.max_visit_minutes),
        _plates_text(visit),
    ]
    local_start = visit.start.astimezone(config.render.tz)
    payload = {
        "title": ("Replay: " if visit.replayed else "") + f"Visit at {_clock(local_start)}",
        "body": _SEPARATOR.join(p for p in parts if p),
        "url": f"/visits/{visit.id}",
        "image": f"/media/{visit.id}/poster.jpg",
        "tag": visit.id,
    }
    return _fit(payload)


def format_test_payload() -> dict[str, str]:
    """The test notification (Settings page). Has no ``image``; opens ``/settings``."""
    return {
        "title": "Protect Visits",
        "body": "Test notification: notifications work on this device.",
        "url": "/settings",
        "tag": "protect-visits-test",
    }


# -- sending -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PushRequest:
    """One push message to one subscription. Secrets are left out of ``repr``."""

    endpoint: str = field(repr=False)
    p256dh: str = field(repr=False)
    auth: str = field(repr=False)
    data: str  # the encoded JSON payload (encrypted by the sender)
    vapid_keys: VapidKeys  # its repr leaves the private key out
    vapid_subject: str
    ttl: int = PUSH_TTL_SECONDS
    urgency: str = PUSH_URGENCY

    @property
    def subscription_info(self) -> dict[str, Any]:
        return {"endpoint": self.endpoint, "keys": {"p256dh": self.p256dh, "auth": self.auth}}


PushSender = Callable[[PushRequest], int]
"""Sends one request; returns the push service's HTTP status code.

Raises (any exception) when no response was received. Called in a worker
thread, so it may block.
"""


class PywebpushSender:
    """The real sender: encrypts with aes128gcm and signs with VAPID via ``pywebpush``.

    ``session`` (optional) is used for the HTTP POST; without it each send uses
    ``requests.post``. ``timeout`` is in seconds.
    """

    def __init__(
        self, session: requests.Session | None = None, *, timeout: float = SEND_TIMEOUT_SECONDS
    ) -> None:
        self.session = session
        self.timeout = timeout

    def __call__(self, request: PushRequest) -> int:
        vapid = Vapid.from_raw(request.vapid_keys.private_key.encode("ascii"))
        try:
            response = webpush(
                subscription_info=request.subscription_info,
                data=request.data,
                vapid_private_key=vapid,
                # A fresh dict per send: pywebpush fills in "aud" and "exp" in place.
                vapid_claims={"sub": request.vapid_subject},
                ttl=request.ttl,
                headers={"Urgency": request.urgency},
                timeout=self.timeout,
                requests_session=self.session,
            )
        except WebPushException as exc:
            status = exc.status_code if exc.response is not None else None
            if isinstance(status, int):
                return status
            raise
        return int(response.status_code)


DEFAULT_SENDER: Final[PushSender] = PywebpushSender()


class PushOutcome(StrEnum):
    SENT = "sent"  # 2xx; last_ok_at recorded
    REMOVED = "removed"  # 404 or 410; subscription deleted
    FAILED = "failed"  # anything else; subscription kept


@dataclass(frozen=True, slots=True)
class SubscriptionResult:
    subscription_id: int
    push_host: str  # host of the push service, never the full endpoint
    outcome: PushOutcome
    status: int | None  # HTTP status, None if no response
    error: str | None  # short reason for FAILED (status or exception type)


@dataclass(frozen=True, slots=True)
class SendResult:
    results: tuple[SubscriptionResult, ...] = ()

    @property
    def attempted(self) -> int:
        return len(self.results)

    def _count(self, outcome: PushOutcome) -> int:
        return sum(1 for r in self.results if r.outcome is outcome)

    @property
    def sent(self) -> int:
        return self._count(PushOutcome.SENT)

    @property
    def removed(self) -> int:
        return self._count(PushOutcome.REMOVED)

    @property
    def failed(self) -> int:
        return self._count(PushOutcome.FAILED)


class SubscriptionNotFoundError(LookupError):
    """No stored subscription has the given endpoint."""


def _host(endpoint: str) -> str:
    try:
        return urlsplit(endpoint).hostname or "?"
    except ValueError:
        return "?"


def _attempt(sender: PushSender, request: PushRequest) -> tuple[int | None, str | None]:
    """Run the sender in this (worker) thread: ``(status, None)`` or ``(None, error)``."""
    try:
        if urlsplit(request.endpoint).scheme != "https":
            return None, "endpoint is not https"
        return sender(request), None
    except Exception as exc:  # any failure of one subscription must not stop the others
        # Only the type: messages of transport errors can contain the endpoint URL.
        return None, type(exc).__name__


def _record(
    conn: sqlite3.Connection, sub: PushSubscription, status: int | None, error: str | None
) -> SubscriptionResult:
    host = _host(sub.endpoint)
    log_extra: dict[str, Any] = {
        "subscription_id": sub.id,
        "push_host": host,
        "status": status,
    }
    if status is not None and 200 <= status < 300:
        mark_push_subscription_ok(conn, sub.endpoint)
        logger.debug("push sent", extra=log_extra)
        return SubscriptionResult(sub.id, host, PushOutcome.SENT, status, None)
    if status in GONE_STATUSES:
        remove_push_subscription(conn, sub.endpoint)
        logger.info("push subscription gone, deleted", extra=log_extra)
        return SubscriptionResult(sub.id, host, PushOutcome.REMOVED, status, None)
    reason = error if status is None else f"HTTP {status}"
    logger.warning("push send failed, subscription kept", extra={**log_extra, "error": reason})
    return SubscriptionResult(sub.id, host, PushOutcome.FAILED, status, reason)


async def _deliver(
    conn: sqlite3.Connection,
    subscriptions: Sequence[PushSubscription],
    payload: dict[str, str],
    config: Config,
    keys: VapidKeys,
    sender: PushSender,
) -> SendResult:
    data = encode_payload(payload)
    requests_ = [
        PushRequest(
            endpoint=sub.endpoint,
            p256dh=sub.p256dh,
            auth=sub.auth,
            data=data,
            vapid_keys=keys,
            vapid_subject=config.push.vapid_subject,
        )
        for sub in subscriptions
    ]
    attempts = await asyncio.gather(*(asyncio.to_thread(_attempt, sender, r) for r in requests_))
    # Database writes stay on the caller's thread.
    return SendResult(
        tuple(
            _record(conn, sub, status, error)
            for sub, (status, error) in zip(subscriptions, attempts, strict=True)
        )
    )


async def send_visit_notification(
    conn: sqlite3.Connection,
    visit: Visit,
    config: Config,
    keys: VapidKeys,
    *,
    sender: PushSender = DEFAULT_SENDER,
) -> SendResult:
    """Send the visit's notification to every stored subscription (async).

    ``keys`` come from :func:`protect_visits.vapid.resolve_vapid_keys`. Never
    raises for a failed send; the result says what happened per subscription.
    With no subscriptions, nothing is sent and the result is empty.
    """
    payload = format_visit_payload(visit, config)
    subscriptions = list_push_subscriptions(conn)
    result = await _deliver(conn, subscriptions, payload, config, keys, sender)
    logger.info(
        "visit notification sent",
        extra={
            "visit_id": visit.id,
            "subscriptions": result.attempted,
            "sent": result.sent,
            "removed": result.removed,
            "failed": result.failed,
        },
    )
    return result


async def send_test_notification(
    conn: sqlite3.Connection,
    endpoint: str,
    config: Config,
    keys: VapidKeys,
    *,
    sender: PushSender = DEFAULT_SENDER,
) -> SubscriptionResult:
    """Send :func:`format_test_payload` to the subscription with ``endpoint`` (async).

    Raises :class:`SubscriptionNotFoundError` if no such subscription is stored.
    Same rules as :func:`send_visit_notification` (a ``404``/``410`` deletes it).
    """
    sub = get_push_subscription(conn, endpoint)
    if sub is None:
        raise SubscriptionNotFoundError("no push subscription with that endpoint")
    result = await _deliver(conn, [sub], format_test_payload(), config, keys, sender)
    return result.results[0]
