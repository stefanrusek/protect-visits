"""Sample config and visits for the C0 tests (importable by other tests too)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ulid import ULID

from protect_visits.config import Config, config_from_env
from protect_visits.models import Detection, PlateRead, Visit, VisitState
from protect_visits.visitfile import (
    SequencePlanEntry,
    VisitCamera,
    VisitOutputs,
    VisitRecord,
    VisitWindow,
)

BASE = datetime(2026, 12, 17, 14, 2, 3, 123456, tzinfo=UTC)

# The variables environment mode requires (spec 4.1.1), with test values.
REQUIRED_ENV: dict[str, str] = {
    "PV_PROTECT_USERNAME": "test-user",
    "PV_PROTECT_PASSWORD": "test-password",
    "PV_WEBHOOK_SECRET": "test-webhook-secret-0123456789abcdefghij",  # 40 characters
    "PV_CF_ACCESS_TEAM_DOMAIN": "test.cloudflareaccess.com",
    "PV_CF_ACCESS_AUD": "test-aud",
}

# The cameras the test world uses (fixtures, mocks, expected strings), pinned here so
# the tests do not depend on the production default ``DEFAULT_CAMERAS``.
TEST_CAMERAS = (
    "gate:Gate:outgoing:person,driveway:Driveway:incoming,circle:Circle,"
    "porch:Porch,garage:Garage:outgoing"
)


def make_config(**env_overrides: str) -> Config:
    """An environment-mode :class:`Config` from :data:`REQUIRED_ENV` plus ``env_overrides``.

    ``PV_CAMERAS`` defaults to :data:`TEST_CAMERAS` (an override wins).
    Does not read ``os.environ``. Example: ``make_config(PV_CAMERAS="gate:Gate")``.
    Paths are the fixed container paths; for a temporary data dir use
    ``cfg.model_copy(update={"paths": PathsConfig(data_dir=..., state_db=...)})``.
    """
    return config_from_env({**REQUIRED_ENV, "PV_CAMERAS": TEST_CAMERAS, **env_overrides})


def make_visit(
    start: datetime = BASE,
    *,
    visit_id: str | None = None,
    event_prefix: str = "ev",
    with_plates: bool = True,
    state: VisitState = VisitState.READY,
) -> Visit:
    s = start
    vid = visit_id or str(ULID.from_datetime(s))
    detections = [
        Detection(
            event_id=f"{event_prefix}-1",
            camera_key="gate",
            types=["vehicle", "licensePlate"],
            start=s,
            end=s + timedelta(seconds=8),
        ),
        Detection(
            event_id=f"{event_prefix}-2",
            camera_key="driveway",
            types=["vehicle"],
            start=s + timedelta(seconds=6),
            end=s + timedelta(seconds=15),
        ),
        Detection(
            event_id=f"{event_prefix}-3",
            camera_key="porch",
            types=["person"],
            start=s + timedelta(seconds=30),
            end=None,
        ),
        Detection(
            event_id=f"{event_prefix}-4",
            camera_key="gate",
            types=["vehicle"],
            start=s + timedelta(seconds=210, microseconds=1),
            end=s + timedelta(seconds=218),
        ),
    ]
    plates = (
        [
            PlateRead(
                plate="ABC123",
                raw="abc-123",
                camera_key="gate",
                event_id=f"{event_prefix}-1",
                at=s + timedelta(seconds=2),
                confidence=87,
                matched_name="UPS truck",
                direction_hint="outgoing",
            ),
            PlateRead(
                plate="XYZ789",
                raw="XYZ 789",
                camera_key="driveway",
                event_id=f"{event_prefix}-2",
                at=None,
                confidence=None,
                matched_name=None,
                direction_hint="incoming",
            ),
        ]
        if with_plates
        else []
    )
    return Visit(
        id=vid,
        state=state,
        opened_at=s,
        closed_at=s + timedelta(seconds=248),
        start=s,
        end=s + timedelta(seconds=218),
        capped=False,
        detections=detections,
        plates=plates,
        error=None,
    )


def make_record(visit: Visit) -> VisitRecord:
    w_start = visit.start - timedelta(seconds=5)
    w_end = (visit.end or visit.start) + timedelta(seconds=5)
    return VisitRecord(
        visit=visit,
        cameras=[
            VisitCamera(
                key="gate", name="Gate", clip="clips/gate.mp4", clip_start=w_start, clip_end=w_end
            ),
            VisitCamera(
                key="driveway",
                name="Driveway",
                clip="clips/driveway.mp4",
                clip_start=w_start,
                clip_end=w_end,
            ),
            VisitCamera(key="porch", name="Porch", clip=None, error="export refused"),
        ],
        outputs=VisitOutputs(),
        window=VisitWindow(start=w_start, end=w_end),
        sequence_plan=[
            SequencePlanEntry(
                camera_key="gate", start=w_start, end=visit.start + timedelta(seconds=6)
            ),
            SequencePlanEntry(
                camera_key="driveway", start=visit.start + timedelta(seconds=6), end=w_end
            ),
        ],
        rendered_at=w_end + timedelta(minutes=2),
        app_version="0.1.0",
    )
