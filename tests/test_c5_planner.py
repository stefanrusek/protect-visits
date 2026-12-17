"""C5 sequence planner: table-driven tests of ``plan_sequence`` and its helpers.

Times in the tables are seconds relative to ``T0``. Unless a case says otherwise
the window is exactly the given span and the defaults apply
(min_shot 2 s, gap_hold 2 s, gap_skip 3 s).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from c0_samples import make_config
from protect_visits.models import Detection
from protect_visits.planner import (
    PlannerParams,
    Shot,
    output_duration,
    output_offsets,
    plan_sequence,
    shots_from_plan,
    shots_to_plan,
)
from protect_visits.visitfile import SequencePlanEntry, VisitWindow

T0 = datetime(2026, 12, 17, 15, 0, 0, tzinfo=UTC)

# Camera order as configured by default (PV_CAMERAS position).
ORDER = {"gate": 1, "driveway": 2, "circle": 3, "porch": 4, "garage": 5}

D = tuple[str, float, float | None]  # (camera, start, end or None)
S = tuple[str, float, float]  # expected shot (camera, start, end)


def t(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def det(camera: str, start: float, end: float | None, n: int) -> Detection:
    return Detection(
        event_id=f"ev-{n}",
        camera_key=camera,
        types=["vehicle"],
        start=t(start),
        end=None if end is None else t(end),
    )


def dets(spec: Sequence[D]) -> list[Detection]:
    return [det(c, s, e, i) for i, (c, s, e) in enumerate(spec)]


def window(start: float, end: float) -> VisitWindow:
    return VisitWindow(start=t(start), end=t(end))


def as_table(shots: list[Shot]) -> list[S]:
    return [
        (s.camera_key, (s.start - T0).total_seconds(), (s.end - T0).total_seconds()) for s in shots
    ]


def check_invariants(shots: list[Shot], detections: list[Detection], win: VisitWindow) -> None:
    """Acceptance 5: contiguous in output time, no overlap, every camera has a clip."""
    cams_with_clip = {d.camera_key for d in detections}
    offsets = output_offsets(shots)
    assert len(offsets) == len(shots)
    running = timedelta(0)
    for i, shot in enumerate(shots):
        assert shot.camera_key in cams_with_clip
        assert win.start <= shot.start < shot.end <= win.end
        assert offsets[i] == running  # each shot starts where the previous ended
        running += shot.duration
        if i:
            prev = shots[i - 1]
            assert shot.start >= prev.end  # source time never goes back: no overlap
            if shot.start == prev.end:
                assert shot.camera_key != prev.camera_key  # contiguous shots are merged
    assert output_duration(shots) == running
    if shots:
        assert shots[0].start == win.start


# -- the UPS scenario (C3 acceptance 1) ---------------------------------------
#
# C3 gives every detection time. The visit runs 0-218 s (latest detection end),
# so with the default 5 s pre/post roll the window is -5..223 s.
UPS: list[D] = [
    ("gate", 0, 8),
    ("driveway", 6, 15),
    ("circle", 14, 200),  # parked
    ("porch", 30, 150),  # person at the door
    ("driveway", 205, 212),
    ("gate", 210, 218),
]
UPS_SHOTS: list[S] = [
    ("gate", -5, 6),  # pre-roll on the first camera to become active
    ("driveway", 6, 14),
    ("circle", 14, 30),
    ("porch", 30, 150),  # parked-truck stretch shown on the porch while the person is there
    ("circle", 150, 202),  # 5 s idle gap 200-205 > gap_skip: hold 2 s, cut 3 s
    ("driveway", 205, 210),
    ("gate", 210, 220),  # tail idle 218-223: hold 2 s
]


@dataclass(frozen=True)
class Case:
    name: str
    detections: list[D]
    win: tuple[float, float]
    expected: list[S]
    params: dict[str, float] = field(default_factory=dict)
    order: dict[str, int] = field(default_factory=lambda: dict(ORDER))


CASES: list[Case] = [
    # Acceptance 1
    Case("ups_scenario", UPS, (-5, 223), UPS_SHOTS),
    # Acceptance 2: overlapping detections switch to the newer camera
    Case(
        "overlap_switches_to_newer",
        [("gate", 0, 20), ("driveway", 5, 20)],
        (0, 20),
        [("gate", 0, 5), ("driveway", 5, 20)],
    ),
    Case(
        "newer_ends_first_returns_to_older",
        [("gate", 0, 30), ("driveway", 10, 15)],
        (0, 30),
        [("gate", 0, 10), ("driveway", 10, 15), ("gate", 15, 30)],
    ),
    # Acceptance 3: a 1-second flicker on another camera is absorbed
    Case(
        "flicker_absorbed",
        [("gate", 0, 20), ("driveway", 10, 11)],
        (0, 20),
        [("gate", 0, 20)],
    ),
    Case(
        "two_flickers_absorbed_and_merged",
        [("gate", 0, 20), ("driveway", 10, 11), ("circle", 11, 12)],
        (0, 20),
        [("gate", 0, 20)],
    ),
    Case(
        "flicker_kept_when_min_shot_zero",
        [("gate", 0, 20), ("driveway", 10, 11)],
        (0, 20),
        [("gate", 0, 10), ("driveway", 10, 11), ("gate", 11, 20)],
        params={"min_shot_seconds": 0},
    ),
    # Acceptance 4: a 60-second idle gap is shortened to gap_hold_seconds
    Case(
        "long_idle_gap_cut",
        [("gate", 0, 10), ("porch", 70, 80)],
        (0, 80),
        [("gate", 0, 12), ("porch", 70, 80)],
    ),
    Case(
        "long_gap_same_camera_both_sides",
        [("gate", 0, 10), ("gate", 70, 80)],
        (0, 80),
        [("gate", 0, 12), ("gate", 70, 80)],
    ),
    # Gap boundaries
    Case(
        "gap_exactly_gap_skip_kept_whole",
        [("gate", 0, 10), ("driveway", 13, 20)],
        (0, 20),
        [("gate", 0, 13), ("driveway", 13, 20)],
    ),
    Case(
        "gap_just_over_gap_skip_cut",
        [("gate", 0, 10), ("driveway", 13.5, 20)],
        (0, 20),
        [("gate", 0, 12), ("driveway", 13.5, 20)],
    ),
    Case(
        "trailing_idle_gap_held",
        [("gate", 0, 10)],
        (0, 20),
        [("gate", 0, 12)],
    ),
    Case(
        "trailing_idle_shorter_than_hold",
        [("gate", 0, 10)],
        (0, 11),
        [("gate", 0, 11)],
    ),
    Case(
        "trailing_idle_with_zero_hold",
        [("gate", 0, 10), ("driveway", 20, 30)],
        (0, 40),
        [("gate", 0, 10), ("driveway", 20, 30)],
        params={"gap_hold_seconds": 0},
    ),
    Case(
        "leading_idle_not_cut",
        [("driveway", 30, 40)],
        (0, 40),
        [("driveway", 0, 40)],
    ),
    # Single camera
    Case(
        "single_camera_with_pre_and_post_roll",
        [("gate", 5, 15)],
        (0, 20),
        [("gate", 0, 17)],
    ),
    Case(
        "single_camera_two_overlapping_detections",
        [("gate", 0, 10), ("gate", 5, 15)],
        (0, 15),
        [("gate", 0, 15)],
    ),
    # Ties
    Case(
        "identical_starts_break_by_order",
        [("porch", 0, 10), ("driveway", 0, 10), ("circle", 0, 10)],
        (0, 10),
        [("driveway", 0, 10)],
    ),
    Case(
        "camera_missing_from_order_ranks_last",
        [("shed", 0, 10), ("porch", 0, 10)],
        (0, 10),
        [("porch", 0, 10)],
    ),
    Case(
        "no_order_breaks_by_key",
        [("porch", 0, 10), ("circle", 0, 10)],
        (0, 10),
        [("circle", 0, 10)],
        order={},
    ),
    # Detections outside or across the window
    Case(
        "detection_before_window_is_clipped",
        [("gate", -10, 5), ("driveway", 3, 10)],
        (0, 10),
        [("gate", 0, 3), ("driveway", 3, 10)],
    ),
    Case(
        "real_start_not_clipped_start_decides",
        # Both clip to 0; gate has the lower order but driveway started later.
        [("gate", -10, 10), ("driveway", 0, 10)],
        (0, 10),
        [("driveway", 0, 10)],
    ),
    Case(
        "detection_after_window_ignored",
        [("gate", 0, 10), ("driveway", 15, 20)],
        (0, 10),
        [("gate", 0, 10)],
    ),
    Case(
        "ongoing_detection_runs_to_window_end",
        [("gate", 0, 5), ("driveway", 2, None)],
        (0, 10),
        [("gate", 0, 2), ("driveway", 2, 10)],
    ),
    # Short shots
    Case(
        "first_shot_short_absorbed_into_next",
        [("gate", 0, 1), ("driveway", 1, 20)],
        (0, 20),
        [("driveway", 0, 20)],
    ),
    Case(
        "first_shot_long_enough_with_pre_roll_kept",
        # gate is active only 1 s but holds 5 s of pre-roll: 6 s on screen.
        [("gate", 5, 6), ("driveway", 6, 20)],
        (0, 20),
        [("gate", 0, 6), ("driveway", 6, 20)],
    ),
    Case(
        "held_gap_counts_toward_min_shot",
        [("gate", 0, 10), ("driveway", 10, 11), ("circle", 71, 90)],
        (0, 90),
        [("gate", 0, 10), ("driveway", 10, 13), ("circle", 71, 90)],
    ),
    Case(
        "short_first_shot_after_cut_absorbed_into_next",
        [("gate", 0, 10), ("driveway", 70, 71), ("circle", 71, 90)],
        (0, 90),
        [("gate", 0, 12), ("circle", 70, 90)],
    ),
    Case(
        "lone_short_shot_after_cut_kept",
        [("gate", 0, 10), ("driveway", 70, 70.5)],
        (0, 70.5),
        [("gate", 0, 12), ("driveway", 70, 70.5)],
    ),
    Case(
        "whole_plan_shorter_than_min_shot",
        [("gate", 0, 1)],
        (0, 1),
        [("gate", 0, 1)],
    ),
    # Empty results
    Case("zero_length_window", [("gate", 0, 10)], (5, 5), []),
    Case("reversed_window", [("gate", 0, 10)], (10, 5), []),
    Case("no_detections", [], (0, 10), []),
    Case("zero_length_detection_only", [("gate", 5, 5)], (0, 10), []),
]


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_plan_sequence(case: Case) -> None:
    detections = dets(case.detections)
    win = window(*case.win)
    params = PlannerParams(camera_order=case.order, **case.params)
    shots = plan_sequence(detections, win, params)
    assert as_table(shots) == case.expected
    check_invariants(shots, detections, win)


def test_ups_camera_order_and_duration() -> None:
    """Acceptance 1 stated as in the spec, plus the output length after the cuts."""
    shots = plan_sequence(dets(UPS), window(-5, 223), PlannerParams(camera_order=ORDER))
    assert [s.camera_key for s in shots] == [
        "gate",
        "driveway",
        "circle",
        "porch",
        "circle",
        "driveway",
        "gate",
    ]
    # 228 s window minus 3 s cut from the 200-205 gap and 3 s from the 5 s tail.
    assert output_duration(shots) == timedelta(seconds=222)


def test_long_gap_output_duration_reflects_cut() -> None:
    """Acceptance 4: a 60 s gap becomes gap_hold_seconds in the output."""
    shots = plan_sequence(
        dets([("gate", 0, 10), ("porch", 70, 80)]),
        window(0, 80),
        PlannerParams(camera_order=ORDER),
    )
    assert output_duration(shots) == timedelta(seconds=10 + 2 + 10)
    assert output_offsets(shots) == [timedelta(0), timedelta(seconds=12)]


def test_params_change_gap_handling() -> None:
    """A longer gap_skip keeps the 60 s gap; a longer hold keeps more of it."""
    spec = [("gate", 0.0, 10.0), ("porch", 70.0, 80.0)]
    kept = plan_sequence(dets(spec), window(0, 80), PlannerParams(gap_skip_seconds=60))
    assert as_table(kept) == [("gate", 0, 70), ("porch", 70, 80)]
    held = plan_sequence(dets(spec), window(0, 80), PlannerParams(gap_hold_seconds=5))
    assert as_table(held) == [("gate", 0, 15), ("porch", 70, 80)]


def test_input_order_does_not_matter() -> None:
    forward = dets(UPS)
    params = PlannerParams(camera_order=ORDER)
    assert plan_sequence(list(reversed(forward)), window(-5, 223), params) == plan_sequence(
        forward, window(-5, 223), params
    )


def test_output_helpers_empty() -> None:
    assert output_duration([]) == timedelta(0)
    assert output_offsets([]) == []


def test_plan_entries_round_trip() -> None:
    shots = plan_sequence(dets(UPS), window(-5, 223), PlannerParams(camera_order=ORDER))
    entries = shots_to_plan(shots)
    assert all(isinstance(e, SequencePlanEntry) for e in entries)
    assert [(e.camera_key, e.start, e.end) for e in entries] == [
        (s.camera_key, s.start, s.end) for s in shots
    ]
    dumped = [e.model_dump(mode="json") for e in entries]
    reloaded = [SequencePlanEntry.model_validate(d) for d in dumped]
    assert shots_from_plan(reloaded) == shots
    assert dumped[0]["start"].endswith("Z")


def test_shot_validation() -> None:
    with pytest.raises(ValueError, match="end > start"):
        Shot("gate", t(5), t(5))
    with pytest.raises(ValueError, match="naive"):
        Shot("gate", datetime(2026, 1, 1), datetime(2026, 1, 2))
    assert Shot("gate", t(0), t(2.5)).duration == timedelta(seconds=2.5)


@pytest.mark.parametrize("name", ["min_shot_seconds", "gap_hold_seconds", "gap_skip_seconds"])
@pytest.mark.parametrize("value", [-1.0, float("nan")])
def test_params_reject_bad_values(name: str, value: float) -> None:
    with pytest.raises(ValueError, match=name):
        PlannerParams(camera_order={}, **{name: value})


def test_params_are_immutable_and_copied() -> None:
    order = {"gate": 1}
    params = PlannerParams(camera_order=order)
    order["gate"] = 9
    assert params.camera_order["gate"] == 1
    with pytest.raises(TypeError):
        params.camera_order["gate"] = 2  # type: ignore[index]


def test_params_from_config() -> None:
    config = make_config(
        PV_MIN_SHOT_SECONDS="1.5", PV_GAP_HOLD_SECONDS="2.5", PV_GAP_SKIP_SECONDS="4"
    )
    params = PlannerParams.from_config(config)
    assert params.min_shot_seconds == 1.5
    assert params.gap_hold_seconds == 2.5
    assert params.gap_skip_seconds == 4.0
    assert dict(params.camera_order) == ORDER
