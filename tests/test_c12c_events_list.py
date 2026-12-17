"""C12c: ``protect-visits check-protect --events`` lists Protect's raw events for a window.

Acceptance (spec C12c, 1): the right event types are requested with and without
``--motion``; output lines for zone, line, loiter and motion events (ended and
ongoing) on configured and unconfigured cameras; ``--camera`` filtering; an
empty window; a listing error exits 1; each bad argument exits 2 before any
Protect call; ``--from`` without ``--events`` exits 2; plain ``check-protect``
still runs its usual steps.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from uiprotect.data.types import EventType
from uiprotect.exceptions import NvrError

from c0_samples import make_config
from c1_mocks import MockProtectClient, unauthorized
from protect_visits import cli
from protect_visits.config import Config
from protect_visits.protect import check as check_mod
from protect_visits.protect import events_list as events_list_mod
from protect_visits.protect import gateway as gateway_mod
from protect_visits.protect.events_list import list_window_events
from protect_visits.protect.gateway import SMART_DETECT_TYPES, UiprotectGateway

GATE = "6763a1f0000000000000c001"
CIRCLE = "6763a1f0000000000000c003"
BACKYARD = "6763a1f0000000000000c006"  # in Protect, not configured
UNKNOWN = "6763a1f0000000000000c0ff"  # not even in Protect's camera list

# 2026-12-17 13:00 to 13:30 in New York.
START = datetime(2026, 12, 17, 18, 0, 0, tzinfo=UTC)
END = datetime(2026, 12, 17, 18, 30, 0, tzinfo=UTC)
WINDOW_ARGS = ("--from", "2026-12-17 13:00", "--to", "2026-12-17 13:30")


def ms(hour: int, minute: int, second: int, millis: int = 0) -> int:
    dt = datetime(2026, 12, 17, hour, minute, second, millis * 1000, tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def event(
    event_id: str,
    event_type: str,
    camera: str,
    start: int,
    end: int | None,
    smart: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": event_id,
        "type": event_type,
        "camera": camera,
        "start": start,
        "end": end,
        "smartDetectTypes": smart or [],
    }


def window_events() -> list[dict[str, Any]]:
    """Out of start order on purpose: the listing sorts them."""
    return [
        event("ev-loiter", "smartDetectLoiterZone", CIRCLE, ms(18, 3, 0), None, ["vehicle"]),
        event("ev-zone", "smartDetectZone", CIRCLE, ms(18, 1, 0), ms(18, 1, 42, 500), ["vehicle"]),
        event(
            "ev-line",
            "smartDetectLine",
            GATE,
            ms(18, 0, 30),
            ms(18, 0, 40),
            ["vehicle", "licensePlate"],
        ),
        event("ev-motion", "motion", BACKYARD, ms(18, 2, 0), ms(18, 2, 15)),
        event("ev-motion-2", "motion", UNKNOWN, ms(18, 4, 0), None),
    ]


async def list_events(
    client: MockProtectClient,
    cameras: list[str] | None = None,
    *,
    motion: bool = False,
    config: Config | None = None,
) -> tuple[int, str, str]:
    cfg = config or make_config()
    out, err = io.StringIO(), io.StringIO()
    code = await list_window_events(
        cfg,
        START,
        END,
        cameras,
        motion=motion,
        gateway=UiprotectGateway(cfg, client=client),
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


# -- the listing ---------------------------------------------------------------------------


async def test_requests_zone_line_and_loiter_without_motion() -> None:
    client = MockProtectClient(events=[])
    code, _, _ = await list_events(client)
    assert code == 0
    [call] = client.events_raw_calls
    assert call["types"] == [
        EventType.SMART_DETECT,
        EventType.SMART_DETECT_LINE,
        EventType.SMART_DETECT_LOITER,
    ]
    assert call.get("smart_detect_types") is None  # no smart-detect-type filter
    assert (call["start"], call["end"]) == (START, END)
    assert client.auth_calls == 1
    assert client.requests == ["bootstrap"]
    assert client.closed


async def test_requests_motion_too_with_motion() -> None:
    client = MockProtectClient(events=[])
    code, out, _ = await list_events(client, motion=True)
    assert code == 0
    [call] = client.events_raw_calls
    assert call["types"] == [
        EventType.SMART_DETECT,
        EventType.SMART_DETECT_LINE,
        EventType.SMART_DETECT_LOITER,
        EventType.MOTION,
    ]
    assert call.get("smart_detect_types") is None
    assert "types: zone, line, loiter, motion" in out


async def test_lines_for_every_type_on_configured_and_unconfigured_cameras() -> None:
    client = MockProtectClient(events=window_events())
    code, out, err = await list_events(client, motion=True)
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert lines[0] == (
        "Protect events from 2026-12-17 13:00:00 to 2026-12-17 13:30:00 "
        "(America/New_York), cameras: all, types: zone, line, loiter, motion"
    )
    # one line per event, in start order
    assert [line.split()[-1] for line in lines[1:6]] == [
        "ev-line",
        "ev-zone",
        "ev-motion",
        "ev-loiter",
        "ev-motion-2",
    ]
    by_id = {line.split()[-1]: line.split() for line in lines[1:6]}
    # line: ended, configured camera, two smart detect types
    assert by_id["ev-line"] == [
        "2026-12-17",
        "13:00:30",
        "2026-12-17",
        "13:00:40",
        "10.0",
        "gate",
        "line",
        "vehicle,licensePlate",
        "ev-line",
    ]
    # zone: ended, duration with a fraction
    assert by_id["ev-zone"][4:] == ["42.5", "circle", "zone", "vehicle", "ev-zone"]
    # loiter: ongoing, so no end and no duration
    assert by_id["ev-loiter"] == [
        "2026-12-17",
        "13:03:00",
        "ongoing",
        "-",
        "circle",
        "loiter",
        "vehicle",
        "ev-loiter",
    ]
    # motion on an unconfigured camera: its Protect name, no smart detect types
    assert by_id["ev-motion"][5:] == ["Backyard", "(not", "configured)", "motion", "-", "ev-motion"]
    assert by_id["ev-motion"][:5] == ["2026-12-17", "13:02:00", "2026-12-17", "13:02:15", "15.0"]
    # motion on a camera Protect did not list: its id
    assert f"{UNKNOWN} (not configured)" in lines[5]
    assert "ongoing" in lines[5]
    # columns line up
    assert lines[1].index("gate") == lines[2].index("circle")
    # count per type
    assert lines[6] == "5 event(s): zone 1, line 1, loiter 1, motion 2"
    assert len(lines) == 7
    assert "test-password" not in out


async def test_camera_filter_keeps_only_the_chosen_cameras() -> None:
    client = MockProtectClient(events=window_events())
    code, out, _ = await list_events(client, ["circle", "gate", "circle"], motion=True)
    assert code == 0
    assert "cameras: circle, gate," in out.splitlines()[0]
    ids = [line.split()[-1] for line in out.splitlines()[1:-1]]
    assert ids == ["ev-line", "ev-zone", "ev-loiter"]
    assert "not configured" not in out
    assert out.splitlines()[-1] == "3 event(s): zone 1, line 1, loiter 1, motion 0"

    client = MockProtectClient(events=window_events())
    code, out, _ = await list_events(client, ["porch"])
    assert code == 0
    assert out.splitlines()[1:] == ["No events found in this window."]


async def test_empty_window() -> None:
    client = MockProtectClient(events=[])
    code, out, err = await list_events(client)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "Protect events from 2026-12-17 13:00:00 to 2026-12-17 13:30:00 "
        "(America/New_York), cameras: all, types: zone, line, loiter",
        "No events found in this window.",
    ]


async def test_listing_error_exits_1() -> None:
    client = MockProtectClient(events=window_events())
    client.fail["get_events_raw"] = [NvrError("boom")]
    code, out, err = await list_events(client)
    assert code == 1
    assert out == ""
    assert "listing Protect events failed" in err and "boom" in err
    assert client.closed


async def test_login_error_exits_1() -> None:
    client = MockProtectClient(events=window_events())
    client.fail["authenticate"] = [unauthorized()]
    code, out, err = await list_events(client)
    assert code == 1
    assert out == ""
    assert "login failed" in err
    assert "test-password" not in err
    assert client.events_raw_calls == []
    assert client.closed


async def test_camera_list_and_mapping_errors_exit_1() -> None:
    client = MockProtectClient(events=window_events())
    client.fail["api_request_obj"] = [NvrError("boom")]
    code, _, err = await list_events(client)
    assert code == 1
    assert "listing Protect cameras failed" in err
    assert client.events_raw_calls == []

    client = MockProtectClient(events=window_events())
    code, _, err = await list_events(client, config=make_config(PV_CAMERAS="gate:Gate,shed:Shed"))
    assert code == 1
    assert "mapping the configured cameras failed" in err
    assert "no Protect camera named 'Shed'" in err
    assert client.events_raw_calls == []


async def test_worker_listing_keeps_zone_and_line_only() -> None:
    assert SMART_DETECT_TYPES == [EventType.SMART_DETECT, EventType.SMART_DETECT_LINE]
    cfg = make_config()
    client = MockProtectClient(events=[])
    gw = UiprotectGateway(cfg, client=client)
    await gw.list_events_raw(START, END)
    assert client.events_raw_calls[0]["types"] == SMART_DETECT_TYPES


# -- the CLI -------------------------------------------------------------------------------


class ClientFactory:
    """Stands in for ``gateway.make_client``: records whether Protect was reached."""

    def __init__(self, client: MockProtectClient | None = None) -> None:
        self.client = client or MockProtectClient(events=window_events())
        self.calls = 0

    def __call__(self, _config: Config) -> MockProtectClient:
        self.calls += 1
        return self.client


RunCli = Callable[..., tuple[int, str, str, ClientFactory]]


class Recorder:
    """Stands in for a runner: records each call's arguments and returns 0."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> int:
        self.calls.append(args)
        return 0


@pytest.fixture
def run_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> RunCli:
    config = make_config()
    monkeypatch.setattr(cli, "load_config", lambda _path: config)

    def run(
        *args: str, factory: ClientFactory | None = None
    ) -> tuple[int, str, str, ClientFactory]:
        fake = factory or ClientFactory()
        monkeypatch.setattr(gateway_mod, "make_client", fake)
        code = cli.main(["check-protect", *args])
        out = capsys.readouterr()
        return code, out.out, out.err, fake

    return run


def test_cli_lists_the_events(run_cli: RunCli) -> None:
    code, out, err, fake = run_cli("--events", *WINDOW_ARGS, "--motion")
    assert (code, err) == (0, "")
    assert fake.calls == 1
    [call] = fake.client.events_raw_calls
    assert (call["start"], call["end"]) == (START, END)
    assert EventType.MOTION in call["types"]
    assert "(America/New_York), cameras: all" in out
    assert "Backyard (not configured)" in out
    assert out.splitlines()[-1] == "5 event(s): zone 1, line 1, loiter 1, motion 2"
    assert fake.client.closed


def test_cli_camera_filter_without_motion(run_cli: RunCli) -> None:
    code, out, _, fake = run_cli("--events", *WINDOW_ARGS, "--camera", "circle", "--camera", "gate")
    assert code == 0
    [call] = fake.client.events_raw_calls
    assert EventType.MOTION not in call["types"]
    assert "cameras: circle, gate, types: zone, line, loiter" in out
    # the mock does not filter by type, so motion events come back but are off-camera
    assert "ev-motion" not in out
    assert out.splitlines()[-1] == "3 event(s): zone 1, line 1, loiter 1"


def test_cli_listing_error_exits_1(run_cli: RunCli) -> None:
    factory = ClientFactory()
    factory.client.fail["get_events_raw"] = [NvrError("boom")]
    code, out, err, _ = run_cli("--events", *WINDOW_ARGS, factory=factory)
    assert code == 1
    assert "Protect events from" not in out  # (stdout holds only the JSON log lines)
    assert "protect-visits check-protect: listing Protect events failed" in err


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--from", "2026-12-17 13:00", "--to", "2026-12-17 13:00"), "--to must be after --from"),
        (("--from", "2026-12-17 13:00", "--to", "2026-12-17 12:00"), "--to must be after --from"),
        (("--from", "2026-12-17 07:00", "--to", "2026-12-17 13:01"), "longer than 6 hours"),
        (("--from", "yesterday", "--to", "2026-12-17 13:30"), "--from: 'yesterday' is not"),
        (("--from", "2026-12-17 13:00", "--to", "soon"), "--to: 'soon' is not"),
        (
            (*WINDOW_ARGS, "--camera", "nope"),
            "unknown camera key(s): nope (configured: gate, driveway, circle, porch, garage)",
        ),
        (("--from", "2026-12-17 13:00"), "--events needs --to"),
        (("--to", "2026-12-17 13:30"), "--events needs --from"),
        ((), "--events needs --from and --to"),
    ],
)
def test_cli_refuses_bad_arguments_before_any_protect_call(
    run_cli: RunCli, args: tuple[str, ...], message: str
) -> None:
    code, out, err, fake = run_cli("--events", *args)
    assert code == 2
    assert message in err
    assert out == ""
    assert fake.calls == 0
    assert fake.client.auth_calls == 0


def test_cli_six_hours_exactly_is_allowed(run_cli: RunCli) -> None:
    code, _, _, fake = run_cli("--events", "--from", "2026-12-17 07:00", "--to", "2026-12-17 13:00")
    assert code == 0 and fake.calls == 1


@pytest.mark.parametrize(
    "args",
    [
        WINDOW_ARGS,
        ("--from", "2026-12-17 13:00"),
        ("--to", "2026-12-17 13:30"),
        ("--camera", "gate"),
        ("--motion",),
    ],
)
def test_cli_event_options_without_events_are_a_usage_error(
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: tuple[str, ...],
) -> None:
    ran = Recorder()
    monkeypatch.setattr(check_mod, "run", ran)
    with pytest.raises(SystemExit) as exc_info:
        run_cli(*args)
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "only work with --events" in err
    assert ran.calls == []


def test_plain_check_protect_runs_its_usual_steps(
    run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran, listed = Recorder(), Recorder()
    monkeypatch.setattr(check_mod, "run", ran)
    monkeypatch.setattr(events_list_mod, "run", listed)
    code, _, _, _ = run_cli()
    assert code == 0
    assert len(ran.calls) == 1
    assert listed.calls == []


def test_plain_check_protect_report_is_unchanged(run_cli: RunCli) -> None:
    # The real check: login, cameras, mapping, last vehicle event, export (which
    # fails here with an empty clip); none of it lists loiter or motion events.
    factory = ClientFactory(MockProtectClient())
    code, out, _, _ = run_cli(factory=factory)
    assert code == 1
    assert "[ OK ] logged in as 'test-user'" in out
    assert "[ OK ] mapped 5 configured cameras" in out
    assert "[ OK ] last vehicle event" in out
    assert "[FAIL] export 10 s from 'gate'" in out
    [call] = factory.client.events_raw_calls
    assert call["types"] == SMART_DETECT_TYPES


def test_check_protect_help_lists_the_options(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["check-protect", "--help"])
    out = capsys.readouterr().out
    for option in ("--events", "--from", "--to", "--camera", "--motion"):
        assert option in out
