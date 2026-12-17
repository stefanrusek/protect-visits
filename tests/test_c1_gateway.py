"""C1: UiprotectGateway against a mocked uiprotect client."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from uiprotect.data.types import EventType
from uiprotect.exceptions import NvrError

from c0_samples import make_config
from c1_mocks import MockProtectClient, make_valid_clip, unauthorized
from protect_visits.gateway import ExportError, ProtectGateway
from protect_visits.protect.cameras import CameraMappingError
from protect_visits.protect.gateway import (
    ProtectError,
    UiprotectGateway,
    export_part_path,
    make_client,
)

GATE_ID = "6763a1f0000000000000c001"
DRIVEWAY_ID = "6763a1f0000000000000c002"
CIRCLE_ID = "6763a1f0000000000000c003"
PORCH_ID = "6763a1f0000000000000c004"
BACKYARD_ID = "6763a1f0000000000000c006"

T0 = datetime(2026, 12, 17, 19, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def clip_bytes(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return make_valid_clip(tmp_path_factory.mktemp("clip") / "valid.mp4")


async def connected(
    client: MockProtectClient, export_timeout_seconds: float = 900.0
) -> UiprotectGateway:
    gw = UiprotectGateway(
        make_config(), client=client, export_timeout_seconds=export_timeout_seconds
    )
    await gw.connect()
    return gw


def test_satisfies_protocol() -> None:
    gw = UiprotectGateway(make_config(), client=MockProtectClient())
    assert isinstance(gw, ProtectGateway)


def test_make_client_uses_local_user_without_stored_sessions() -> None:
    client = make_client(make_config(PV_PROTECT_PORT="7443", PV_PROTECT_VERIFY_SSL="true"))
    from uiprotect import ProtectApiClient

    assert isinstance(client, ProtectApiClient)
    assert client.store_sessions is False
    assert client._username == "test-user"
    assert client._port == 7443
    assert client._verify_ssl is True


async def test_connect_maps_cameras() -> None:
    client = MockProtectClient()
    gw = await connected(client)
    assert client.auth_calls == 1
    assert gw.camera_map.protect_id("circle") == CIRCLE_ID
    cams = await gw.list_cameras()
    assert {c.name for c in cams} >= {"Gate", "Backyard"}


async def test_connect_fails_listing_protect_cameras() -> None:
    client = MockProtectClient()
    client.bootstrap["cameras"] = [c for c in client.bootstrap["cameras"] if c["name"] != "Gate"]
    gw = UiprotectGateway(make_config(), client=client)
    with pytest.raises(CameraMappingError) as info:
        await gw.connect()
    msg = str(info.value)
    assert "no Protect camera named 'Gate'" in msg
    assert "'Backyard'" in msg and "'Porch'" in msg


async def test_connect_login_failure() -> None:
    client = MockProtectClient()
    client.fail["authenticate"] = [unauthorized()]
    gw = UiprotectGateway(make_config(), client=client)
    with pytest.raises(ProtectError, match="login to Protect at 192.168.1.4 as 'test-user'"):
        await gw.connect()


async def test_camera_map_before_connect() -> None:
    gw = UiprotectGateway(make_config(), client=MockProtectClient())
    with pytest.raises(ProtectError, match="not connected"):
        _ = gw.camera_map


async def test_get_event_found_missing_and_out_of_scope() -> None:
    client = MockProtectClient()
    gw = await connected(client)
    det = await gw.get_event("6763b2a10000000000000e01")
    assert det is not None
    assert det.camera_key == "gate"
    assert det.types == ["vehicle", "licensePlate"]
    ongoing = await gw.get_event("6763b2a10000000000000e04")
    assert ongoing is not None and ongoing.end is None and ongoing.camera_key == "circle"
    assert await gw.get_event("6763b2a1000000000000ffff") is None  # 404
    assert await gw.get_event("6763b2a10000000000000e05") is None  # Backyard


async def test_get_event_rejects_malformed_id_without_request() -> None:
    client = MockProtectClient()
    gw = await connected(client)
    before = list(client.requests)
    assert await gw.get_event("../nvr") is None
    assert await gw.get_event("") is None
    assert client.requests == before


async def test_get_event_reauthenticates_on_401() -> None:
    client = MockProtectClient()
    gw = await connected(client)
    client.fail["api_request_obj"] = [unauthorized()]
    det = await gw.get_event("6763b2a10000000000000e02")
    assert det is not None and det.camera_key == "driveway"
    assert client.auth_calls == 2


async def test_second_401_is_an_error() -> None:
    client = MockProtectClient()
    gw = await connected(client)
    client.fail["api_request_obj"] = [unauthorized(), unauthorized()]
    with pytest.raises(ProtectError, match="reading event"):
        await gw.get_event("6763b2a10000000000000e02")
    client.fail["get_events_raw"] = [unauthorized(), unauthorized()]
    with pytest.raises(ProtectError, match="listing Protect events"):
        await gw.list_events(T0, T0 + timedelta(minutes=5), {GATE_ID})


async def test_transport_error_is_protect_error() -> None:
    client = MockProtectClient()
    gw = await connected(client)
    client.fail["api_request_obj"] = [NvrError("timeout")]
    with pytest.raises(ProtectError, match="timeout"):
        await gw.get_event("6763b2a10000000000000e02")


async def test_list_events_smart_detect_on_given_cameras_only() -> None:
    client = MockProtectClient()
    gw = await connected(client)
    start, end = T0, T0 + timedelta(minutes=20)
    dets = await gw.list_events(start, end, {GATE_ID, CIRCLE_ID, PORCH_ID, BACKYARD_ID})
    # motion event dropped, driveway not asked for, Backyard not in scope
    assert [(d.camera_key, d.event_id[-3:]) for d in dets] == [
        ("gate", "e01"),
        ("circle", "e04"),
        ("porch", "e03"),
    ]
    [call] = client.events_raw_calls
    assert call["start"] == start and call["end"] == end
    assert call["types"] == [EventType.SMART_DETECT, EventType.SMART_DETECT_LINE]
    assert call["smart_detect_types"] is None


async def test_list_events_reauthenticates() -> None:
    client = MockProtectClient()
    gw = await connected(client)
    client.fail["get_events_raw"] = [unauthorized()]
    dets = await gw.list_events(T0, T0 + timedelta(minutes=1), {DRIVEWAY_ID})
    assert [d.camera_key for d in dets] == ["driveway"]
    assert client.auth_calls == 2


async def test_get_plate_reads() -> None:
    gw = await connected(MockProtectClient())
    reads = await gw.get_plate_reads("6763b2a10000000000000e01")
    assert [(r.plate, r.raw, r.direction_hint) for r in reads] == [
        ("ABC123", "ABC 123", "outgoing"),
        ("XYZ789", "xyz 789", "outgoing"),
    ]
    assert await gw.get_plate_reads("6763b2a10000000000000e02") == []
    assert await gw.get_plate_reads("6763b2a1000000000000ffff") == []
    assert await gw.get_plate_reads("6763b2a10000000000000e05") == []  # out of scope


# -- export ---------------------------------------------------------------


async def test_export_streams_to_part_then_renames(tmp_path: Path, clip_bytes: bytes) -> None:
    seen: list[bool] = []
    dest = tmp_path / "clips" / "gate.mp4"

    def video(camera_id: str) -> bytes:
        seen.append(dest.exists())
        return clip_bytes

    client = MockProtectClient(video=video)
    gw = await connected(client)
    await gw.export_clip(GATE_ID, T0, T0 + timedelta(seconds=10), dest)
    [call] = client.video_calls
    assert call["output_file"] == export_part_path(dest) == tmp_path / "clips" / "gate.part"
    assert call["camera_id"] == GATE_ID
    assert (call["start"], call["end"]) == (T0, T0 + timedelta(seconds=10))
    assert seen == [False]
    assert dest.read_bytes() == clip_bytes
    assert not export_part_path(dest).exists()


async def test_export_reauthenticates_on_401(tmp_path: Path, clip_bytes: bytes) -> None:
    client = MockProtectClient(video=clip_bytes)
    gw = await connected(client)
    client.fail["get_camera_video"] = [unauthorized()]
    dest = tmp_path / "gate.mp4"
    await gw.export_clip(GATE_ID, T0, T0 + timedelta(seconds=5), dest)
    assert client.auth_calls == 2
    assert len(client.video_calls) == 2
    assert dest.exists()


async def test_export_refused_twice(tmp_path: Path, clip_bytes: bytes) -> None:
    client = MockProtectClient(video=clip_bytes)
    gw = await connected(client)
    client.fail["get_camera_video"] = [unauthorized(), unauthorized()]
    dest = tmp_path / "gate.mp4"
    with pytest.raises(ExportError, match="role may not allow export"):
        await gw.export_clip(GATE_ID, T0, T0 + timedelta(seconds=5), dest)
    assert not dest.exists() and not export_part_path(dest).exists()


async def test_export_zero_bytes(tmp_path: Path) -> None:
    gw = await connected(MockProtectClient(video=b""))
    dest = tmp_path / "gate.mp4"
    with pytest.raises(ExportError, match="empty"):
        await gw.export_clip(GATE_ID, T0, T0 + timedelta(seconds=5), dest)
    assert not dest.exists() and not export_part_path(dest).exists()


async def test_export_unreadable(tmp_path: Path) -> None:
    gw = await connected(MockProtectClient(video=b"<html>not a video</html>" * 40))
    dest = tmp_path / "gate.mp4"
    with pytest.raises(ExportError, match="not readable video"):
        await gw.export_clip(GATE_ID, T0, T0 + timedelta(seconds=5), dest)
    assert not dest.exists() and not export_part_path(dest).exists()


async def test_export_other_failures(tmp_path: Path, clip_bytes: bytes) -> None:
    client = MockProtectClient(video=clip_bytes)
    gw = await connected(client)
    dest = tmp_path / "gate.mp4"
    client.fail["get_camera_video"] = [NvrError("connection reset")]
    with pytest.raises(ExportError, match="connection reset"):
        await gw.export_clip(GATE_ID, T0, T0 + timedelta(seconds=5), dest)
    with pytest.raises(ExportError, match="empty"):
        await gw.export_clip(GATE_ID, T0, T0, dest)
    assert not dest.exists()


async def test_export_timeout(tmp_path: Path, clip_bytes: bytes) -> None:
    client = MockProtectClient(video=clip_bytes)
    gw = await connected(client, export_timeout_seconds=0.05)

    async def slow(*args: object, **kwargs: object) -> None:
        await asyncio.sleep(1)

    client.get_camera_video = slow  # type: ignore[method-assign]
    dest = tmp_path / "gate.mp4"
    with pytest.raises(ExportError, match="timed out"):
        await gw.export_clip(GATE_ID, T0, T0 + timedelta(seconds=5), dest)
    assert not dest.exists()


async def test_export_replaces_stale_part(tmp_path: Path, clip_bytes: bytes) -> None:
    gw = await connected(MockProtectClient(video=clip_bytes))
    dest = tmp_path / "gate.mp4"
    export_part_path(dest).write_bytes(b"stale")
    await gw.export_clip(GATE_ID, T0, T0 + timedelta(seconds=5), dest)
    assert dest.read_bytes() == clip_bytes


async def test_close() -> None:
    client = MockProtectClient()
    gw = await connected(client)
    await gw.close()
    assert client.closed
