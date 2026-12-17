"""Fake Protect mode for the CI smoke test (TEST ONLY; chunk C7, used by C11).

When ``PV_FAKE_PROTECT=1`` the worker uses
:class:`~protect_visits.testing.FakeProtectGateway` instead of the real
``UiprotectGateway``: no UNVR is contacted, clips are synthetic ffmpeg
``testsrc`` videos. The worker logs a loud warning at startup and ``/healthz``
shows ``"fake_protect": true`` and a ``fake`` section. Never set it in
production; ``docker-compose.yml`` does not pass it.

Variables (read from the environment, only in fake mode):

=================================  =========  ==============================================
``PV_FAKE_PROTECT``                unset      ``1``/``true``/``yes`` turns fake mode on
``PV_FAKE_SCENARIO``               ``ups``    ``ups`` (spec C3 test 1, six detections on
                                              gate, driveway, circle, porch) or ``single``
                                              (one 10 s gate vehicle, plate ``ABC 123``)
``PV_FAKE_TIME_SCALE``             ``0.1``    scenario times are multiplied by this
                                              (``0.1``: the 218 s UPS visit lasts 21.8 s)
``PV_FAKE_START_DELAY_SECONDS``    ``5``      the scenario starts this long after the worker
                                              starts (negative: in the past)
``PV_FAKE_CLIP_WIDTH`` / ``_HEIGHT``  320/180  size of the synthetic exported clips
``PV_FAKE_CLIP_FPS``               ``5``      frame rate of the synthetic clips
=================================  =========  ==============================================

The scenario needs ``PV_CAMERAS`` to contain the keys it uses (the default
cameras do). Timing, settle and render sizes come from the normal ``PV_*``
settings.

Smoke-test recipe
-----------------
1. Start ``worker`` and ``web`` with the usual required variables (dummy Protect
   credentials are fine), ``PV_FAKE_PROTECT=1``, ``PV_CF_ACCESS_ENFORCE=false``
   and fast settings, for example::

       PV_FAKE_PROTECT=1  PV_FAKE_TIME_SCALE=0.1  PV_FAKE_START_DELAY_SECONDS=5
       PV_VISIT_QUIET_SECONDS=3  PV_EXPORT_SETTLE_SECONDS=1
       PV_EXPORT_PRE_ROLL_SECONDS=1  PV_EXPORT_POST_ROLL_SECONDS=1
       PV_RECONCILE_SECONDS=3600  PV_EVENT_POLL_SECONDS=1
       PV_RENDER_WIDTH=320  PV_RENDER_HEIGHT=180  PV_RENDER_FPS=5

   ``PV_RECONCILE_SECONDS=3600`` keeps the periodic reconciler from finding the
   scripted events by itself (it runs once at startup, before the scenario
   starts), so the visit only appears if the webhook path works.
2. Wait for ``GET http://<worker>:8080/healthz`` to answer 200.
3. Post the scenario's webhooks. Inside the worker container::

       python -m protect_visits.worker.fake post-webhooks

   (defaults: ``--url http://127.0.0.1:8080``, secret from ``PV_WEBHOOK_SECRET``).
   It reads ``fake.webhooks`` from ``/healthz``; each entry has ``event_id``,
   ``post_after`` (ISO time when Protect "has" the event) and ``payload`` (the
   Alarm Manager JSON, built with :func:`protect_visits.testing.webhook_payload`).
   It waits until each ``post_after`` and POSTs ``payload`` to
   ``/hooks/protect/<secret>``, expecting ``204``; it exits 0 when all were
   accepted. Posting only the first (``ups-1``) webhook is normally enough: the
   worker finds the others itself right before the visit would close.
4. Expect one visit (UPS: detections ``ups-1`` .. ``ups-6``, cameras gate,
   driveway, circle, porch, plate ``ABC123``) to reach state ``ready`` via the
   web API (``GET /api/visits``) about ``delay + 21.8 s + quiet + settle +
   render`` after start (well under 60 s with the settings above).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..config import Config, ConfigError
from ..testing import (
    DEFAULT_FONT,
    FakeProtectGateway,
    ScriptedDetection,
    ScriptedPlate,
    ups_scenario,
)
from ..timeutil import parse_iso, to_iso_z, utc_now

__all__ = [
    "FAKE_ENV",
    "SCENARIOS",
    "FakeSetup",
    "build_fake_setup",
    "fake_mode_enabled",
    "main",
    "post_webhooks",
    "scale_scenario",
]

FAKE_ENV = "PV_FAKE_PROTECT"
SCENARIO_ENV = "PV_FAKE_SCENARIO"
TIME_SCALE_ENV = "PV_FAKE_TIME_SCALE"
START_DELAY_ENV = "PV_FAKE_START_DELAY_SECONDS"
CLIP_WIDTH_ENV = "PV_FAKE_CLIP_WIDTH"
CLIP_HEIGHT_ENV = "PV_FAKE_CLIP_HEIGHT"
CLIP_FPS_ENV = "PV_FAKE_CLIP_FPS"

_TRUE = frozenset({"1", "true", "yes"})
_FALSE = frozenset({"", "0", "false", "no"})


def fake_mode_enabled(env: Mapping[str, str]) -> bool:
    """Whether ``PV_FAKE_PROTECT`` turns fake mode on (``ConfigError`` for a bad value)."""
    value = env.get(FAKE_ENV, "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{FAKE_ENV}: must be true/false/1/0/yes/no, got {value!r}")


def _single_scenario(base: datetime) -> list[ScriptedDetection]:
    return [
        ScriptedDetection(
            "gate",
            base,
            base + timedelta(seconds=10),
            ("vehicle", "licensePlate"),
            event_id="single-1",
            plates=[ScriptedPlate("ABC 123", confidence=85, at_offset_seconds=2)],
        )
    ]


SCENARIOS = {"ups": ups_scenario, "single": _single_scenario}


def scale_scenario(
    detections: Sequence[ScriptedDetection], base: datetime, scale: float
) -> list[ScriptedDetection]:
    """Copies of ``detections`` with every time (and plate offset) relative to ``base``
    multiplied by ``scale``."""

    def at(t: datetime) -> datetime:
        return base + (t - base) * scale

    out: list[ScriptedDetection] = []
    for d in detections:
        plates = [
            dataclasses.replace(
                p if isinstance(p, ScriptedPlate) else ScriptedPlate(p),
                at_offset_seconds=(p.at_offset_seconds if isinstance(p, ScriptedPlate) else 0.0)
                * scale,
            )
            for p in d.plates
        ]
        out.append(
            dataclasses.replace(
                d,
                start=at(d.start),
                end=None if d.end is None else at(d.end),
                plates=plates,
                visible_after_seconds=d.visible_after_seconds * scale,
            )
        )
    return out


@dataclass
class FakeSetup:
    gateway: FakeProtectGateway
    scenario: str
    base: datetime
    time_scale: float
    detections: list[ScriptedDetection] = field(default_factory=list)

    def info(self) -> dict[str, object]:
        """The ``fake`` section of ``/healthz`` (what a smoke test needs to post webhooks)."""
        events: list[dict[str, object]] = []
        webhooks: list[dict[str, object]] = []
        for d in sorted(self.detections, key=lambda x: (x.start, x.event_id or "")):
            assert d.event_id is not None
            visible = d.start + timedelta(seconds=d.visible_after_seconds)
            events.append(
                {
                    "event_id": d.event_id,
                    "camera_key": d.camera_key,
                    "camera_protect_id": self.gateway.protect_id(d.camera_key),
                    "types": list(d.types),
                    "start": to_iso_z(d.start),
                    "end": to_iso_z(d.end) if d.end is not None else None,
                }
            )
            webhooks.append(
                {
                    "event_id": d.event_id,
                    "post_after": to_iso_z(visible),
                    "payload": self.gateway.webhook_payload(d.event_id),
                }
            )
        return {
            "scenario": self.scenario,
            "base": to_iso_z(self.base),
            "time_scale": self.time_scale,
            "events": events,
            "webhooks": webhooks,
        }


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name}: not a number: {raw!r}") from None
    if not math.isfinite(value):
        raise ConfigError(f"{name}: not a finite number: {raw!r}")
    return value


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name}: not a whole number: {raw!r}") from None
    if value <= 0:
        raise ConfigError(f"{name}: must be positive, got {value}")
    return value


def build_fake_setup(
    config: Config, env: Mapping[str, str], *, now: datetime | None = None
) -> FakeSetup:
    """The fake gateway scripted with the scenario chosen by ``env`` (see the module docstring)."""
    name = env.get(SCENARIO_ENV, "").strip().lower() or "ups"
    factory = SCENARIOS.get(name)
    if factory is None:
        raise ConfigError(f"{SCENARIO_ENV}: unknown scenario {name!r} (use ups or single)")
    scale = _float(env, TIME_SCALE_ENV, 0.1)
    if scale <= 0:
        raise ConfigError(f"{TIME_SCALE_ENV}: must be positive, got {scale}")
    delay = _float(env, START_DELAY_ENV, 5.0)
    base = (now or utc_now()) + timedelta(seconds=delay)
    detections = scale_scenario(factory(base), base, scale)
    keys = {c.key for c in config.cameras}
    missing = sorted({d.camera_key for d in detections} - keys)
    if missing:
        raise ConfigError(
            f"{SCENARIO_ENV}: scenario {name!r} needs cameras {', '.join(missing)} in PV_CAMERAS"
        )
    font = Path(config.render.overlay_font)
    gateway = FakeProtectGateway(
        config,
        detections,
        clip_width=_int(env, CLIP_WIDTH_ENV, 320),
        clip_height=_int(env, CLIP_HEIGHT_ENV, 180),
        clip_fps=_int(env, CLIP_FPS_ENV, 5),
        font_path=font if font.is_file() else DEFAULT_FONT,
    )
    return FakeSetup(
        gateway=gateway, scenario=name, base=base, time_scale=scale, detections=detections
    )


# -- smoke-test helper: post the scenario's webhooks --------------------------------------


def post_webhooks(
    url: str,
    secret: str,
    *,
    timeout: float = 120.0,
    only: Sequence[str] = (),
    out: Any = None,
) -> int:
    """Post the fake scenario's webhooks to the worker at ``url``; returns an exit status.

    Waits for ``/healthz`` (up to ``timeout``), then for each webhook waits until
    its ``post_after`` and POSTs it. ``only`` limits it to those event ids.
    """
    import httpx

    stream = out if out is not None else sys.stdout
    base = url.rstrip("/")
    deadline = time.monotonic() + timeout
    info: dict[str, Any] | None = None
    with httpx.Client(timeout=10.0) as client:
        while info is None:
            try:
                resp = client.get(f"{base}/healthz")
                if resp.status_code == 200:
                    data = resp.json()
                    fake = data.get("fake") if isinstance(data, dict) else None
                    if not isinstance(fake, dict):
                        print("worker is not in fake mode (no 'fake' in /healthz)", file=stream)
                        return 2
                    info = fake
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                print("worker /healthz did not answer in time", file=stream)
                return 1
            time.sleep(0.5)

        failures = 0
        for hook in info.get("webhooks") or []:
            event_id = str(hook.get("event_id"))
            if only and event_id not in only:
                continue
            post_after = parse_iso(str(hook["post_after"])) + timedelta(seconds=0.2)
            wait = (post_after - utc_now()).total_seconds()
            if wait > 0:
                time.sleep(wait)
            resp = client.post(f"{base}/hooks/protect/{secret}", json=hook["payload"])
            ok = resp.status_code == 204
            failures += 0 if ok else 1
            print(json.dumps({"event_id": event_id, "status": resp.status_code}), file=stream)
            stream.flush()
    return 0 if failures == 0 else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m protect_visits.worker.fake",
        description="Fake Protect mode helpers for the smoke test (test only).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    post = sub.add_parser("post-webhooks", help="post the fake scenario's webhooks to the worker")
    post.add_argument("--url", default="http://127.0.0.1:8080", help="worker base URL")
    post.add_argument("--secret", default=None, help="webhook secret (default: $PV_WEBHOOK_SECRET)")
    post.add_argument("--timeout", type=float, default=120.0, help="seconds to wait for /healthz")
    post.add_argument(
        "--event", action="append", default=[], help="only post this event id (repeatable)"
    )
    args = parser.parse_args(argv)
    secret = args.secret or os.environ.get("PV_WEBHOOK_SECRET", "")
    if not secret:
        print("no webhook secret (--secret or PV_WEBHOOK_SECRET)", file=sys.stderr)
        return 2
    return post_webhooks(args.url, secret, timeout=args.timeout, only=args.event)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
