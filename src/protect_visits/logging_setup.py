"""Structured JSON logging to stdout.

Each record becomes one JSON object per line::

    {"ts": "2026-12-17T14:02:03.123456Z", "level": "info", "logger": "protect_visits.x",
     "msg": "webhook accepted", "camera_key": "gate", ...}

Fields passed with ``logger.info("...", extra={"camera_key": "gate"})`` are added
at the top level. Exceptions are added as ``exc``. Any configured secret string
is replaced with ``***`` in the final line (cross-cutting rule: no secrets in logs).
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import IO, Any

__all__ = ["JsonFormatter", "setup_logging"]

# Attributes every LogRecord has; anything else came from ``extra=``.
_STANDARD_ATTRS = frozenset(vars(logging.LogRecord("x", logging.INFO, "x", 0, "x", None, None))) | {
    "message",
    "asctime",
    "taskName",
}


class JsonFormatter(logging.Formatter):
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        # Longest first so a secret containing another is fully masked.
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def add_secret(self, secret: str) -> None:
        if secret and secret not in self._secrets:
            self._secrets.append(secret)
            self._secrets.sort(key=len, reverse=True)

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        line = json.dumps(payload, default=str, ensure_ascii=False)
        for secret in self._secrets:
            line = line.replace(secret, "***")
        return line


def setup_logging(
    level: int | str = "INFO",
    *,
    stream: IO[str] | None = None,
    secrets: Iterable[str] = (),
) -> JsonFormatter:
    """Send all logging (root logger) as JSON lines to ``stream`` (stdout).

    Replaces existing root handlers, so calling it again reconfigures. Library
    loggers such as ``uvicorn`` propagate to the root; run uvicorn with
    ``log_config=None`` so it does not install its own handlers.
    Returns the formatter, so more secrets can be added later.
    """
    formatter = JsonFormatter(secrets)
    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level.upper() if isinstance(level, str) else level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
    return formatter
