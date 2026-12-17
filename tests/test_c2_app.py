"""C2: the webhook HTTP app (in-process ASGI client) and log redaction."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import queue
import threading
import time
from collections.abc import AsyncIterator, Iterable, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from protect_visits import __version__
from protect_visits.logging_setup import setup_logging
from protect_visits.models import DetectionSignal
from protect_visits.worker.webhook import (
    MAX_BODY_BYTES,
    TOKEN_HEADER,
    HealthProvider,
    SignalSink,
    WebhookPathRedactor,
    create_webhook_app,
    create_webhook_server,
)
from test_c2_support import (
    BACKYARD_ID,
    DRIVEWAY_ID,
    GATE_ID,
    HOOK,
    NOW,
    SECRET,
    ListSink,
    config,
    directory,
    example_payload,
)


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    access = logging.getLogger("uvicorn.access")
    access_filters = list(access.filters)
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    access.filters[:] = access_filters


@pytest.fixture
def log_stream(restore_logging: None) -> io.StringIO:
    stream = io.StringIO()
    setup_logging("DEBUG", stream=stream)  # deliberately without the secret
    return stream


class Client:
    """A small synchronous in-process client (httpx ASGI transport, one loop per call).

    Used instead of Starlette's ``TestClient``, whose httpx support is deprecated.
    """

    def __init__(self, app: FastAPI) -> None:
        self.app = app

    def request(
        self,
        method: str,
        url: str,
        *,
        content: bytes | Iterable[bytes] | None = None,
        json: object = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        body: bytes | AsyncIterator[bytes] | None
        if content is None or isinstance(content, bytes):
            body = content
        else:
            body = _aiter(content)  # streamed, sent chunked

        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://worker") as c:
                resp = await c.request(method, url, content=body, json=json, headers=headers)
                await resp.aread()
                return resp

        return asyncio.run(send())

    def post(
        self,
        url: str,
        *,
        content: bytes | Iterable[bytes] | None = None,
        json: object = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return self.request("POST", url, content=content, json=json, headers=headers)

    def get(self, url: str) -> httpx.Response:
        return self.request("GET", url)


async def _aiter(chunks: Iterable[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def make_client(
    sink: SignalSink | None = None,
    *,
    health: HealthProvider | None = None,
) -> tuple[Client, ListSink]:
    collected = ListSink()
    app = create_webhook_app(
        config(),
        sink or collected,
        camera_resolver=directory(),
        health=health,
        clock=lambda: NOW,
    )
    return Client(app), collected


def log_lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


# -- acceptance 1-3 -------------------------------------------------------------------


def test_example_payload_accepted(log_stream: io.StringIO) -> None:
    client, sink = make_client()
    resp = client.post(HOOK, json=example_payload())
    assert resp.status_code == 204
    assert resp.content == b""
    assert sink.signals == [
        DetectionSignal(
            camera_protect_id=GATE_ID,
            event_id="67b0c0ffee",
            kind="vehicle",
            received_at=NOW,
            source="webhook",
        )
    ]
    accepted = [line for line in log_lines(log_stream) if line["msg"] == "webhook accepted"]
    assert len(accepted) == 1
    assert accepted[0]["level"] == "info"
    assert accepted[0]["camera_key"] == "gate"
    assert accepted[0]["kind"] == "vehicle"
    assert accepted[0]["event_id"] == "67b0c0ffee"
    assert SECRET not in log_stream.getvalue()


def test_multiple_triggers_out_of_scope_dropped() -> None:
    client, sink = make_client()
    payload = example_payload()
    payload["alarm"]["triggers"] = [
        {"device": GATE_ID, "eventId": "e1", "key": "vehicle"},
        {"device": BACKYARD_ID, "eventId": "e2", "key": "vehicle"},
        {"device": DRIVEWAY_ID, "key": "vehicle"},
    ]
    assert client.post(HOOK, json=payload).status_code == 204
    assert [(s.camera_protect_id, s.event_id) for s in sink.signals] == [
        (GATE_ID, "e1"),
        (DRIVEWAY_ID, None),
    ]


def test_only_out_of_scope_is_still_204() -> None:
    client, sink = make_client()
    assert client.post(HOOK, json=example_payload(device=BACKYARD_ID)).status_code == 204
    assert sink.signals == []


@pytest.mark.parametrize("body", [b"{not json", b"", b"\xff\xfe\x00", b'{"alarm": '])
def test_malformed_json_is_400(body: bytes) -> None:
    client, sink = make_client()
    resp = client.post(HOOK, content=body, headers={"content-type": "application/json"})
    assert resp.status_code == 400
    assert sink.signals == []


@pytest.mark.parametrize("payload", [[], "x", {"timestamp": 1}, {"alarm": "x"}])
def test_json_without_alarm_object_is_400(payload: object) -> None:
    client, _ = make_client()
    assert client.post(HOOK, json=payload).status_code == 400


def test_wrong_secret_is_404_like_unknown_route() -> None:
    client, sink = make_client()
    unknown = client.post("/no/such/route", json={})
    for path in (
        "/hooks/protect/wrong",
        f"/hooks/protect/{SECRET}x",
        f"/hooks/protect/{SECRET[:-1]}",
        "/hooks/protect/",
        f"/hooks/protect/{SECRET}/extra",
    ):
        resp = client.post(path, json=example_payload())
        assert resp.status_code == 404, path
        assert resp.json() == unknown.json() == {"detail": "Not Found"}
    assert sink.signals == []


def test_header_does_not_replace_path_secret() -> None:  # acceptance 3
    client, sink = make_client()
    resp = client.post(
        "/hooks/protect/wrong", json=example_payload(), headers={TOKEN_HEADER: SECRET}
    )
    assert resp.status_code == 404
    assert sink.signals == []


def test_matching_header_accepted_mismatched_header_rejected() -> None:
    client, sink = make_client()
    ok = client.post(HOOK, json=example_payload(), headers={TOKEN_HEADER: SECRET})
    assert ok.status_code == 204
    bad = client.post(HOOK, json=example_payload(), headers={TOKEN_HEADER: "nope"})
    assert bad.status_code == 404
    assert len(sink.signals) == 1


def test_wrong_secret_checked_before_body() -> None:
    client, _ = make_client()
    big = b"x" * (MAX_BODY_BYTES + 1)
    assert client.post("/hooks/protect/wrong", content=big).status_code == 404
    assert client.post("/hooks/protect/wrong", content=b"{bad").status_code == 404


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_other_methods_do_not_reveal_route(method: str) -> None:
    client, _ = make_client()
    assert client.request(method, HOOK).status_code == 404
    assert client.request(method, "/hooks/protect/wrong").status_code == 404


def test_no_docs_routes() -> None:
    client, _ = make_client()
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


# -- body size --------------------------------------------------------------------------


def _padded_payload(size: int) -> bytes:
    """An example payload padded with an ignored field to exactly ``size`` bytes."""
    base = example_payload()
    base["pad"] = ""
    raw = json.dumps(base).encode()
    base["pad"] = "p" * (size - len(raw))
    out = json.dumps(base).encode()
    assert len(out) == size
    return out


def test_body_at_limit_accepted() -> None:
    client, sink = make_client()
    resp = client.post(HOOK, content=_padded_payload(MAX_BODY_BYTES))
    assert resp.status_code == 204
    assert len(sink.signals) == 1


def test_body_over_limit_is_413() -> None:
    client, sink = make_client()
    resp = client.post(HOOK, content=_padded_payload(MAX_BODY_BYTES + 1))
    assert resp.status_code == 413
    assert sink.signals == []


def test_declared_length_over_limit_is_413_without_reading() -> None:
    client, _ = make_client()
    resp = client.post(HOOK, content=b"{}", headers={"content-length": str(10 * MAX_BODY_BYTES)})
    assert resp.status_code == 413


def test_chunked_body_over_limit_is_413() -> None:
    client, sink = make_client()

    def chunks() -> Iterator[bytes]:  # no Content-Length: sent chunked
        for _ in range(100):
            yield b" " * 4096

    resp = client.post(HOOK, content=chunks())
    assert resp.request.headers.get("transfer-encoding") == "chunked"
    assert "content-length" not in resp.request.headers
    assert resp.status_code == 413
    assert sink.signals == []


def test_bad_content_length_is_400() -> None:
    client, _ = make_client()
    resp = client.post(HOOK, content=b"{}", headers={"content-length": "abc"})
    assert resp.status_code == 400


# -- sink failures --------------------------------------------------------------------------


def test_full_queue_is_503_but_other_signals_delivered() -> None:
    q: queue.Queue[DetectionSignal] = queue.Queue(maxsize=1)
    client, _ = make_client(q.put_nowait)
    payload = example_payload()
    payload["alarm"]["triggers"].append({"device": DRIVEWAY_ID, "eventId": "e2", "key": "x"})
    resp = client.post(HOOK, json=payload)
    assert resp.status_code == 503
    assert q.qsize() == 1


# -- health -----------------------------------------------------------------------------------


def test_healthz_version_stats_and_health(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PV_BUILD_COMMIT", "abc1234")
    client, _ = make_client(health=lambda: {"protect_connected": True, "queue_depth": 3})
    first = client.get("/healthz")
    assert first.status_code == 200
    data = first.json()
    assert data["status"] == "ok"
    assert data["version"] == __version__
    assert data["build_commit"] == "abc1234"
    assert data["protect_connected"] is True and data["queue_depth"] == 3
    assert data["webhook"] == {"last_at": None, "accepted": 0, "signals": 0, "dropped": 0}

    payload = example_payload()
    payload["alarm"]["triggers"].append({"device": BACKYARD_ID, "eventId": "e2"})
    client.post(HOOK, json=payload)
    client.post("/hooks/protect/wrong", json=payload)
    after = client.get("/healthz").json()
    assert after["webhook"] == {
        "last_at": "2026-12-17T14:00:00.000000Z",
        "accepted": 1,
        "signals": 1,
        "dropped": 1,
    }


def test_healthz_without_commit_or_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PV_BUILD_COMMIT", raising=False)
    client, _ = make_client()
    data = client.get("/healthz").json()
    assert data["version"] == __version__
    assert "build_commit" not in data


def test_healthz_provider_failure_is_503() -> None:
    def broken() -> dict[str, object]:
        raise RuntimeError("boom")

    client, _ = make_client(health=broken)
    resp = client.get("/healthz")
    assert resp.status_code == 503
    assert resp.json()["status"] == "error"


# -- secret never logged ---------------------------------------------------------------------


def _access_record(path: str) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:5555", "POST", path, "1.1", 204),
        None,
    )


def test_redactor_masks_hook_path() -> None:
    record = _access_record(f"/hooks/protect/{SECRET}?a=1")
    assert WebhookPathRedactor().filter(record)
    message = record.getMessage()
    assert SECRET not in message
    assert '"POST /hooks/protect/***?a=1 HTTP/1.1" 204' in message
    other = _access_record("/healthz")
    WebhookPathRedactor().filter(other)
    assert "/healthz" in other.getMessage()
    mapping = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "%(p)s", ({"p": f"/hooks/protect/{SECRET}"},), None
    )
    WebhookPathRedactor().filter(mapping)
    assert mapping.getMessage() == "/hooks/protect/***"


def test_factory_registers_secret_with_json_formatter(restore_logging: None) -> None:
    stream = io.StringIO()
    setup_logging("INFO", stream=stream)
    make_client()
    logging.getLogger("protect_visits.anything").warning(f"leak {SECRET} attempt")
    assert SECRET not in stream.getvalue()
    assert "leak *** attempt" in stream.getvalue()
    access = logging.getLogger("uvicorn.access")
    make_client()
    assert sum(isinstance(f, WebhookPathRedactor) for f in access.filters) == 1


def test_real_uvicorn_access_log_has_no_secret(log_stream: io.StringIO) -> None:
    sink = ListSink()
    cfg = config()
    app = create_webhook_app(cfg, sink, camera_resolver=directory())
    # setup_logging after the app: the secret is not registered with this
    # formatter, so only the access-log filter keeps it out.
    setup_logging("INFO", stream=log_stream)
    server = create_webhook_server(app, cfg, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, "server did not start"
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base, timeout=5) as http:
            assert http.post(HOOK, json=example_payload()).status_code == 204
            assert http.post(f"{HOOK}x", json=example_payload()).status_code == 404
            assert http.get("/healthz").status_code == 200
            assert "server" not in http.get("/healthz").headers
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert not thread.is_alive()
    output = log_stream.getvalue()
    assert SECRET not in output
    access = [line for line in log_lines(log_stream) if line["logger"] == "uvicorn.access"]
    assert len(access) >= 3
    assert any("POST /hooks/protect/*** HTTP/1.1" in line["msg"] for line in access)
    assert len(sink.signals) == 1
