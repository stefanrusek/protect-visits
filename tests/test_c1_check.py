"""C1: ``protect-visits check-protect`` against a mocked uiprotect client."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from uiprotect.data.types import SmartDetectObjectType
from uiprotect.exceptions import NvrError

from c0_samples import REQUIRED_ENV, TEST_CAMERAS, make_config
from c1_mocks import MockProtectClient, make_valid_clip, unauthorized
from protect_visits import cli
from protect_visits.protect import check as check_mod
from protect_visits.protect import gateway as gateway_mod
from protect_visits.protect.check import run_check
from protect_visits.protect.gateway import UiprotectGateway


@pytest.fixture(scope="module")
def clip_bytes(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return make_valid_clip(tmp_path_factory.mktemp("clip") / "valid.mp4", seconds=10)


async def check(client: MockProtectClient, **env: str) -> tuple[int, str]:
    cfg = make_config(**env)
    out = io.StringIO()
    code = await run_check(cfg, gateway=UiprotectGateway(cfg, client=client), out=out)
    return code, out.getvalue()


async def test_all_checks_pass(clip_bytes: bytes) -> None:
    client = MockProtectClient(video=clip_bytes)
    code, out = await check(client)
    assert code == 0, out
    assert "[ OK ] logged in as 'test-user'" in out
    assert "[ OK ] Protect has 6 cameras" in out
    assert "'Backyard'  id=6763a1f0000000000000c006" in out
    assert "[ OK ] mapped 5 configured cameras" in out
    assert "gate: 'Gate' -> 6763a1f0000000000000c001  (plate direction outgoing)" in out
    # newest vehicle event on a configured camera (the Backyard one is newer)
    assert "[ OK ] last vehicle event 6763b2a10000000000000e04" in out
    assert "end: null (ongoing)" in out
    assert "[ OK ] exported 10 s from 'gate'" in out
    assert out.rstrip().endswith("PASSED: every check passed")
    assert "test-password" not in out
    # asked for vehicle events, newest first
    [call] = client.events_raw_calls
    assert call["smart_detect_types"] == [SmartDetectObjectType.VEHICLE]
    assert call["sorting"] == "desc"
    # exported from the gate camera, 10 s
    [video] = client.video_calls
    assert video["camera_id"] == "6763a1f0000000000000c001"
    assert (video["end"] - video["start"]).total_seconds() == 10
    assert client.closed


async def test_plate_reads_and_field_paths_are_printed(clip_bytes: bytes) -> None:
    client = MockProtectClient(video=clip_bytes)
    # make the plate event the newest vehicle event
    newer = {"6763b2a10000000000000e02", "6763b2a10000000000000e04"}
    client.events = [e for e in client.events if e["id"] not in newer]
    code, out = await check(client)
    assert code == 0, out
    assert "[ OK ] last vehicle event 6763b2a10000000000000e01" in out
    assert "metadata.detectedThumbnails: 3 entries" in out
    assert "group.matchedName='UPS truck'" in out
    assert "metadata.detectedThumbnails[0].name = 'abc-123'" in out
    assert "[ OK ] 2 plate read(s) extracted" in out
    assert "ABC123 (raw 'ABC 123') confidence=93" in out


async def test_login_failure_stops() -> None:
    client = MockProtectClient()
    client.fail["authenticate"] = [unauthorized()]
    code, out = await check(client)
    assert code == 1
    assert "[FAIL] login" in out
    assert client.requests == []
    assert client.closed


async def test_camera_list_failure_stops() -> None:
    client = MockProtectClient()
    client.fail["api_request_obj"] = [NvrError("boom")]
    code, out = await check(client)
    assert code == 1
    assert "[FAIL] list cameras" in out


async def test_missing_camera_fails_with_names() -> None:
    client = MockProtectClient()
    code, out = await check(client, PV_CAMERAS="gate:Gate,shed:Shed")
    assert code == 1
    assert "[FAIL] map configured cameras" in out
    assert "no Protect camera named 'Shed'" in out
    assert "'Backyard'" in out
    assert client.video_calls == []


async def test_no_vehicle_event_and_export_refused() -> None:
    client = MockProtectClient(video=b"")
    client.events = []
    code, out = await check(client)
    assert code == 1
    assert "[FAIL] no vehicle event in the last 7 days" in out
    assert "[FAIL] export 10 s from 'gate'" in out
    assert "FAILED: 2 check(s) failed" in out


async def test_export_uses_first_camera_without_gate(clip_bytes: bytes) -> None:
    client = MockProtectClient(video=clip_bytes)
    code, out = await check(client, PV_CAMERAS="driveway:Driveway,porch:Porch")
    assert code == 0, out
    assert client.video_calls[0]["camera_id"] == "6763a1f0000000000000c002"


def test_cli_runs_check_protect(
    monkeypatch: pytest.MonkeyPatch, clip_bytes: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    client = MockProtectClient(video=clip_bytes)
    monkeypatch.setattr(gateway_mod, "make_client", lambda config: client)
    for key in list(__import__("os").environ):
        if key.startswith("PV_") or key == "PROTECT_VISITS_CONFIG":
            monkeypatch.delenv(key)
    for key, value in REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PV_CAMERAS", TEST_CAMERAS)
    monkeypatch.setattr(cli, "DEFAULT_CONFIG_PATH", Path("/nonexistent/protect-visits.yaml"))
    monkeypatch.setattr(
        "protect_visits.config.DEFAULT_CONFIG_PATH", Path("/nonexistent/protect-visits.yaml")
    )
    assert cli.main(["check-protect"]) == 0
    assert "PASSED" in capsys.readouterr().out
    client.fail["authenticate"] = [unauthorized()]
    assert check_mod.run(make_config()) == 1


async def test_unexpected_error_is_reported_and_export_still_runs(clip_bytes: bytes) -> None:
    client = MockProtectClient(video=clip_bytes)
    for ev in client.events:
        ev["start"] = "not a time"
    code, out = await check(client)
    assert code == 1
    assert "[FAIL] last vehicle event: unexpected error" in out
    assert "[ OK ] exported 10 s from 'gate'" in out
