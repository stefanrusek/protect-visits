from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

from protect_visits.gateway import ExportError, ProtectCamera, ProtectGateway
from protect_visits.logging_setup import setup_logging
from protect_visits.models import Detection, PlateRead


@pytest.fixture
def restore_root_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def test_json_logging(restore_root_logging: None) -> None:
    stream = io.StringIO()
    setup_logging("DEBUG", stream=stream, secrets=["topsecretvalue"])
    log = logging.getLogger("protect_visits.test")
    log.info("webhook accepted", extra={"camera_key": "gate", "event_id": "e1"})
    log.warning("url /hooks/protect/topsecretvalue hit")
    try:
        raise ValueError("bad")
    except ValueError:
        log.exception("failed")
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert len(lines) == 3
    first = lines[0]
    assert first["level"] == "info"
    assert first["logger"] == "protect_visits.test"
    assert first["msg"] == "webhook accepted"
    assert first["camera_key"] == "gate" and first["event_id"] == "e1"
    assert first["ts"].endswith("Z")
    assert "topsecretvalue" not in stream.getvalue()
    assert lines[1]["msg"] == "url /hooks/protect/*** hit"
    assert "ValueError: bad" in lines[2]["exc"]


def test_setup_logging_replaces_handlers(restore_root_logging: None) -> None:
    a, b = io.StringIO(), io.StringIO()
    setup_logging(stream=a)
    setup_logging(stream=b)
    logging.getLogger("x").warning("hello")
    assert a.getvalue() == "" and "hello" in b.getvalue()


class _Minimal:
    async def connect(self) -> None:
        return None

    async def list_cameras(self) -> list[ProtectCamera]:
        return [ProtectCamera(id="c1", name="Gate")]

    async def get_event(self, event_id: str) -> Detection | None:
        return None

    async def list_events(
        self, start: datetime, end: datetime, camera_ids: set[str]
    ) -> list[Detection]:
        return []

    async def get_plate_reads(self, event_id: str) -> list[PlateRead]:
        return []

    async def export_clip(
        self, camera_protect_id: str, start: datetime, end: datetime, dest: Path
    ) -> None:
        raise ExportError("refused")


async def test_gateway_protocol_is_implementable() -> None:
    gw: ProtectGateway = _Minimal()
    assert isinstance(gw, ProtectGateway)
    assert await gw.list_cameras() == [ProtectCamera(id="c1", name="Gate")]
    with pytest.raises(ExportError):
        await gw.export_clip("c1", datetime.now(), datetime.now(), Path("x.mp4"))
    assert not isinstance(object(), ProtectGateway)
