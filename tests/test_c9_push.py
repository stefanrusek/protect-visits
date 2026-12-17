"""C9: push subscription endpoints, VAPID public key and the test notification."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from protect_visits import db
from protect_visits.config import Config
from protect_visits.vapid import VAPID_KEYS_FILENAME, b64url_encode, generate_vapid_keys
from protect_visits.web.api import MAX_PUSH_BODY_BYTES
from test_c9_support import (
    VAPID_KEYS,
    RecordingSender,
    build_client,
    catalog,
    open_config,
)

P256DH = generate_vapid_keys().public_key  # a valid uncompressed P-256 point, base64url
AUTH = b64url_encode(b"0123456789abcdef")
ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc123"


def subscription(
    endpoint: str = ENDPOINT, p256dh: str = P256DH, auth: str = AUTH
) -> dict[str, object]:
    return {"endpoint": endpoint, "expirationTime": None, "keys": {"p256dh": p256dh, "auth": auth}}


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return open_config(tmp_path)


@pytest.fixture
def sender() -> RecordingSender:
    return RecordingSender()


@pytest.fixture
def client(config: Config, sender: RecordingSender) -> TestClient:
    _, c = build_client(config, sender=sender)
    return c


def test_vapid_public_key(client: TestClient) -> None:
    response = client.get("/api/push/vapid-public-key")
    assert response.status_code == 200
    assert response.json() == {"public_key": VAPID_KEYS.public_key}


def test_vapid_keys_are_resolved_from_the_state_dir_once(config: Config) -> None:
    _, client = build_client(config, vapid_keys=None)
    keys_file = config.paths.state_db.parent / VAPID_KEYS_FILENAME
    stored = json.loads(keys_file.read_text())
    keys_file.unlink()  # resolved at startup, not per request
    assert client.get("/api/push/vapid-public-key").json() == {"public_key": stored["public_key"]}
    assert not keys_file.exists()


def test_subscribe_and_unsubscribe(client: TestClient, config: Config) -> None:
    response = client.post(
        "/api/push/subscriptions", json=subscription(), headers={"User-Agent": "Pixel Chrome"}
    )
    assert response.status_code == 201
    assert response.json() == {"subscribed": True}
    with catalog(config) as conn:
        sub = db.get_push_subscription(conn, ENDPOINT)
    assert sub is not None
    assert (sub.p256dh, sub.auth, sub.user_agent) == (P256DH, AUTH, "Pixel Chrome")
    # Re-subscribing the same endpoint updates it.
    new_auth = b64url_encode(b"fedcba9876543210")
    assert (
        client.post("/api/push/subscriptions", json=subscription(auth=new_auth)).status_code == 201
    )
    with catalog(config) as conn:
        subs = db.list_push_subscriptions(conn)
    assert [s.auth for s in subs] == [new_auth]

    removed = client.request("DELETE", "/api/push/subscriptions", json={"endpoint": ENDPOINT})
    assert removed.status_code == 200
    assert removed.json() == {"removed": True}
    again = client.request("DELETE", "/api/push/subscriptions", json={"endpoint": ENDPOINT})
    assert again.json() == {"removed": False}
    with catalog(config) as conn:
        assert db.list_push_subscriptions(conn) == []


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(subscription(endpoint="http://fcm.googleapis.com/x"), id="http"),
        pytest.param(subscription(endpoint="https://192.168.1.4/x"), id="ip-literal"),
        pytest.param(subscription(endpoint="https://[::1]/x"), id="ipv6-literal"),
        pytest.param(subscription(endpoint="https://localhost/x"), id="localhost"),
        pytest.param(subscription(endpoint="https://intranet/x"), id="single-label"),
        pytest.param(subscription(endpoint="https://u:p@fcm.googleapis.com/x"), id="userinfo"),
        pytest.param(subscription(endpoint="https://fcm.googleapis.com/a b"), id="space"),
        pytest.param(subscription(endpoint="https://"), id="no-host"),
        pytest.param(subscription(endpoint=""), id="empty"),
        pytest.param(
            subscription(endpoint="https://fcm.googleapis.com/" + "a" * 2100), id="too-long"
        ),
        pytest.param(subscription(p256dh="not base64!"), id="p256dh-charset"),
        pytest.param(subscription(p256dh=b64url_encode(b"\x04" + b"x" * 30)), id="p256dh-len"),
        pytest.param(subscription(p256dh=b64url_encode(b"\x02" + b"x" * 64)), id="p256dh-point"),
        pytest.param(subscription(p256dh="YWJj+/=="), id="p256dh-std-base64"),
        pytest.param(subscription(auth=b64url_encode(b"short")), id="auth-len"),
        pytest.param({"endpoint": ENDPOINT}, id="no-keys"),
        pytest.param({"endpoint": ENDPOINT, "keys": {"p256dh": P256DH}}, id="no-auth"),
        pytest.param({"endpoint": 5, "keys": {"p256dh": P256DH, "auth": AUTH}}, id="endpoint-type"),
        pytest.param([ENDPOINT], id="not-an-object"),
    ],
)
def test_invalid_subscriptions_are_400(client: TestClient, config: Config, body: object) -> None:
    response = client.post("/api/push/subscriptions", json=body)
    assert response.status_code == 400, response.text
    with catalog(config) as conn:
        assert db.list_push_subscriptions(conn) == []


def test_bad_bodies(client: TestClient) -> None:
    not_json = client.post(
        "/api/push/subscriptions", content=b"{nope", headers={"Content-Type": "application/json"}
    )
    assert not_json.status_code == 400
    big = json.dumps(subscription() | {"pad": "x" * MAX_PUSH_BODY_BYTES}).encode()
    too_big = client.post(
        "/api/push/subscriptions", content=big, headers={"Content-Type": "application/json"}
    )
    assert too_big.status_code == 413
    assert client.request("DELETE", "/api/push/subscriptions", json={}).status_code == 400
    assert client.post("/api/push/test", json={"endpoint": 1}).status_code == 400


def test_push_test_sends_to_the_calling_subscription(
    client: TestClient, config: Config, sender: RecordingSender
) -> None:
    other = "https://updates.push.services.mozilla.com/wpush/v2/other"
    client.post("/api/push/subscriptions", json=subscription())
    client.post("/api/push/subscriptions", json=subscription(endpoint=other))
    response = client.post("/api/push/test", json={"endpoint": ENDPOINT})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "outcome": "sent", "status": 201, "error": None}
    assert [r.endpoint for r in sender.requests] == [ENDPOINT]
    request = sender.requests[0]
    assert request.vapid_keys == VAPID_KEYS
    assert request.vapid_subject == config.push.vapid_subject
    assert json.loads(request.data)["title"]
    with catalog(config) as conn:
        sub = db.get_push_subscription(conn, ENDPOINT)
    assert sub is not None and sub.last_ok_at is not None


def test_push_test_gone_subscription_is_removed(
    client: TestClient, config: Config, sender: RecordingSender
) -> None:
    client.post("/api/push/subscriptions", json=subscription())
    sender.status = 410
    body = client.post("/api/push/test", json={"endpoint": ENDPOINT}).json()
    assert body == {"ok": False, "outcome": "removed", "status": 410, "error": None}
    with catalog(config) as conn:
        assert db.get_push_subscription(conn, ENDPOINT) is None


def test_push_test_failure_is_reported(client: TestClient, sender: RecordingSender) -> None:
    client.post("/api/push/subscriptions", json=subscription())
    sender.status = 500
    body = client.post("/api/push/test", json={"endpoint": ENDPOINT}).json()
    assert body == {"ok": False, "outcome": "failed", "status": 500, "error": "HTTP 500"}


def test_push_test_unknown_subscription_is_404(client: TestClient) -> None:
    response = client.post("/api/push/test", json={"endpoint": ENDPOINT})
    assert response.status_code == 404
    assert response.json() == {"detail": "subscription not found"}
