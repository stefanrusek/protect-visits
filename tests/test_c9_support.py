"""Shared helpers for the C9 web tests (no tests of its own).

- :func:`web_config` builds a config whose data dir and catalog live in a temp dir.
- :class:`FakeClock` and :class:`FakeJwks` stand in for time and the Access JWKS
  endpoint; :func:`make_token` signs Access-style JWTs with local RSA keys.
- :func:`seed_visit` stores a visit in the catalog and (optionally) writes its
  directory with ``visit.json`` and media files.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from c0_samples import REQUIRED_ENV, make_config, make_record
from protect_visits import db
from protect_visits.config import Config, PathsConfig
from protect_visits.models import Visit
from protect_visits.push import PushRequest
from protect_visits.vapid import VapidKeys, generate_vapid_keys
from protect_visits.visitfile import visit_rel_dir, write_visit_json
from protect_visits.web.app import create_app

NOW = datetime(2026, 12, 17, 15, 0, 0, tzinfo=UTC)
TEAM_DOMAIN = REQUIRED_ENV["PV_CF_ACCESS_TEAM_DOMAIN"]
AUDIENCE = REQUIRED_ENV["PV_CF_ACCESS_AUD"]
ISSUER = f"https://{TEAM_DOMAIN}"
JWKS_URL = f"https://{TEAM_DOMAIN}/cdn-cgi/access/certs"

# Two RSA keys, made once (key generation is slow).
KEY_A = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEY_B = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEY_EVIL = rsa.generate_private_key(public_exponent=65537, key_size=2048)

GRID_BYTES = bytes(range(256)) * 40  # 10240 bytes with position-dependent content
SEQUENCE_BYTES = b"sequence-video" * 100
POSTER_BYTES = b"\xff\xd8\xff\xe0poster\xff\xd9"


def web_config(tmp_path: Path, **env: str) -> Config:
    cfg = make_config(**env)
    return cfg.model_copy(
        update={
            "paths": PathsConfig(
                data_dir=tmp_path / "data", state_db=tmp_path / "state" / "pv.sqlite"
            )
        }
    )


def open_config(tmp_path: Path) -> Config:
    """A config with Access checks off (for API tests)."""
    return web_config(tmp_path, PV_CF_ACCESS_ENFORCE="false")


@dataclass
class FakeClock:
    now: datetime = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def jwk(key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
    data.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return data


@dataclass
class FakeJwks:
    """A JWKS transport: serves ``keys`` (kid -> private key) or fails when ``fail``."""

    keys: dict[str, rsa.RSAPrivateKey] = field(default_factory=dict)
    fail: bool = False
    calls: list[str] = field(default_factory=list)

    async def __call__(self, url: str) -> Any:
        self.calls.append(url)
        if self.fail:
            raise ConnectionError("JWKS unreachable")
        return {"keys": [jwk(key, kid) for kid, key in self.keys.items()]}


def make_token(
    key: rsa.RSAPrivateKey = KEY_A,
    kid: str | None = "kid-a",
    *,
    now: datetime = NOW,
    aud: str | list[str] | None = AUDIENCE,
    iss: str | None = ISSUER,
    exp_in: float | None = 3600,
    nbf_in: float | None = -10,
    algorithm: str = "RS256",
    extra: dict[str, Any] | None = None,
) -> str:
    ts = now.timestamp()
    claims: dict[str, Any] = {"sub": "user-1", "email": "user@example.com", "type": "app"}
    if aud is not None:
        claims["aud"] = aud
    if iss is not None:
        claims["iss"] = iss
    if exp_in is not None:
        claims["exp"] = int(ts + exp_in)
    if nbf_in is not None:
        claims["nbf"] = int(ts + nbf_in)
    claims["iat"] = int(ts)
    claims.update(extra or {})
    headers = {"kid": kid} if kid is not None else {}
    return jwt.encode(claims, key, algorithm=algorithm, headers=headers)


@dataclass
class RecordingSender:
    """A push sender that records requests and answers ``status``."""

    status: int = 201
    requests: list[PushRequest] = field(default_factory=list)

    def __call__(self, request: PushRequest) -> int:
        self.requests.append(request)
        return self.status


VAPID_KEYS: VapidKeys = generate_vapid_keys()


def build_client(
    config: Config,
    *,
    jwks: FakeJwks | None = None,
    clock: FakeClock | None = None,
    sender: RecordingSender | None = None,
    static_dir: Path | None = None,
    vapid_keys: VapidKeys | None = VAPID_KEYS,
    worker_transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[FastAPI, TestClient]:
    app = create_app(
        config,
        jwks_fetcher=jwks or FakeJwks({"kid-a": KEY_A}),
        push_sender=sender or RecordingSender(),
        clock=clock or FakeClock(),
        vapid_keys=vapid_keys,
        static_dir=static_dir,
        worker_transport=worker_transport,
    )
    return app, TestClient(app, base_url="https://testserver")


@contextmanager
def catalog(config: Config) -> Iterator[sqlite3.Connection]:
    conn = db.open_db(config.paths.state_db)
    try:
        yield conn
    finally:
        conn.close()


def seed_visit(
    config: Config,
    visit: Visit,
    *,
    with_dir: bool = True,
    files: dict[str, bytes] | None = None,
    write_json: bool = True,
    dir_override: str | None = None,
) -> Path:
    """Store ``visit`` (catalog ``dir`` = its standard relative dir) and create its files.

    ``files`` defaults to grid, sequence and poster. Returns the absolute directory.
    """
    rel = dir_override or visit_rel_dir(visit.id, visit.start)
    with catalog(config) as conn:
        db.upsert_visit(conn, visit, rel)
    directory = config.paths.data_dir / rel
    if with_dir:
        directory.mkdir(parents=True, exist_ok=True)
        if write_json:
            write_visit_json(directory, make_record(visit))
        if files is None:
            files = {
                "grid.mp4": GRID_BYTES,
                "sequence.mp4": SEQUENCE_BYTES,
                "poster.jpg": POSTER_BYTES,
            }
        for name, content in files.items():
            (directory / name).write_bytes(content)
        (directory / "clips").mkdir(exist_ok=True)
        (directory / "clips" / "gate.mp4").write_bytes(b"clip")
    return directory
