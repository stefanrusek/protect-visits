"""Shared helpers for the C2 webhook tests (no tests of its own)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from c0_samples import REQUIRED_ENV, make_config
from protect_visits.config import Config
from protect_visits.models import DetectionSignal, ProtectCamera
from protect_visits.worker.webhook import CameraDirectory

SECRET = REQUIRED_ENV["PV_WEBHOOK_SECRET"]
HOOK = f"/hooks/protect/{SECRET}"
NOW = datetime(2026, 12, 17, 14, 0, 0, tzinfo=UTC)

# Protect's view: the five configured cameras plus one that is not in scope.
PROTECT_CAMERAS = [
    ProtectCamera(id="65a1000000000000000000a1", name="Gate"),
    ProtectCamera(id="65a1000000000000000000a2", name="Driveway"),
    ProtectCamera(id="65a1000000000000000000a3", name="Circle"),
    ProtectCamera(id="65a1000000000000000000a4", name="Porch"),
    ProtectCamera(id="65a1000000000000000000a5", name="Garage"),
    ProtectCamera(id="65a1000000000000000000ff", name="Backyard"),
]
GATE_ID = PROTECT_CAMERAS[0].id
DRIVEWAY_ID = PROTECT_CAMERAS[1].id
BACKYARD_ID = PROTECT_CAMERAS[5].id
GATE_MAC = "F4:E2:C6:00:00:A1"


def config() -> Config:
    return make_config()


def directory(cfg: Config | None = None) -> CameraDirectory:
    return CameraDirectory(
        cfg or config(), PROTECT_CAMERAS, aliases={GATE_MAC.replace(":", ""): GATE_ID}
    )


def example_payload(device: str = GATE_ID, event_id: str = "67b0c0ffee") -> dict[str, Any]:
    """The Alarm Manager example from spec 3.2."""
    return {
        "alarm": {
            "name": "protect-visits",
            "sources": [{"device": device, "type": "include"}],
            "conditions": [{"condition": {"source": "vehicle", "type": "is"}}],
            "triggers": [
                {
                    "device": device,
                    "eventId": event_id,
                    "key": "vehicle",
                    "zones": {"line": [], "loiter": [], "zone": [1]},
                }
            ],
        },
        "timestamp": 1739524761139,
    }


class ListSink:
    def __init__(self) -> None:
        self.signals: list[DetectionSignal] = []

    def __call__(self, signal: DetectionSignal) -> None:
        self.signals.append(signal)
