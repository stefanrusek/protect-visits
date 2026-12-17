"""C12b acceptance 1: ``POST /api/replay`` (and ``GET /api/replay``) with a stub worker.

The web app reaches the worker through an injected ``httpx.MockTransport``
(``create_app(worker_transport=...)``). Checked: a dry run and a real run relay
the worker's answer; every bad input is ``400`` before any call; the worker's
``409``, ``400`` and ``502`` come back with its message; an unreachable or
timed-out worker is ``502``; the forwarded URL carries the webhook secret while
neither the responses nor the logs do.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from protect_visits.config import Config
from protect_visits.replay import BUSY_DETAIL
from test_c9_support import build_client, open_config, web_config

SECRET = "test-webhook-secret-0123456789abcdefghij"


class StubWorker:
    """Answers like the worker's ``POST /admin/replay/<secret>``; records each request."""

    def __init__(
        self,
        status: int = 200,
        body: Any = None,
        error: Callable[[httpx.Request], Exception] | None = None,
    ) -> None:
        self.status = status
        self.body = body
        self.error = error
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error(request)
        if isinstance(self.body, str):
            return httpx.Response(self.status, text=self.body)
        return httpx.Response(self.status, json=self.body if self.body is not None else {})


def worker_answer(*, dry_run: bool = False, skipped: int = 1) -> dict[str, Any]:
    return {
        "dry_run": dry_run,
        "fed": 0 if dry_run else 2,
        "skipped": skipped,
        "timezone": "America/New_York",
        "detections": [
            {
                "camera_key": "gate",
                "start": "2026-12-16T19:05:00.000000Z",
                "local_start": "2026-12-16 14:05:00",
                "types": ["vehicle"],
                "event_id": "ev-1",
            },
            {
                "camera_key": "driveway",
                "start": "2026-12-16T19:05:06.000000Z",
                "local_start": "2026-12-16 14:05:06",
                "types": ["vehicle", "licensePlate"],
                "event_id": "ev-2",
            },
        ],
    }


@pytest.fixture
def config(tmp_path: Path) -> Config:
    cfg = open_config(tmp_path)
    assert cfg.webhook.secret == SECRET
    return cfg


@pytest.fixture
def make_client(config: Config) -> Iterator[Callable[[StubWorker], TestClient]]:
    clients: list[TestClient] = []

    def make(worker: StubWorker) -> TestClient:
        _, client = build_client(config, worker_transport=httpx.MockTransport(worker.handler))
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


WINDOW = {"from": "2026-12-16T14:05", "to": "2026-12-16T14:20:30"}


# -- the form's data ---------------------------------------------------------------------


def test_get_lists_cameras_timezone_and_limit(
    make_client: Callable[[StubWorker], TestClient],
) -> None:
    worker = StubWorker()
    response = make_client(worker).get("/api/replay")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "timezone": "America/New_York",
        "max_hours": 6,
        "cameras": [
            {"key": "gate", "name": "Gate"},
            {"key": "driveway", "name": "Driveway"},
            {"key": "circle", "name": "Circle"},
            {"key": "porch", "name": "Porch"},
            {"key": "garage", "name": "Garage"},
        ],
    }
    assert SECRET not in response.text
    assert worker.requests == []


# -- relaying the worker's answer --------------------------------------------------------


def test_dry_run_is_forwarded_in_utc_and_the_answer_relayed(
    make_client: Callable[[StubWorker], TestClient],
) -> None:
    answer = worker_answer(dry_run=True)
    worker = StubWorker(body=answer)
    response = make_client(worker).post(
        "/api/replay", json={**WINDOW, "cameras": ["gate", "driveway", "gate"], "dry_run": True}
    )
    assert response.status_code == 200
    assert response.json() == {
        **answer,
        "window": {"from": "2026-12-16T19:05:00.000000Z", "to": "2026-12-16T19:20:30.000000Z"},
    }
    [request] = worker.requests
    assert request.method == "POST"
    assert str(request.url) == f"http://worker:8080/admin/replay/{SECRET}"
    assert json.loads(request.content) == {
        "from": "2026-12-16T19:05:00.000000Z",
        "to": "2026-12-16T19:20:30.000000Z",
        "cameras": ["gate", "driveway"],
        "dry_run": True,
    }
    assert SECRET not in response.text


def test_real_run_for_every_camera(make_client: Callable[[StubWorker], TestClient]) -> None:
    answer = worker_answer()
    worker = StubWorker(body=answer)
    response = make_client(worker).post(
        "/api/replay",
        json={"from": "2026-07-04T09:00:15", "to": "2026-07-04 10:00", "cameras": None},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["fed"] == 2 and body["detections"] == answer["detections"]
    # Summer time in New York is UTC-4.
    assert body["window"] == {
        "from": "2026-07-04T13:00:15.000000Z",
        "to": "2026-07-04T14:00:00.000000Z",
    }
    sent = json.loads(worker.requests[0].content)
    assert sent["cameras"] is None and sent["dry_run"] is False


def test_six_hours_exactly_is_allowed(make_client: Callable[[StubWorker], TestClient]) -> None:
    worker = StubWorker(body=worker_answer())
    response = make_client(worker).post(
        "/api/replay", json={"from": "2026-12-16T08:00", "to": "2026-12-16T14:00"}
    )
    assert response.status_code == 200
    assert len(worker.requests) == 1


def test_worker_url_setting_is_used(tmp_path: Path) -> None:
    config = web_config(
        tmp_path, PV_CF_ACCESS_ENFORCE="false", PV_WORKER_URL="https://pv-worker.internal:9443/"
    )
    worker = StubWorker(body=worker_answer())
    _, client = build_client(config, worker_transport=httpx.MockTransport(worker.handler))
    with client:
        assert client.post("/api/replay", json=WINDOW).status_code == 200
    assert str(worker.requests[0].url) == f"https://pv-worker.internal:9443/admin/replay/{SECRET}"


# -- bad input: 400 before any call ------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"from": "2026-12-16T14:05", "to": "2026-12-16T14:05"}, "To must be after From"),
        ({"from": "2026-12-16T14:05", "to": "2026-12-16T13:00"}, "To must be after From"),
        ({"from": "2026-12-16T08:00", "to": "2026-12-16T14:01"}, "longer than 6 hours"),
        ({"from": "yesterday", "to": "2026-12-16T14:05"}, "From: 'yesterday' is not a time"),
        ({"from": "2026-12-16T14:05", "to": "soon"}, "To: 'soon' is not a time"),
        ({"from": "2026-12-16T14:05"}, "'to' must be a local time"),
        ({"to": "2026-12-16T14:05"}, "'from' must be a local time"),
        ({"from": 1, "to": "2026-12-16T14:05"}, "'from' must be a local time"),
        (
            {**WINDOW, "cameras": ["gate", "nope"]},
            "Unknown camera key(s): nope (configured: gate, driveway, circle, porch, garage)",
        ),
        ({**WINDOW, "cameras": []}, "No camera chosen"),
        ({**WINDOW, "cameras": "gate"}, "'cameras' must be a list"),
        ({**WINDOW, "cameras": [1]}, "'cameras' must be a list"),
        ({**WINDOW, "dry_run": "yes"}, "'dry_run' must be true or false"),
        ({**WINDOW, "secret": "x"}, "Unknown field(s): secret"),
    ],
)
def test_bad_input_is_400_before_any_call(
    make_client: Callable[[StubWorker], TestClient], body: dict[str, Any], message: str
) -> None:
    worker = StubWorker(body=worker_answer())
    response = make_client(worker).post("/api/replay", json=body)
    assert response.status_code == 400
    assert message in response.json()["detail"]
    assert worker.requests == []


@pytest.mark.parametrize("content", [b"not json", b"[1, 2]", b"x" * 5000])
def test_malformed_body_is_refused(
    make_client: Callable[[StubWorker], TestClient], content: bytes
) -> None:
    worker = StubWorker(body=worker_answer())
    response = make_client(worker).post(
        "/api/replay", content=content, headers={"Content-Type": "application/json"}
    )
    assert response.status_code in (400, 413)
    assert worker.requests == []


# -- the worker's refusals and failures --------------------------------------------------


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (409, BUSY_DETAIL),
        (400, "Unknown camera key(s): garage"),
        (502, "Could not list Protect's events: boom"),
    ],
)
def test_worker_refusal_is_relayed_with_its_message(
    make_client: Callable[[StubWorker], TestClient], status: int, detail: str
) -> None:
    worker = StubWorker(status, {"detail": detail})
    response = make_client(worker).post("/api/replay", json=WINDOW)
    assert response.status_code == status
    assert response.json() == {"detail": detail}
    assert len(worker.requests) == 1


@pytest.mark.parametrize(
    ("status", "body", "fragment"),
    [
        (404, {"detail": "Not Found"}, "webhook secret"),
        (503, {"detail": "Replay is not available in this process"}, "not available"),
        (500, "Internal Server Error", "no reason given"),
        (200, "not json", "could not be read"),
        (200, [1, 2], "could not be read"),
    ],
)
def test_other_worker_answers_are_502(
    make_client: Callable[[StubWorker], TestClient], status: int, body: Any, fragment: str
) -> None:
    worker = StubWorker(status, body)
    response = make_client(worker).post("/api/replay", json=WINDOW)
    assert response.status_code == 502
    assert fragment in response.json()["detail"]
    assert SECRET not in response.text


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (lambda r: httpx.ConnectError("connection refused", request=r), "ConnectError"),
        (lambda r: httpx.ReadTimeout("timed out", request=r), "timed out"),
    ],
)
def test_unreachable_worker_is_502(
    make_client: Callable[[StubWorker], TestClient],
    error: Callable[[httpx.Request], Exception],
    reason: str,
) -> None:
    worker = StubWorker(error=error)
    response = make_client(worker).post("/api/replay", json=WINDOW)
    assert response.status_code == 502
    detail = response.json()["detail"]
    assert detail.startswith("Worker unreachable")
    assert reason in detail
    assert SECRET not in response.text and "worker:8080" not in detail


# -- the secret stays out of responses and logs ------------------------------------------


@pytest.fixture
def loud_httpx() -> Iterator[None]:
    """Let httpx log at INFO, as it would by default, so the test sees what it would log."""
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.NOTSET)
    yield
    for lg, level in zip(loggers, levels, strict=True):
        lg.setLevel(level)


@pytest.mark.usefixtures("loud_httpx")
@pytest.mark.parametrize(
    "worker",
    [
        StubWorker(body=worker_answer()),
        StubWorker(409, {"detail": BUSY_DETAIL}),
        StubWorker(error=lambda r: httpx.ConnectError("refused", request=r)),
    ],
    ids=["ok", "refused", "unreachable"],
)
def test_secret_is_in_the_forwarded_url_only(
    make_client: Callable[[StubWorker], TestClient],
    caplog: pytest.LogCaptureFixture,
    worker: StubWorker,
) -> None:
    caplog.set_level(logging.DEBUG)
    client = make_client(worker)
    responses = [
        client.get("/api/replay"),
        client.post("/api/replay", json={**WINDOW, "dry_run": True}),
    ]
    assert SECRET in str(worker.requests[0].url)
    for response in responses:
        assert SECRET not in response.text
        assert all(SECRET not in value for value in response.headers.values())
    assert caplog.records, "the replay is logged"
    assert any(r.name == "protect_visits.web.replay_api" for r in caplog.records)
    for record in caplog.records:
        assert SECRET not in record.getMessage(), record.name
        assert SECRET not in repr(vars(record)), record.name


def test_access_check_applies(tmp_path: Path) -> None:
    config = web_config(tmp_path)  # Access enforced
    worker = StubWorker(body=worker_answer())
    _, client = build_client(config, worker_transport=httpx.MockTransport(worker.handler))
    with client:
        assert client.get("/api/replay").status_code == 403
        assert client.post("/api/replay", json=WINDOW).status_code == 403
    assert worker.requests == []


def test_replay_page_is_served(make_client: Callable[[StubWorker], TestClient]) -> None:
    from protect_visits.web.app import STATIC_DIR

    response = make_client(StubWorker()).get("/replay")
    assert response.status_code == 200
    assert response.content == (STATIC_DIR / "index.html").read_bytes()
