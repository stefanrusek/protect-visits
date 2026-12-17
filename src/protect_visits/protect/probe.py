"""ffprobe check for exported clips (no shell; argument lists only)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from ..gateway import ExportError

__all__ = ["FFPROBE", "probe_video_duration"]

FFPROBE = "ffprobe"


async def probe_video_duration(path: Path, *, ffprobe: str = FFPROBE) -> float:
    """Duration in seconds of a readable video file.

    Raises :class:`ExportError` when the file is missing, empty, has no video
    stream, or ffprobe cannot read it.
    """
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ExportError(f"clip {path.name} missing: {exc}") from exc
    if size == 0:
        raise ExportError(f"clip {path.name} is empty (0 bytes)")
    args = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type",
        "-of",
        "json",
        str(path),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, err = await proc.communicate()
    except OSError as exc:
        raise ExportError(f"could not run ffprobe: {exc}") from exc
    if proc.returncode != 0:
        detail = err.decode(errors="replace").strip()[-500:]
        raise ExportError(f"clip {path.name} is not readable video (ffprobe: {detail})")
    try:
        info = json.loads(out or b"{}")
        streams = info.get("streams") or []
        if not any(s.get("codec_type") == "video" for s in streams):
            raise ExportError(f"clip {path.name} has no video stream")
        duration = float(info["format"]["duration"])
    except ExportError:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        raise ExportError(f"clip {path.name}: ffprobe gave no duration") from exc
    if duration <= 0:
        raise ExportError(f"clip {path.name} has zero duration")
    return duration
