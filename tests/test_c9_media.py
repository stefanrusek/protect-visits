"""C9 acceptance 2: media streaming with Range support."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from c0_samples import make_visit
from protect_visits.models import Visit
from protect_visits.web.api import MEDIA_CACHE_CONTROL
from protect_visits.web.files import CHUNK_BYTES, RangeNotSatisfiable, parse_range
from test_c9_support import (
    GRID_BYTES,
    NOW,
    POSTER_BYTES,
    SEQUENCE_BYTES,
    build_client,
    open_config,
    seed_visit,
)

SIZE = len(GRID_BYTES)


@pytest.fixture
def setup(tmp_path: Path) -> tuple[TestClient, Visit, Path]:
    config = open_config(tmp_path)
    _, client = build_client(config)
    visit = make_visit(NOW)
    directory = seed_visit(config, visit)
    return client, visit, directory


def test_full_get(setup: tuple[TestClient, Visit, Path]) -> None:
    client, visit, _ = setup
    response = client.get(f"/media/{visit.id}/grid.mp4")
    assert response.status_code == 200
    assert response.content == GRID_BYTES
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["content-length"] == str(SIZE)
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["cache-control"] == MEDIA_CACHE_CONTROL
    assert response.headers["cache-control"].startswith("private, max-age=")
    assert "etag" in response.headers and "last-modified" in response.headers
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "content-range" not in response.headers


def test_content_types(setup: tuple[TestClient, Visit, Path]) -> None:
    client, visit, _ = setup
    sequence = client.get(f"/media/{visit.id}/sequence.mp4")
    assert sequence.headers["content-type"] == "video/mp4"
    assert sequence.content == SEQUENCE_BYTES
    poster = client.get(f"/media/{visit.id}/poster.jpg")
    assert poster.headers["content-type"] == "image/jpeg"
    assert poster.content == POSTER_BYTES


@pytest.mark.parametrize(
    ("header", "first", "last"),
    [
        ("bytes=0-99", 0, 99),
        ("bytes=100-", 100, SIZE - 1),
        ("bytes=-50", SIZE - 50, SIZE - 1),
        (f"bytes={SIZE - 10}-{SIZE + 5000}", SIZE - 10, SIZE - 1),
        ("bytes=5-5", 5, 5),
        (f"bytes=-{SIZE + 100}", 0, SIZE - 1),
    ],
)
def test_range_requests(
    setup: tuple[TestClient, Visit, Path], header: str, first: int, last: int
) -> None:
    client, visit, _ = setup
    response = client.get(f"/media/{visit.id}/grid.mp4", headers={"Range": header})
    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes {first}-{last}/{SIZE}"
    assert response.headers["content-length"] == str(last - first + 1)
    assert response.content == GRID_BYTES[first : last + 1]
    assert response.headers["content-type"] == "video/mp4"


@pytest.mark.parametrize(
    "header",
    [
        f"bytes={SIZE}-",
        f"bytes={SIZE + 10}-{SIZE + 20}",
        "bytes=10-5",
        "bytes=-0",
        "bytes=-",
        "bytes=abc",
        "bytes=0-1,5-6",
        "items=0-1",
        "0-1",
    ],
)
def test_bad_ranges_are_416(setup: tuple[TestClient, Visit, Path], header: str) -> None:
    client, visit, _ = setup
    response = client.get(f"/media/{visit.id}/grid.mp4", headers={"Range": header})
    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{SIZE}"
    assert response.content == b""


def test_large_file_streams_in_chunks(tmp_path: Path) -> None:
    config = open_config(tmp_path)
    _, client = build_client(config)
    visit = make_visit(NOW)
    big = bytes(range(251)) * ((3 * CHUNK_BYTES) // 251 + 7)
    seed_visit(config, visit, files={"grid.mp4": big})
    response = client.get(f"/media/{visit.id}/grid.mp4")
    assert response.content == big
    first = CHUNK_BYTES - 3
    last = 2 * CHUNK_BYTES + 11
    ranged = client.get(f"/media/{visit.id}/grid.mp4", headers={"Range": f"bytes={first}-{last}"})
    assert ranged.status_code == 206
    assert ranged.content == big[first : last + 1]


def test_head(setup: tuple[TestClient, Visit, Path]) -> None:
    client, visit, _ = setup
    response = client.head(f"/media/{visit.id}/grid.mp4")
    assert response.status_code == 200
    assert response.headers["content-length"] == str(SIZE)
    assert response.content == b""
    ranged = client.head(f"/media/{visit.id}/grid.mp4", headers={"Range": "bytes=0-9"})
    assert ranged.status_code == 206
    assert ranged.headers["content-range"] == f"bytes 0-9/{SIZE}"


def test_conditional_requests(setup: tuple[TestClient, Visit, Path]) -> None:
    client, visit, _ = setup
    url = f"/media/{visit.id}/grid.mp4"
    etag = client.get(url).headers["etag"]
    not_modified = client.get(url, headers={"If-None-Match": etag})
    assert not_modified.status_code == 304
    assert not_modified.content == b""
    # If-Range with the current ETag keeps the range; a stale one gets the whole file.
    current = client.get(url, headers={"Range": "bytes=0-9", "If-Range": etag})
    assert current.status_code == 206
    stale = client.get(url, headers={"Range": "bytes=0-9", "If-Range": '"old"'})
    assert stale.status_code == 200
    assert stale.content == GRID_BYTES


def test_missing_media_is_404(tmp_path: Path) -> None:
    config = open_config(tmp_path)
    _, client = build_client(config)
    visit = make_visit(NOW)
    seed_visit(config, visit, files={"poster.jpg": POSTER_BYTES})
    assert client.get(f"/media/{visit.id}/grid.mp4").status_code == 404
    assert client.get(f"/media/{visit.id}/poster.jpg").status_code == 200
    assert client.get("/media/01ZZZZZZZZZZZZZZZZZZZZZZZZ/grid.mp4").status_code == 404
    assert client.get(f"/media/{visit.id}/other.mp4").status_code == 404


def test_media_directory_is_not_a_file(tmp_path: Path) -> None:
    config = open_config(tmp_path)
    _, client = build_client(config)
    visit = make_visit(NOW)
    directory = seed_visit(config, visit, files={})
    (directory / "grid.mp4").mkdir()
    assert client.get(f"/media/{visit.id}/grid.mp4").status_code == 404


def test_parse_range_unit() -> None:
    assert parse_range("bytes=0-0", 1) == (0, 0)
    assert parse_range(" bytes = 2 - 4 ", 10) == (2, 4)
    with pytest.raises(RangeNotSatisfiable):
        parse_range("bytes=0-", 0)
    with pytest.raises(RangeNotSatisfiable):
        parse_range("bytes=-5", 0)
