"""C3: the pure visit grouper (spec C3 rules 1-7, acceptance 1-7), in simulated time."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from ulid import ULID

from c0_samples import make_config
from protect_visits.config import Config
from protect_visits.grouper import Grouper, GrouperSnapshotError, default_visit_id, feed_all
from protect_visits.models import Detection, Visit, VisitState
from protect_visits.testing import ups_scenario

BASE = datetime(2026, 12, 17, 14, 0, 0, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return BASE + timedelta(seconds=seconds)


@dataclass(frozen=True)
class Spec:
    """A scripted detection in seconds from BASE (``end=None``: never ends)."""

    event_id: str
    camera: str
    start: float
    end: float | None
    types: tuple[str, ...] = ("vehicle",)

    def view(self, t: float) -> Detection:
        """The detection as Protect reports it at ``t`` (no end until it has ended)."""
        ended = self.end is not None and self.end <= t
        return Detection(
            event_id=self.event_id,
            camera_key=self.camera,
            types=list(self.types),
            start=at(self.start),
            end=at(self.end) if ended and self.end is not None else None,
        )

    def final(self) -> Detection:
        return self.view(float("inf"))


def ups_specs() -> list[Spec]:
    return [
        Spec(
            d.event_id or "",
            d.camera_key,
            (d.start - BASE).total_seconds(),
            None if d.end is None else (d.end - BASE).total_seconds(),
            tuple(d.types),
        )
        for d in ups_scenario(BASE)
    ]


def fixed_id(opened_at: datetime) -> str:
    """A deterministic visit id: a ULID whose random part is derived from its time."""
    ms = int(opened_at.timestamp() * 1000)
    return str(ULID.from_bytes(ms.to_bytes(6, "big") + ms.to_bytes(10, "big")))


def make_grouper(config: Config | None = None) -> Grouper:
    return Grouper(config or make_config(), new_id=fixed_id)


class Sim:
    """Feeds scripted detections second by second, as a perfect webhook plus poller would."""

    def __init__(self, grouper: Grouper, specs: Sequence[Spec]) -> None:
        self.grouper = grouper
        self.specs = list(specs)
        self.fed: dict[str, Detection] = {}
        self.closed: list[tuple[float, Visit]] = []

    def step(self, t: float) -> None:
        now = at(t)
        for spec in sorted(self.specs, key=lambda s: (s.start, s.event_id)):
            if spec.start > t:
                continue
            view = spec.view(t)
            if self.fed.get(spec.event_id) != view:
                self.fed[spec.event_id] = view
                self.grouper.on_detection(view, now)
        for visit in self.grouper.tick(now):
            self.closed.append((t, visit))

    def run(self, start: float, end: float, step: float = 1.0) -> list[tuple[float, Visit]]:
        t = start
        while t <= end:
            self.step(t)
            t += step
        return self.closed


def simulate(specs: Sequence[Spec], until: float, config: Config | None = None) -> list[Visit]:
    return [v for _, v in Sim(make_grouper(config), specs).run(0, until)]


def is_open(g: Grouper) -> bool:
    """Whether a visit is open (a call, so mypy does not narrow ``open_visit``)."""
    return g.open_visit is not None


def event_ids(visit: Visit) -> list[str]:
    return [d.event_id for d in visit.detections]


# -- acceptance 1: UPS ------------------------------------------------------------------


def test_ups_scenario_is_one_visit_closing_at_248s() -> None:
    sim = Sim(make_grouper(), ups_specs())
    sim.run(0, 247)
    assert sim.closed == []
    assert sim.grouper.open_visit is not None
    assert sim.grouper.open_visit.deadline == at(248)
    sim.run(248, 400)
    assert len(sim.closed) == 1
    t, visit = sim.closed[0]
    assert t == 248
    assert visit.closed_at == at(248)
    assert visit.state is VisitState.CLOSED
    assert event_ids(visit) == ["ups-1", "ups-2", "ups-3", "ups-4", "ups-5", "ups-6"]
    assert visit.detections == [s.final() for s in ups_specs()]
    assert visit.opened_at == at(0)
    assert visit.start == at(0)
    assert visit.end == at(218)
    assert visit.capped is False
    assert visit.plates == [] and visit.error is None
    assert sim.grouper.open_visit is None


def test_visit_ids_are_ulids_from_the_open_time() -> None:
    g = Grouper(make_config())
    g.on_detection(Spec("a", "gate", 0, 5).final(), at(6))
    [visit] = g.tick(at(100))
    ulid = ULID.from_str(visit.id)
    assert abs((ulid.datetime - at(0)).total_seconds()) < 0.002
    assert default_visit_id(at(0)) != default_visit_id(at(0))  # random part


# -- acceptance 2 and 3: splitting --------------------------------------------------------


def test_two_cars_two_minutes_apart_are_two_visits() -> None:
    specs = [Spec("a", "gate", 0, 10), Spec("b", "gate", 120, 130)]
    sim = Sim(make_grouper(), specs)
    closed = sim.run(0, 300)
    assert [(t, event_ids(v)) for t, v in closed] == [(40, ["a"]), (160, ["b"])]
    assert closed[0][1].id != closed[1][1].id


@pytest.mark.parametrize(("gap", "visits"), [(29, 1), (30, 2), (31, 2)])
def test_quiet_gap_joins_or_splits(gap: int, visits: int) -> None:
    specs = [Spec("a", "gate", 0, 10), Spec("b", "driveway", 10 + gap, 10 + gap + 5)]
    result = simulate(specs, 300)
    assert len(result) == visits
    if visits == 1:
        assert event_ids(result[0]) == ["a", "b"]
        assert result[0].end == at(10 + gap + 5)


def test_gap_split_also_holds_for_a_person_extension() -> None:
    specs = [
        Spec("a", "gate", 0, 10),
        Spec("p1", "porch", 39, 50, ("person",)),
        Spec("p2", "porch", 81, 90, ("person",)),  # 31 s after the last end: nothing open
    ]
    [visit] = simulate(specs, 300)
    assert event_ids(visit) == ["a", "p1"]


# -- acceptance 4: cap ---------------------------------------------------------------------


def test_cap_closes_at_15_minutes_and_blocks_the_capped_detection() -> None:
    specs = [Spec("long", "circle", 0, 1200), Spec("fresh", "gate", 960, 970)]
    sim = Sim(make_grouper(), specs)
    sim.run(0, 899)
    assert sim.closed == []
    sim.run(900, 1500)
    assert [t for t, _ in sim.closed] == [900, 1000]
    capped, fresh = (v for _, v in sim.closed)
    assert capped.capped is True
    assert capped.end == at(900)
    assert capped.closed_at == at(900)
    assert capped.detections == [Spec("long", "circle", 0, None).final()]  # still ongoing
    assert fresh.capped is False and event_ids(fresh) == ["fresh"]
    assert fresh.start == at(960) and fresh.end == at(970)


def test_after_a_cap_only_a_detection_starting_after_the_cap_time_opens() -> None:
    g = make_grouper()
    g.on_detection(Spec("long", "circle", 0, None).view(0), at(0))
    [capped] = g.tick(at(900))
    assert capped.capped
    # the capped detection's updates never open a visit
    g.on_detection(Spec("long", "circle", 0, 1000).final(), at(1001))
    # a detection that started before the cap (late) does not open one either
    g.on_detection(Spec("late", "gate", 890, 905).final(), at(906))
    # nor one starting exactly at the cap time
    g.on_detection(Spec("edge", "gate", 900, 910).final(), at(911))
    assert not is_open(g)
    assert g.tick(at(2000)) == []
    g.on_detection(Spec("after", "gate", 901, 911).view(912), at(912))
    assert is_open(g)
    [visit] = g.tick(at(2000))
    # the late detections that started within quiet_seconds of the new visit join it
    assert event_ids(visit) == ["late", "edge", "after"]
    assert visit.opened_at == at(901)
    assert visit.start == at(890)


def test_ongoing_visit_with_late_end_still_capped_when_deadline_is_after_cap() -> None:
    specs = [Spec("a", "gate", 0, 880)]  # deadline 910 > cap 900
    [visit] = simulate(specs, 1000)
    assert visit.capped and visit.end == at(900) and visit.detections[0].end == at(880)


# -- acceptance 5: person detections ----------------------------------------------------------


def test_person_alone_at_the_porch_opens_nothing() -> None:
    assert simulate([Spec("p", "porch", 0, 20, ("person",))], 300) == []


def test_person_alone_at_the_gate_opens_a_visit() -> None:
    [visit] = simulate([Spec("p", "gate", 0, 20, ("person",))], 300)
    assert event_ids(visit) == ["p"]


@pytest.mark.parametrize("camera", ["gate", "driveway", "circle", "porch", "garage"])
def test_person_on_any_camera_extends_an_open_visit(camera: str) -> None:
    specs = [Spec("car", "driveway", 0, 10), Spec("p", camera, 20, 100, ("person",))]
    [visit] = simulate(specs, 300)
    assert event_ids(visit) == ["car", "p"]
    assert visit.end == at(100)


def test_other_types_never_open_or_extend() -> None:
    specs = [Spec("car", "gate", 0, 10), Spec("dog", "porch", 20, 100, ("animal",))]
    [visit] = simulate(specs, 300)
    assert event_ids(visit) == ["car"]
    assert simulate([Spec("dog", "gate", 0, 10, ("animal",))], 300) == []


def test_start_types_are_configurable() -> None:
    cfg = make_config(PV_VISIT_START_TYPES="vehicle,animal")
    [visit] = simulate([Spec("dog", "porch", 0, 10, ("animal",))], 300, cfg)
    assert event_ids(visit) == ["dog"]


def test_out_of_scope_camera_is_ignored() -> None:
    assert simulate([Spec("x", "backyard", 0, 10)], 300) == []


def test_person_just_before_the_car_is_part_of_the_visit() -> None:
    specs = [Spec("p", "porch", 0, 60, ("person",)), Spec("car", "gate", 20, 30)]
    [visit] = simulate(specs, 300)
    assert event_ids(visit) == ["p", "car"]
    assert visit.opened_at == at(20) and visit.start == at(0) and visit.end == at(60)


def test_detection_starting_before_opened_at_minus_quiet_is_not_added() -> None:
    g = make_grouper()
    g.on_detection(Spec("car", "gate", 100, 110).final(), at(111))
    g.on_detection(Spec("p", "porch", 60, 200, ("person",)).view(150), at(150))
    [visit] = g.tick(at(500))
    assert event_ids(visit) == ["car"]


# -- acceptance 6: duplicates ------------------------------------------------------------------


def test_duplicate_event_ids_are_ignored() -> None:
    g = make_grouper()
    d = Spec("a", "gate", 0, 10).view(5)
    for _ in range(3):
        g.on_detection(d, at(5))
    assert g.open_visit is not None and g.open_visit.detection_count == 1
    g.on_detection(Spec("a", "gate", 0, 10).final(), at(10))
    g.on_detection(Spec("a", "gate", 0, 10).final(), at(11))
    [visit] = g.tick(at(40))
    assert visit.detections == [Spec("a", "gate", 0, 10).final()]
    # the same event again after the visit closed opens nothing
    g.on_detection(Spec("a", "gate", 0, 10).final(), at(60))
    assert not is_open(g) and g.tick(at(200)) == []
    assert g.knows("a")


def test_simulation_with_every_signal_repeated_is_unchanged() -> None:
    specs = ups_specs()
    plain = Sim(make_grouper(), specs)
    plain.run(0, 400)
    noisy = Sim(make_grouper(), specs)
    for t in range(0, 401):
        noisy.step(t)
        noisy.fed.clear()  # feed every visible detection again next step
    assert [v for _, v in noisy.closed] == [v for _, v in plain.closed]


# -- acceptance 7: snapshot and restore ------------------------------------------------------------


@pytest.mark.parametrize("cut", [0, 7, 15, 100, 205, 215, 230, 247, 248, 300])
def test_restore_mid_visit_matches_an_uninterrupted_run(cut: int) -> None:
    specs = ups_specs() + [Spec("later", "gate", 400, 410)]
    reference = Sim(make_grouper(), specs).run(0, 600)

    first = Sim(make_grouper(), specs)
    first.run(0, cut)
    snapshot = json.loads(json.dumps(first.grouper.snapshot()))

    restored = make_grouper()
    restored.restore(snapshot)
    second = Sim(restored, specs)
    second.fed = dict(first.fed)
    second.closed = list(first.closed)
    second.run(cut + 1, 600)
    assert second.closed == reference
    assert len(reference) == 2


def test_snapshot_round_trips_and_is_json() -> None:
    g = make_grouper()
    g.on_detection(Spec("p", "porch", 0, None, ("person",)).view(0), at(0))
    g.on_detection(Spec("a", "gate", 5, None).view(5), at(5))
    g.on_detection(Spec("b", "circle", 10, 20).final(), at(21))
    snap = g.snapshot()
    text = json.dumps(snap)
    other = make_grouper()
    other.restore(json.loads(text))
    assert other.snapshot() == snap
    assert other.ongoing_event_ids() == ["p", "a"]


def test_snapshot_keeps_closed_but_not_ticked_visits() -> None:
    g = make_grouper()
    g.on_detection(Spec("a", "gate", 0, 10).final(), at(11))
    g.on_detection(Spec("b", "gate", 200, 210).view(200), at(200))  # closes "a" in event time
    assert g.has_pending_closed
    other = make_grouper()
    other.restore(json.loads(json.dumps(g.snapshot())))
    closed = other.tick(at(201))
    assert [event_ids(v) for v in closed] == [["a"]]
    assert other.open_visit is not None


def test_restore_rejects_garbage() -> None:
    g = make_grouper()
    with pytest.raises(GrouperSnapshotError):
        g.restore({"version": 99})
    with pytest.raises(GrouperSnapshotError):
        g.restore({"version": 1, "open": {"id": "x"}})


# -- late and batched detections (reconciler) -----------------------------------------------------


def test_missed_opener_found_later_lands_in_the_visit_and_moves_opened_at() -> None:
    specs = ups_specs()
    reference = simulate(specs, 400)
    g = make_grouper()
    sim = Sim(g, [s for s in specs if s.event_id != "ups-1"])
    sim.run(0, 59)
    assert g.open_visit is not None and g.open_visit.opened_at == at(6)
    g.on_detection(specs[0].final(), at(60))  # the reconciler finds the gate event
    assert g.open_visit is not None and g.open_visit.opened_at == at(0)
    sim.run(60, 400)
    [visit] = [v for _, v in sim.closed]
    assert visit.model_dump(exclude={"id"}) == reference[0].model_dump(exclude={"id"})


def test_a_batch_fed_long_after_the_fact_groups_like_real_time() -> None:
    specs = ups_specs() + [Spec("b", "gate", 400, 410), Spec("c", "driveway", 430, 435)]
    g = make_grouper()
    feed_all(g, [s.final() for s in specs], at(1000))
    visits = g.tick(at(1000))
    assert [event_ids(v) for v in visits] == [
        ["ups-1", "ups-2", "ups-3", "ups-4", "ups-5", "ups-6"],
        ["b", "c"],
    ]
    assert all(v.closed_at == at(1000) for v in visits)
    assert [v.end for v in visits] == [at(218), at(435)]


def test_close_due_reports_only_normal_closes() -> None:
    g = make_grouper()
    g.on_detection(Spec("a", "gate", 0, 10).final(), at(11))
    assert not g.close_due(at(39))
    assert g.close_due(at(40))
    g2 = make_grouper()
    g2.on_detection(Spec("a", "gate", 0, None).view(0), at(0))
    assert not g2.close_due(at(1000))
    assert g2.ongoing_event_ids() == ["a"]


def test_memory_of_grouped_events_is_pruned() -> None:
    g = Grouper(make_config(), memory_seconds=600)
    g.on_detection(Spec("a", "gate", 0, 10).final(), at(11))
    g.tick(at(40))
    assert g.knows("a")
    g.tick(at(639))
    assert g.knows("a")
    g.tick(at(641))
    assert not g.knows("a")
