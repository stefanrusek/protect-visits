"""A mock ``uiprotect`` client for the C1 tests (no network)."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from uiprotect.exceptions import BadRequest, NotAuthorized

from protect_visits.testing import camera_code, write_synthetic_clip_sync

FIXTURES = Path(__file__).parent / "fixtures" / "protect"


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def make_valid_clip(path: Path, seconds: float = 2.0) -> bytes:
    start = datetime(2026, 12, 17, 19, 0, 0, tzinfo=UTC)
    write_synthetic_clip_sync(
        path, start, start + timedelta(seconds=seconds), label="Gate", cam_code=camera_code(1)
    )
    return path.read_bytes()


class MockProtectClient:
    """Implements the ``ProtectClient`` protocol from fixtures.

    ``fail[method]`` is a list of exceptions raised, one per call, before the
    method does its work.
    """

    def __init__(
        self,
        *,
        video: bytes | Callable[[str], bytes] = b"",
        bootstrap: dict[str, Any] | None = None,
        events: list[dict[str, Any]] | None = None,
    ) -> None:
        self.bootstrap = (
            bootstrap if bootstrap is not None else load_fixture("bootstrap_cameras.json")
        )
        self.events = events if events is not None else load_fixture("events_list.json")
        self.video = video
        self.fail: dict[str, list[BaseException]] = {}
        self.auth_calls = 0
        self.requests: list[str] = []
        self.events_raw_calls: list[dict[str, Any]] = []
        self.video_calls: list[dict[str, Any]] = []
        self.closed = False

    def _maybe_fail(self, method: str) -> None:
        queue = self.fail.get(method)
        if queue:
            raise queue.pop(0)

    async def authenticate(self) -> None:
        self.auth_calls += 1
        self._maybe_fail("authenticate")

    async def api_request_obj(self, url: str, **kwargs: Any) -> dict[str, Any]:
        self.requests.append(url)
        self._maybe_fail("api_request_obj")
        if url == "bootstrap":
            return copy.deepcopy(self.bootstrap)
        if url.startswith("events/"):
            event_id = url.removeprefix("events/")
            for ev in self.events:
                if ev["id"] == event_id:
                    return copy.deepcopy(ev)
            raise BadRequest(f"Request failed: {url} - Status: 404 - Reason: Not Found")
        raise BadRequest(f"unexpected url {url}")

    async def get_events_raw(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.events_raw_calls.append(kwargs)
        self._maybe_fail("get_events_raw")
        return copy.deepcopy(self.events)

    async def get_camera_video(
        self,
        camera_id: str,
        start: datetime,
        end: datetime,
        *,
        output_file: Path | None = None,
    ) -> bytes | None:
        self.video_calls.append(
            {"camera_id": camera_id, "start": start, "end": end, "output_file": output_file}
        )
        self._maybe_fail("get_camera_video")
        data = self.video(camera_id) if callable(self.video) else self.video
        assert output_file is not None
        output_file.write_bytes(data)
        return None

    async def close_session(self) -> None:
        self.closed = True


def unauthorized() -> NotAuthorized:
    return NotAuthorized("Request failed: video/export - Status: 401 - Reason: Unauthorized")
