"""C6 renderer: pure helpers (layout, poster time, plates, clock offsets)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from protect_visits.models import Detection, PlateRead
from protect_visits.renderer import (
    Cell,
    fit_rect,
    grid_dimensions,
    grid_layout,
    plate_labels,
    poster_offset,
    top_bar_height,
)
from protect_visits.renderer import _offset_spans as offset_spans
from protect_visits.visitfile import VisitWindow

BASE = datetime(2026, 12, 17, 14, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("count", "expected"),
    [(1, (1, 1)), (2, (2, 1)), (3, (2, 2)), (4, (2, 2)), (5, (3, 2)), (6, (3, 2)), (7, (3, 3))],
)
def test_grid_dimensions(count: int, expected: tuple[int, int]) -> None:
    assert grid_dimensions(count) == expected


def test_grid_dimensions_rejects_zero() -> None:
    with pytest.raises(ValueError):
        grid_dimensions(0)


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5, 6])
def test_grid_layout_cells_tile_the_area(count: int) -> None:
    layout = grid_layout(count, 1920, 1080)
    assert (layout.width, layout.height) == (1920, 1080)
    assert layout.bar_height == top_bar_height(1080) == 54
    assert len(layout.cells) == layout.columns * layout.rows >= count
    assert sum(c.w * c.h for c in layout.cells) == 1920 * (1080 - layout.bar_height)
    widths = {c.w for c in layout.cells}
    heights = {c.h for c in layout.cells}
    assert max(widths) - min(widths) <= 1 and max(heights) - min(heights) <= 1
    assert all(c.y >= layout.bar_height for c in layout.cells)


def test_grid_layout_rounds_to_even() -> None:
    layout = grid_layout(2, 481, 271)
    assert (layout.width, layout.height) == (480, 270)


def test_fit_rect_keeps_aspect() -> None:
    assert fit_rect(320, 180, Cell(0, 0, 320, 360)) == (0.0, 90.0, 320.0, 180.0)
    x, y, w, h = fit_rect(1920, 1080, Cell(100, 50, 400, 400))
    assert w == 400 and h == pytest.approx(225) and x == 100 and y == pytest.approx(137.5)


def _det(cam: str, start: float, end: float | None, ev: str) -> Detection:
    return Detection(
        event_id=ev,
        camera_key=cam,
        types=["vehicle"],
        start=BASE + timedelta(seconds=start),
        end=None if end is None else BASE + timedelta(seconds=end),
    )


def test_poster_offset_is_midpoint_of_first_detection() -> None:
    window = VisitWindow(start=BASE - timedelta(seconds=5), end=BASE + timedelta(seconds=40))
    dets = [_det("driveway", 6, 15, "b"), _det("gate", 0, 8, "a")]
    assert poster_offset(dets, window) == pytest.approx(9.0)  # 5 s pre-roll + 4 s


def test_poster_offset_open_ended_and_clipped() -> None:
    window = VisitWindow(start=BASE, end=BASE + timedelta(seconds=20))
    assert poster_offset([_det("gate", 10, None, "a")], window) == pytest.approx(15.0)
    assert poster_offset([_det("gate", -10, 4, "a")], window) == pytest.approx(2.0)
    assert poster_offset([], window) == pytest.approx(10.0)
    # Never the very end of the window.
    assert poster_offset([_det("gate", 30, 40, "a")], window) < 20.0


def test_plate_labels_dedupes_in_order() -> None:
    read = PlateRead(
        plate="XYZ789",
        raw="xyz 789",
        camera_key="gate",
        event_id="e",
        at=None,
        confidence=None,
        matched_name=None,
        direction_hint="unknown",
    )
    assert plate_labels(["ABC123", read, " ABC123 ", "", read]) == ["ABC123", "XYZ789"]


def test_offset_spans_constant() -> None:
    spans = offset_spans(BASE, 600.0, ZoneInfo("America/New_York"))
    assert len(spans) == 1
    assert spans[0].offset == -5 * 3600 and spans[0].abbrev == "EST"


def test_offset_spans_split_at_dst_end() -> None:
    # 2026-11-01 06:00:00 UTC: 02:00 EDT becomes 01:00 EST.
    start = datetime(2026, 11, 1, 5, 58, 30, tzinfo=UTC)
    spans = offset_spans(start, 180.0, ZoneInfo("America/New_York"))
    assert [(s.offset, s.abbrev) for s in spans] == [(-4 * 3600, "EDT"), (-5 * 3600, "EST")]
    assert spans[0].a == 0.0 and spans[1].b == 180.0
    assert spans[0].b == pytest.approx(90.0, abs=0.002) and spans[1].a == spans[0].b


def test_offset_spans_split_at_dst_start() -> None:
    # 2026-03-08 07:00:00 UTC: 02:00 EST becomes 03:00 EDT.
    start = datetime(2026, 3, 8, 6, 59, 0, tzinfo=UTC)
    spans = offset_spans(start, 120.0, ZoneInfo("America/New_York"))
    assert [s.abbrev for s in spans] == ["EST", "EDT"]
    assert spans[0].b == pytest.approx(60.0, abs=0.002)
