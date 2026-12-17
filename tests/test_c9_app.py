"""C9: static PWA serving, security headers, /healthz, server wiring and CLI dispatch."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from protect_visits import __version__, cli
from protect_visits.web import app as web_app
from protect_visits.web.app import STATIC_DIR, create_server
from protect_visits.web.files import CONTENT_SECURITY_POLICY, SECURITY_HEADERS
from test_c9_support import build_client, open_config, web_config

INDEX = b"<!doctype html><title>PV</title>"
SW = b"self.addEventListener('push', () => {});"
MANIFEST = b'{"name": "Protect Visits", "start_url": "/"}'


@pytest.fixture
def static_dir(tmp_path: Path) -> Path:
    d = tmp_path / "static"
    (d / "icons").mkdir(parents=True)
    (d / "index.html").write_bytes(INDEX)
    (d / "sw.js").write_bytes(SW)
    (d / "manifest.webmanifest").write_bytes(MANIFEST)
    (d / "app.js").write_bytes(b"export {};")
    (d / "style.css").write_bytes(b"body{}")
    (d / "icons" / "icon-192.png").write_bytes(b"\x89PNG")
    (d / "icons" / "icon.svg").write_bytes(b"<svg/>")
    (d / ".secret").write_bytes(b"x")
    (tmp_path / "outside.txt").write_bytes(b"outside")
    return d


@pytest.fixture
def client(tmp_path: Path, static_dir: Path) -> TestClient:
    _, c = build_client(open_config(tmp_path), static_dir=static_dir)
    return c


@pytest.mark.parametrize(
    "path", ["/", "/visits/01JFAKEVISIT0000000000000", "/settings", "/stats", "/plates"]
)
def test_spa_routes_serve_index(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    assert response.content == INDEX
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["cache-control"] == "no-cache"


def test_service_worker(client: TestClient) -> None:
    response = client.get("/sw.js")
    assert response.status_code == 200
    assert response.content == SW
    assert response.headers["service-worker-allowed"] == "/"
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["content-type"] == "text/javascript; charset=utf-8"


def test_manifest(client: TestClient) -> None:
    response = client.get("/manifest.webmanifest")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/manifest+json"
    assert response.content == MANIFEST


@pytest.mark.parametrize(
    ("path", "content_type"),
    [
        ("/app.js", "text/javascript; charset=utf-8"),
        ("/style.css", "text/css; charset=utf-8"),
        ("/icons/icon-192.png", "image/png"),
        ("/icons/icon.svg", "image/svg+xml"),
        ("/index.html", "text/html; charset=utf-8"),
    ],
)
def test_assets(client: TestClient, path: str, content_type: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"] == content_type
    assert response.headers["cache-control"] == "no-cache"
    etag = response.headers["etag"]
    assert client.get(path, headers={"If-None-Match": etag}).status_code == 304


@pytest.mark.parametrize(
    "path",
    [
        "/.secret",
        "/nope.js",
        "/icons",
        "/icons/",
        "/visits/",
        "/visits/a/b",
        "/api/nope",
        "/..%2Foutside.txt",
        "/icons/..%2F..%2Foutside.txt",
        "/%2e%2e/outside.txt",
    ],
)
def test_unknown_or_unsafe_paths_are_404(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


def test_head_on_static(client: TestClient) -> None:
    response = client.head("/")
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["content-length"] == str(len(INDEX))


def test_security_headers_everywhere(client: TestClient) -> None:
    for path in ("/", "/api/visits", "/healthz", "/nope.js", "/sw.js"):
        response = client.get(path)
        for name, value in SECURITY_HEADERS.items():
            assert response.headers[name] == value, (path, name)
    assert "'unsafe-inline'" not in CONTENT_SECURITY_POLICY
    assert "frame-ancestors 'none'" in CONTENT_SECURITY_POLICY


def test_healthz(client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    body = client.get("/healthz").json()
    assert body == {"status": "ok", "version": __version__}
    monkeypatch.setenv("PV_BUILD_COMMIT", "abc1234")
    _, c2 = build_client(open_config(tmp_path))
    assert c2.get("/healthz").json() == {
        "status": "ok",
        "version": __version__,
        "build_commit": "abc1234",
    }


def test_healthz_reports_an_unreadable_catalog(tmp_path: Path) -> None:
    config = open_config(tmp_path)
    _, client = build_client(config)
    db_path = config.paths.state_db
    for suffix in ("", "-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)
    db_path.mkdir()  # a directory where the database file should be
    response = client.get("/healthz")
    assert response.status_code == 503
    assert response.json()["status"] == "error"


def test_default_static_dir_has_the_placeholder(tmp_path: Path) -> None:
    assert (STATIC_DIR / "index.html").is_file()
    assert STATIC_DIR == Path(web_app.__file__).resolve().parent / "static"
    _, client = build_client(open_config(tmp_path))
    response = client.get("/")
    assert response.status_code == 200
    assert b"Protect Visits" in response.content


def test_no_openapi_or_docs(client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_create_server_uses_the_listen_address(tmp_path: Path) -> None:
    config = web_config(tmp_path)
    app, _ = build_client(config)
    server = create_server(app, config)
    assert (server.config.host, server.config.port) == ("0.0.0.0", 8000)
    assert server.config.log_config is None
    assert server.config.server_header is False


def test_cli_dispatches_to_web_run() -> None:
    assert cli._load_runner("web") is web_app.run


def test_run_serves_until_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    served: list[object] = []

    async def fake_serve(self: object, sockets: object = None) -> None:
        served.append(self)
        self.started = True  # type: ignore[attr-defined]

    monkeypatch.setattr("uvicorn.Server.serve", fake_serve)
    config = open_config(tmp_path)
    monkeypatch.setattr(web_app, "resolve_vapid_keys", lambda cfg: _keys())
    assert web_app.run(config) == 0
    assert len(served) == 1


def _keys() -> object:
    from test_c9_support import VAPID_KEYS

    return VAPID_KEYS
