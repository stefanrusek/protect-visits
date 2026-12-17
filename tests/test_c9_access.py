"""C9 acceptance 3: Cloudflare Access JWT checks, with local keys and a fake JWKS transport."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import jwt
import pytest
from fastapi.testclient import TestClient

from protect_visits.vapid import b64url_encode
from protect_visits.web.access import (
    ACCESS_COOKIE,
    AccessDenied,
    AccessVerifier,
    JwksFetchError,
    token_from_headers,
)
from protect_visits.web.files import SECURITY_HEADERS
from test_c9_support import (
    AUDIENCE,
    ISSUER,
    JWKS_URL,
    KEY_A,
    KEY_B,
    KEY_EVIL,
    FakeClock,
    FakeJwks,
    build_client,
    make_token,
    web_config,
)

HEADER = "Cf-Access-Jwt-Assertion"
PROTECTED = "/api/visits"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def jwks() -> FakeJwks:
    return FakeJwks({"kid-a": KEY_A})


@pytest.fixture
def client(tmp_path: Path, jwks: FakeJwks, clock: FakeClock) -> TestClient:
    _, c = build_client(web_config(tmp_path), jwks=jwks, clock=clock)
    return c


def get_with_header(client: TestClient, token: str, path: str = PROTECTED) -> int:
    return int(client.get(path, headers={HEADER: token}).status_code)


def test_valid_header_token_passes(client: TestClient, jwks: FakeJwks) -> None:
    assert get_with_header(client, make_token()) == 200
    assert jwks.calls == [JWKS_URL]


def test_valid_cookie_token_passes(client: TestClient) -> None:
    client.cookies.set(ACCESS_COOKIE, make_token())
    assert client.get(PROTECTED).status_code == 200


def test_header_is_used_before_cookie(client: TestClient) -> None:
    client.cookies.set(ACCESS_COOKIE, make_token())
    bad = make_token(aud="someone-else")
    assert client.get(PROTECTED, headers={HEADER: bad}).status_code == 403


def test_audience_list_containing_ours_passes(client: TestClient) -> None:
    assert get_with_header(client, make_token(aud=["other", AUDIENCE])) == 200


def test_missing_token_is_forbidden(client: TestClient) -> None:
    response = client.get(PROTECTED)
    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value


@pytest.mark.parametrize(
    "token_kwargs",
    [
        pytest.param({"aud": "wrong-aud"}, id="wrong-audience"),
        pytest.param({"aud": None}, id="no-audience"),
        pytest.param({"iss": "https://evil.cloudflareaccess.com"}, id="wrong-issuer"),
        pytest.param({"iss": None}, id="no-issuer"),
        pytest.param({"exp_in": -61}, id="expired-beyond-leeway"),
        pytest.param({"exp_in": None}, id="no-exp"),
        pytest.param({"nbf_in": 61}, id="not-yet-valid"),
        pytest.param({"key": KEY_EVIL}, id="bad-signature"),
        pytest.param({"kid": None}, id="no-kid"),
        pytest.param({"extra": {"exp": "tomorrow"}}, id="exp-not-a-number"),
    ],
)
def test_invalid_tokens_are_forbidden(client: TestClient, token_kwargs: dict[str, object]) -> None:
    token = make_token(**token_kwargs)  # type: ignore[arg-type]
    assert get_with_header(client, token) == 403


def test_leeway_of_60_seconds(client: TestClient) -> None:
    assert get_with_header(client, make_token(exp_in=-59)) == 200
    assert get_with_header(client, make_token(nbf_in=59)) == 200


def test_other_algorithms_are_forbidden(client: TestClient) -> None:
    hs = jwt.encode(
        {"aud": AUDIENCE, "iss": ISSUER, "exp": 4_000_000_000},
        "an-hmac-secret-that-is-long-enough-for-sha256",
        algorithm="HS256",
        headers={"kid": "kid-a"},
    )
    assert get_with_header(client, hs) == 403

    def part(data: dict[str, object]) -> str:
        return b64url_encode(json.dumps(data).encode())

    unsigned = (
        part({"alg": "none", "kid": "kid-a"})
        + "."
        + part({"aud": AUDIENCE, "iss": ISSUER, "exp": 4_000_000_000})
        + "."
    )
    assert get_with_header(client, unsigned) == 403
    assert get_with_header(client, "not.a.jwt") == 403
    assert get_with_header(client, "x" * 20000) == 403


def test_unknown_kid_after_refetch_is_forbidden(client: TestClient, jwks: FakeJwks) -> None:
    token = make_token(KEY_B, "kid-b")
    assert get_with_header(client, token) == 403
    assert len(jwks.calls) == 1  # the first use fetches; kid-b is not in the set
    # Within 60 s another unknown kid is rejected without a new fetch.
    assert get_with_header(client, make_token(KEY_B, "kid-c")) == 403
    assert len(jwks.calls) == 1


def test_key_rotation_triggers_one_refetch(
    client: TestClient, jwks: FakeJwks, clock: FakeClock
) -> None:
    assert get_with_header(client, make_token()) == 200
    assert len(jwks.calls) == 1
    jwks.keys = {"kid-a": KEY_A, "kid-b": KEY_B}  # Cloudflare rotates in a new key
    clock.advance(61)
    token_b = make_token(KEY_B, "kid-b", now=clock.now)
    assert get_with_header(client, token_b) == 200
    assert len(jwks.calls) == 2
    assert get_with_header(client, token_b) == 200
    assert get_with_header(client, make_token(now=clock.now)) == 200
    assert len(jwks.calls) == 2


def test_new_kid_within_60_seconds_waits_for_the_interval(
    client: TestClient, jwks: FakeJwks, clock: FakeClock
) -> None:
    assert get_with_header(client, make_token()) == 200
    jwks.keys = {"kid-b": KEY_B}
    clock.advance(30)
    assert get_with_header(client, make_token(KEY_B, "kid-b", now=clock.now)) == 403
    assert len(jwks.calls) == 1
    clock.advance(31)
    assert get_with_header(client, make_token(KEY_B, "kid-b", now=clock.now)) == 200
    assert len(jwks.calls) == 2


def test_jwks_fetch_failure_is_forbidden_and_logged(
    client: TestClient, jwks: FakeJwks, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    jwks.fail = True
    with caplog.at_level(logging.WARNING, logger="protect_visits.web.access"):
        assert get_with_header(client, make_token()) == 403
    assert any("JWKS fetch failed" in r.getMessage() for r in caplog.records)
    # Retried a few seconds later, not on every request.
    assert get_with_header(client, make_token()) == 403
    assert len(jwks.calls) == 1
    jwks.fail = False
    clock.advance(5)
    assert get_with_header(client, make_token(now=clock.now)) == 200
    assert len(jwks.calls) == 2


def test_cache_older_than_a_day_is_refreshed_and_failure_denies(
    client: TestClient, jwks: FakeJwks, clock: FakeClock
) -> None:
    assert get_with_header(client, make_token()) == 200
    clock.advance(24 * 3600)
    jwks.fail = True
    assert get_with_header(client, make_token(now=clock.now)) == 403
    assert len(jwks.calls) == 2
    jwks.fail = False
    clock.advance(5)
    assert get_with_header(client, make_token(now=clock.now)) == 200
    assert len(jwks.calls) == 3


def test_jwks_without_usable_keys_is_a_failure(client: TestClient, jwks: FakeJwks) -> None:
    jwks.keys = {}
    assert get_with_header(client, make_token()) == 403


def test_every_route_but_healthz_is_protected(client: TestClient) -> None:
    for path in (
        "/",
        "/settings",
        "/visits/01ABC",
        "/sw.js",
        "/media/01ABC/grid.mp4",
        "/api/push/vapid-public-key",
        "/api/stats/plates",
        "/nope",
    ):
        assert client.get(path).status_code == 403, path
    assert client.post("/api/push/subscriptions", json={}).status_code == 403
    assert client.delete("/api/visits/01ABC").status_code == 403
    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"


def test_enforcement_off_lets_requests_through(tmp_path: Path) -> None:
    jwks = FakeJwks()
    _, client = build_client(web_config(tmp_path, PV_CF_ACCESS_ENFORCE="false"), jwks=jwks)
    assert client.get(PROTECTED).status_code == 200
    assert jwks.calls == []


def test_token_from_headers() -> None:
    assert token_from_headers([(b"cf-access-jwt-assertion", b" tok ")]) == "tok"
    assert token_from_headers([(b"cookie", b"a=1; CF_Authorization=cookie-tok; b=2")]) == (
        "cookie-tok"
    )
    assert (
        token_from_headers(
            [(b"cookie", b"CF_Authorization=cookie-tok"), (b"Cf-Access-Jwt-Assertion", b"hdr")]
        )
        == "hdr"
    )
    assert token_from_headers([(b"cf-access-jwt-assertion", b"")]) is None
    assert token_from_headers([(b"cookie", b"other=1")]) is None


async def test_verifier_returns_claims_and_reports_fetch_errors(tmp_path: Path) -> None:
    clock = FakeClock()
    jwks = FakeJwks({"kid-a": KEY_A})
    access = web_config(tmp_path).web.access
    verifier = AccessVerifier(access, jwks, clock)
    claims = await verifier.verify(make_token())
    assert claims["email"] == "user@example.com"
    with pytest.raises(AccessDenied):
        await verifier.verify(make_token(aud="x"))
    failing = AccessVerifier(access, FakeJwks(fail=True), clock)
    with pytest.raises(JwksFetchError):
        await failing.verify(make_token())
