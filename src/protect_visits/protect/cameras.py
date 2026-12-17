"""Configured cameras matched to Protect's cameras (spec C1).

Pure code with no ``uiprotect`` import, so the webhook receiver, the grouper
and the fake gateway can use it as well as :class:`UiprotectGateway`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from ..config import CameraConfig
from ..models import ProtectCamera

__all__ = ["CameraMap", "CameraMappingError", "map_cameras"]


class CameraMappingError(Exception):
    """A configured camera has no unique match among Protect's cameras."""


@dataclass(frozen=True)
class CameraMap:
    """Configured cameras with their Protect ids, both ways round."""

    cameras: tuple[CameraConfig, ...]
    key_to_id: dict[str, str] = field(default_factory=dict)
    id_to_key: dict[str, str] = field(default_factory=dict)

    def protect_id(self, camera_key: str) -> str:
        """The Protect id of a configured camera (``KeyError`` if not configured)."""
        return self.key_to_id[camera_key]

    def key_for(self, protect_id: str) -> str | None:
        """The configured key for a Protect camera id, or ``None`` if out of scope."""
        return self.id_to_key.get(protect_id)

    def camera(self, camera_key: str) -> CameraConfig:
        for cam in self.cameras:
            if cam.key == camera_key:
                return cam
        raise KeyError(camera_key)

    def protect_ids(self) -> set[str]:
        """Protect ids of every in-scope camera."""
        return set(self.id_to_key)


def _fold(name: str) -> str:
    return name.strip().casefold()


def map_cameras(
    configured: Sequence[CameraConfig], protect_cameras: Iterable[ProtectCamera]
) -> CameraMap:
    """Match every configured ``protect_name`` to exactly one Protect camera.

    Names are compared case-insensitively (surrounding whitespace ignored).
    Raises :class:`CameraMappingError` naming every missing or ambiguous camera
    and listing the camera names Protect has.
    """
    by_name: dict[str, list[ProtectCamera]] = {}
    available = list(protect_cameras)
    for pc in available:
        by_name.setdefault(_fold(pc.name), []).append(pc)

    problems: list[str] = []
    key_to_id: dict[str, str] = {}
    for cam in configured:
        matches = by_name.get(_fold(cam.protect_name), [])
        if not matches:
            problems.append(f"camera {cam.key!r}: no Protect camera named {cam.protect_name!r}")
        elif len(matches) > 1:
            ids = ", ".join(m.id for m in matches)
            problems.append(
                f"camera {cam.key!r}: {len(matches)} Protect cameras are named "
                f"{cam.protect_name!r} (ids {ids}); rename one in Protect"
            )
        else:
            key_to_id[cam.key] = matches[0].id

    if problems:
        names = sorted({pc.name for pc in available}, key=str.casefold)
        listed = ", ".join(repr(n) for n in names) if names else "(none)"
        raise CameraMappingError("; ".join(problems) + f". Protect cameras: {listed}")
    return CameraMap(
        cameras=tuple(configured),
        key_to_id=key_to_id,
        id_to_key={pid: key for key, pid in key_to_id.items()},
    )
