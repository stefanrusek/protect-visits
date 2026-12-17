"""C8: Web Push sender (payload formatting, delivery rules, real pywebpush requests).

No test reaches a real push service: the real sender is given a ``requests``
session whose ``send`` records the prepared request and answers it, and an
autouse fixture makes the HTTP adapter itself refuse to open connections.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import http_ece  # type: ignore[import-untyped]
import jwt
import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from c0_samples import BASE, make_config, make_visit
from protect_visits import db
from protect_visits.config import CameraConfig, Config, VisitsConfig
from protect_visits.models import Detection, PlateRead, Visit, VisitState
from protect_visits.push import (
    MAX_PAYLOAD_BYTES,
    PUSH_TTL_SECONDS,
    PushOutcome,
    PushRequest,
    PywebpushSender,
    SubscriptionNotFoundError,
    encode_payload,
    format_test_payload,
    format_visit_payload,
    send_test_notification,
    send_visit_notification,
)
from protect_visits.vapid import VapidKeys, b64url_decode, b64url_encode, generate_vapid_keys

# -- fixtures and helpers ------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> requests.Response:
        raise AssertionError("a test tried to open a real HTTP connection")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", refuse)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = db.open_db(tmp_path / "pv.sqlite")  # check_same_thread=True
    yield connection
    connection.close()


@pytest.fixture
def keys() -> VapidKeys:
    return generate_vapid_keys()


@pytest.fixture
def config() -> Config:
    return make_config()


@dataclass
class Browser:
    """A subscribing browser: its push endpoint and its ECDH receiving keys."""

    endpoint: str
    private_key: ec.EllipticCurvePrivateKey
    auth_secret: bytes

    @property
    def p256dh(self) -> str:
        raw = self.private_key.public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint
        )
        return b64url_encode(raw)

    @property
    def auth(self) -> str:
        return b64url_encode(self.auth_secret)

    def subscribe(self, conn: sqlite3.Connection) -> db.PushSubscription:
        return db.add_push_subscription(conn, self.endpoint, self.p256dh, self.auth, "test UA")

    def decrypt(self, body: bytes) -> Any:
        plain = http_ece.decrypt(
            body, private_key=self.private_key, auth_secret=self.auth_secret, version="aes128gcm"
        )
        return json.loads(plain.decode("utf-8"))


def make_browser(endpoint: str) -> Browser:
    return Browser(endpoint, ec.generate_private_key(ec.SECP256R1()), os.urandom(16))


class RecordingSession(requests.Session):
    """Answers every prepared request itself with the status set for its URL."""

    def __init__(self, statuses: dict[str, int] | None = None, default: int = 201) -> None:
        super().__init__()
        self.statuses = statuses or {}
        self.default = default
        self.sent: list[requests.PreparedRequest] = []
        self.threads: set[int] = set()
        self._lock = threading.Lock()

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        with self._lock:
            self.sent.append(request)
            self.threads.add(threading.get_ident())
        response = requests.Response()
        response.status_code = self.statuses.get(str(request.url), self.default)
        response.reason = "test"
        response._content = b""
        response.url = str(request.url)
        response.request = request
        return response

    def requests_to(self, endpoint: str) -> list[requests.PreparedRequest]:
        return [r for r in self.sent if r.url == endpoint]


def body_bytes(request: requests.PreparedRequest) -> bytes:
    body = request.body
    assert isinstance(body, bytes)
    return body


def origin(endpoint: str) -> str:
    parts = urlsplit(endpoint)
    return f"{parts.scheme}://{parts.netloc}"


def assert_valid_vapid(
    request: requests.PreparedRequest, keys: VapidKeys, subject: str, endpoint: str
) -> None:
    """RFC 8292: ``Authorization: vapid t=<ES256 JWT>, k=<public key>``."""
    header = request.headers["Authorization"]
    assert isinstance(header, str)
    scheme, _, params_text = header.partition(" ")
    assert scheme == "vapid"
    params: dict[str, str] = {}
    for part in params_text.split(","):
        name, _, value = part.strip().partition("=")
        params[name] = value
    assert set(params) == {"t", "k"}
    assert params["k"] == keys.public_key
    public = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), b64url_decode(keys.public_key)
    )
    assert jwt.get_unverified_header(params["t"])["alg"] == "ES256"
    claims = jwt.decode(params["t"], public, algorithms=["ES256"], audience=origin(endpoint))
    assert claims["aud"] == origin(endpoint)
    assert claims["sub"] == subject
    now = time.time()
    assert now < claims["exp"] <= now + 24 * 3600  # RFC 8292: at most 24 hours ahead


def visit_with(
    camera_keys: list[str],
    *,
    seconds: float = 218,
    plates: list[str] | None = None,
    capped: bool = False,
    start: datetime = BASE,
    end: bool = True,
) -> Visit:
    detections = [
        Detection(
            event_id=f"ev-{i}",
            camera_key=key,
            types=["vehicle"],
            start=start + timedelta(seconds=i),
            end=start + timedelta(seconds=i + 5),
        )
        for i, key in enumerate(camera_keys)
    ]
    reads = [
        PlateRead(
            plate=plate,
            raw=plate.lower(),
            camera_key=camera_keys[0],
            event_id="ev-0",
            at=None,
            confidence=None,
            matched_name=None,
            direction_hint="unknown",
        )
        for plate in plates or []
    ]
    return Visit(
        id="01KCQ3ZR8VXW4H6D2BTN5MJ7EP",
        state=VisitState.READY,
        opened_at=start,
        closed_at=start + timedelta(seconds=seconds + 30),
        start=start,
        end=start + timedelta(seconds=seconds) if end else None,
        capped=capped,
        detections=detections,
        plates=reads,
        error=None,
    )


# -- acceptance 3: payload formatting ---------------------------------------------------


def test_payload_one_camera_no_plates(config: Config) -> None:
    visit = visit_with(["porch"], seconds=95)
    # BASE is 14:02:03 UTC on 2026-12-17, which is 9:02 AM in New York.
    assert format_visit_payload(visit, config) == {
        "title": "Visit at 9:02 AM",
        "body": "Porch · 2 min",
        "url": f"/visits/{visit.id}",
        "image": f"/media/{visit.id}/poster.jpg",
        "tag": visit.id,
    }


def test_payload_five_cameras_in_grid_order_with_one_plate(config: Config) -> None:
    visit = visit_with(["porch", "garage", "gate", "circle", "driveway"], plates=["ABC123"])
    payload = format_visit_payload(visit, config)
    assert payload["body"] == "Gate, Driveway, Circle, Porch, Garage · 4 min · Plate ABC123"


def test_payload_several_plates_distinct_in_order(config: Config) -> None:
    visit = visit_with(["gate", "driveway"], plates=["ABC123", "XYZ789", "ABC123"])
    payload = format_visit_payload(visit, config)
    assert payload["body"] == "Gate, Driveway · 4 min · Plates ABC123, XYZ789"


def test_payload_many_plates_are_capped(config: Config) -> None:
    visit = visit_with(["gate"], plates=["AAA111", "BBB222", "CCC333", "DDD444", "EEE555"])
    body = format_visit_payload(visit, config)["body"]
    assert body.endswith("Plates AAA111, BBB222, CCC333 +2 more")


def test_payload_capped_visit_uses_max_visit_minutes(config: Config) -> None:
    visit = visit_with(["gate", "driveway"], seconds=15 * 60, capped=True)
    assert format_visit_payload(visit, config)["body"] == "Gate, Driveway · 15+ min"
    custom = make_config(PV_VISIT_MAX_MINUTES="7.5")
    assert format_visit_payload(visit, custom)["body"] == "Gate, Driveway · 7.5+ min"


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "< 1 min"),
        (59.9, "< 1 min"),
        (60, "1 min"),
        (89, "1 min"),
        (90, "2 min"),
        (218, "4 min"),
    ],
)
def test_payload_duration_rounding(config: Config, seconds: float, text: str) -> None:
    body = format_visit_payload(visit_with(["gate"], seconds=seconds), config)["body"]
    assert body == f"Gate · {text}"


def test_payload_without_end_leaves_duration_out(config: Config) -> None:
    visit = visit_with(["gate"], end=False, plates=["ABC123"])
    assert format_visit_payload(visit, config)["body"] == "Gate · Plate ABC123"


@pytest.mark.parametrize(
    ("utc", "title"),
    [
        (datetime(2026, 12, 17, 19, 14, tzinfo=UTC), "Visit at 2:14 PM"),
        (datetime(2026, 12, 17, 5, 5, tzinfo=UTC), "Visit at 12:05 AM"),
        (datetime(2026, 12, 17, 17, 0, tzinfo=UTC), "Visit at 12:00 PM"),
        (datetime(2026, 7, 1, 15, 30, tzinfo=UTC), "Visit at 11:30 AM"),  # EDT, UTC-4
    ],
)
def test_payload_title_uses_local_12_hour_time(config: Config, utc: datetime, title: str) -> None:
    assert format_visit_payload(visit_with(["gate"], start=utc), config)["title"] == title


def test_payload_title_follows_configured_time_zone() -> None:
    cfg = make_config()
    cfg = cfg.model_copy(
        update={"render": cfg.render.model_copy(update={"timezone": "Europe/Berlin"})}
    )
    visit = visit_with(["gate"], start=datetime(2026, 12, 17, 19, 14, tzinfo=UTC))
    assert format_visit_payload(visit, cfg)["title"] == "Visit at 8:14 PM"


def test_payload_unconfigured_camera_is_shown_by_key_last(config: Config) -> None:
    visit = visit_with(["side-yard", "gate"])
    assert format_visit_payload(visit, config)["body"].startswith("Gate, side-yard · ")


def test_sample_visit_payload(config: Config) -> None:
    visit = make_visit()
    payload = format_visit_payload(visit, config)
    assert payload["body"] == "Gate, Driveway, Porch · 4 min · Plates ABC123, XYZ789"
    assert payload["tag"] == visit.id


def test_payload_is_truncated_to_fit(config: Config) -> None:
    long_names = [
        CameraConfig(key=f"cam{i}", name=f"Camera {i} " + "é" * 200, protect_name=f"P{i}", order=i)
        for i in range(1, 11)
    ]
    cfg = config.model_copy(update={"cameras": long_names})
    visit = visit_with([c.key for c in long_names], plates=["ABC123"])
    payload = format_visit_payload(visit, cfg)
    size = len(encode_payload(payload).encode("utf-8"))
    assert size <= MAX_PAYLOAD_BYTES < 3 * 1024
    assert size > MAX_PAYLOAD_BYTES - 8  # cut no more than needed
    assert payload["body"].startswith("Camera 1 ")
    assert payload["body"].endswith("…")
    assert payload["title"] == "Visit at 9:02 AM"
    assert payload["url"] == f"/visits/{visit.id}"


def test_normal_payloads_are_small(config: Config) -> None:
    visit = visit_with(["gate", "driveway", "circle", "porch", "garage"], plates=["ABC123"])
    assert len(encode_payload(format_visit_payload(visit, config)).encode()) < 400


def test_capped_flag_wins_over_measured_duration() -> None:
    cfg = make_config().model_copy(update={"visits": VisitsConfig(max_visit_minutes=20)})
    visit = visit_with(["gate"], seconds=30, capped=True)
    assert format_visit_payload(visit, cfg)["body"] == "Gate · 20+ min"


# -- acceptance 1: every subscription gets one valid VAPID request ----------------------


async def test_every_subscription_gets_one_valid_request(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config
) -> None:
    browsers = [
        make_browser("https://fcm.googleapis.com/fcm/send/abc:def-1"),
        make_browser("https://fcm.googleapis.com/fcm/send/abc:def-2"),
        make_browser("https://updates.push.services.mozilla.com/wpush/v2/gAAAA-3"),
        make_browser("https://web.push.apple.com:443/QK-4"),
    ]
    for b in browsers:
        b.subscribe(conn)
    session = RecordingSession()
    visit = make_visit()

    result = await send_visit_notification(
        conn, visit, config, keys, sender=PywebpushSender(session)
    )

    assert (result.attempted, result.sent, result.removed, result.failed) == (4, 4, 0, 0)
    assert len(session.sent) == 4
    expected = format_visit_payload(visit, config)
    for b in browsers:
        (request,) = session.requests_to(b.endpoint)
        assert request.method == "POST"
        assert_valid_vapid(request, keys, config.push.vapid_subject, b.endpoint)
        assert request.headers["TTL"] == str(PUSH_TTL_SECONDS) == "86400"
        assert request.headers["Urgency"] == "normal"
        assert request.headers["Content-Encoding"] == "aes128gcm"
        assert b.decrypt(body_bytes(request)) == expected
        sub = db.get_push_subscription(conn, b.endpoint)
        assert sub is not None and sub.last_ok_at is not None
    assert {r.outcome for r in result.results} == {PushOutcome.SENT}
    assert {r.push_host for r in result.results} == {
        "fcm.googleapis.com",
        "updates.push.services.mozilla.com",
        "web.push.apple.com",
    }
    # Sending ran off the event loop's thread; the DB was used on this one.
    assert threading.get_ident() not in session.threads


async def test_default_sender_really_uses_pywebpush_and_requests(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = make_browser("https://push.example.test/sub/1")
    browser.subscribe(conn)
    recorder = RecordingSession()

    def send(self: requests.Session, request: requests.PreparedRequest, **kw: Any) -> Any:
        return recorder.send(request, **kw)

    monkeypatch.setattr(requests.Session, "send", send)
    result = await send_visit_notification(conn, make_visit(), config, keys)  # default sender
    assert result.sent == 1
    (request,) = recorder.sent
    assert_valid_vapid(request, keys, config.push.vapid_subject, browser.endpoint)
    assert browser.decrypt(body_bytes(request))["title"] == "Visit at 9:02 AM"


async def test_no_subscriptions_sends_nothing(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config
) -> None:
    calls: list[PushRequest] = []

    def sender(request: PushRequest) -> int:
        calls.append(request)
        return 201

    result = await send_visit_notification(conn, make_visit(), config, keys, sender=sender)
    assert result.attempted == 0 and calls == []


async def test_injected_sender_gets_request_fields(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config
) -> None:
    browser = make_browser("https://push.example.test/sub/1")
    browser.subscribe(conn)
    calls: list[PushRequest] = []

    def sender(request: PushRequest) -> int:
        calls.append(request)
        return 200

    visit = make_visit()
    await send_visit_notification(conn, visit, config, keys, sender=sender)
    (request,) = calls
    assert request.endpoint == browser.endpoint
    assert (request.p256dh, request.auth) == (browser.p256dh, browser.auth)
    assert request.ttl == 86400 and request.urgency == "normal"
    assert request.vapid_keys == keys
    assert request.vapid_subject == config.push.vapid_subject
    assert json.loads(request.data) == format_visit_payload(visit, config)
    shown = repr(request)
    for secret in (keys.private_key, browser.endpoint, browser.auth, browser.p256dh):
        assert secret not in shown


# -- acceptance 2: 404/410 delete, other errors keep and log ------------------------------


@pytest.mark.parametrize("status", [404, 410])
async def test_gone_subscription_is_deleted(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config, status: int
) -> None:
    gone = make_browser("https://push.example.test/sub/gone")
    kept = make_browser("https://push.example.test/sub/kept")
    gone.subscribe(conn)
    kept.subscribe(conn)
    session = RecordingSession({gone.endpoint: status})

    result = await send_visit_notification(
        conn, make_visit(), config, keys, sender=PywebpushSender(session)
    )

    assert (result.sent, result.removed, result.failed) == (1, 1, 0)
    assert db.get_push_subscription(conn, gone.endpoint) is None
    assert db.get_push_subscription(conn, kept.endpoint) is not None
    (removed,) = [r for r in result.results if r.outcome is PushOutcome.REMOVED]
    assert removed.status == status


async def test_server_error_keeps_subscription_and_logs(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    browser = make_browser("https://push.example.test/sub/secret-token-123")
    sub = browser.subscribe(conn)
    session = RecordingSession({browser.endpoint: 500})
    caplog.set_level(logging.DEBUG, logger="protect_visits.push")

    result = await send_visit_notification(
        conn, make_visit(), config, keys, sender=PywebpushSender(session)
    )

    (outcome,) = result.results
    assert outcome.outcome is PushOutcome.FAILED
    assert (outcome.status, outcome.error) == (500, "HTTP 500")
    after = db.get_push_subscription(conn, browser.endpoint)
    assert after is not None and after.last_ok_at is None
    failures = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(failures) == 1
    record: Any = failures[0]
    assert record.subscription_id == sub.id
    assert record.push_host == "push.example.test"
    assert record.status == 500
    _assert_no_secrets(caplog, keys, browser)


async def test_transport_error_keeps_subscription_and_logs_type_only(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    browser = make_browser("https://push.example.test/sub/secret-token-456")
    browser.subscribe(conn)
    ok = make_browser("https://push.example.test/sub/ok")
    ok.subscribe(conn)

    class FailingSession(RecordingSession):
        def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
            if request.url == browser.endpoint:
                raise requests.ConnectionError(f"cannot connect to {request.url}")
            return super().send(request, **kwargs)

    caplog.set_level(logging.DEBUG, logger="protect_visits.push")
    result = await send_visit_notification(
        conn, make_visit(), config, keys, sender=PywebpushSender(FailingSession())
    )

    assert (result.sent, result.removed, result.failed) == (1, 0, 1)
    (failed,) = [r for r in result.results if r.outcome is PushOutcome.FAILED]
    assert (failed.status, failed.error) == (None, "ConnectionError")
    assert db.get_push_subscription(conn, browser.endpoint) is not None
    _assert_no_secrets(caplog, keys, browser)


async def test_sender_exception_of_any_kind_is_contained(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config
) -> None:
    make_browser("https://push.example.test/sub/1").subscribe(conn)

    def sender(request: PushRequest) -> int:
        raise RuntimeError("boom")

    result = await send_visit_notification(conn, make_visit(), config, keys, sender=sender)
    assert result.failed == 1 and result.results[0].error == "RuntimeError"


async def test_non_https_endpoint_is_not_sent(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config
) -> None:
    browser = make_browser("http://push.example.test/sub/1")
    browser.subscribe(conn)
    session = RecordingSession()
    result = await send_visit_notification(
        conn, make_visit(), config, keys, sender=PywebpushSender(session)
    )
    assert session.sent == []
    assert result.results[0].error == "endpoint is not https"
    assert db.get_push_subscription(conn, browser.endpoint) is not None


def _assert_no_secrets(caplog: pytest.LogCaptureFixture, keys: VapidKeys, browser: Browser) -> None:
    path = urlsplit(browser.endpoint).path
    for record in caplog.records:
        text = record.getMessage() + " " + json.dumps(vars(record), default=str)
        for secret in (keys.private_key, path, browser.auth, browser.p256dh):
            assert secret not in text


# -- test notification --------------------------------------------------------------------


async def test_test_notification_goes_to_that_subscription_only(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config
) -> None:
    mine = make_browser("https://push.example.test/sub/mine")
    other = make_browser("https://push.example.test/sub/other")
    mine.subscribe(conn)
    other.subscribe(conn)
    session = RecordingSession()

    result = await send_test_notification(
        conn, mine.endpoint, config, keys, sender=PywebpushSender(session)
    )

    assert result.outcome is PushOutcome.SENT
    (request,) = session.sent
    assert request.url == mine.endpoint
    assert_valid_vapid(request, keys, config.push.vapid_subject, mine.endpoint)
    assert mine.decrypt(body_bytes(request)) == format_test_payload()


async def test_test_notification_unknown_endpoint(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config
) -> None:
    with pytest.raises(SubscriptionNotFoundError):
        await send_test_notification(conn, "https://push.example.test/nope", config, keys)


async def test_test_notification_to_gone_subscription_deletes_it(
    conn: sqlite3.Connection, keys: VapidKeys, config: Config
) -> None:
    browser = make_browser("https://push.example.test/sub/1")
    browser.subscribe(conn)
    session = RecordingSession(default=410)
    result = await send_test_notification(
        conn, browser.endpoint, config, keys, sender=PywebpushSender(session)
    )
    assert result.outcome is PushOutcome.REMOVED
    assert db.get_push_subscription(conn, browser.endpoint) is None


def test_test_payload_shape() -> None:
    payload = format_test_payload()
    assert set(payload) == {"title", "body", "url", "tag"}
    assert payload["url"] == "/settings"
