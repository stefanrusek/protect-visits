"""Shared state of the web app: config, paths, keys and injected dependencies.

Database rule (see :mod:`protect_visits.db`): each request opens its own
connection with :meth:`WebContext.connection` and closes it before returning;
the connection is only used on the thread that opened it (sync endpoints run
whole in one threadpool thread; async endpoints use it on the event loop).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import Request

from .. import db
from ..config import CameraConfig, Config
from ..push import PushSender
from ..vapid import VapidKeys

__all__ = ["WebContext", "get_context"]


@dataclass(frozen=True)
class WebContext:
    config: Config
    vapid_keys: VapidKeys
    push_sender: PushSender
    clock: Callable[[], datetime]
    static_dir: Path
    # How the replay API (C12b) reaches the worker; None: real network (tests inject one).
    worker_transport: httpx.AsyncBaseTransport | None = None
    cameras: dict[str, CameraConfig] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "cameras", {c.key: c for c in self.config.cameras})

    @property
    def data_dir(self) -> Path:
        return self.config.paths.data_dir

    @property
    def visits_root(self) -> Path:
        """``data_dir/visits``: the only tree the web app reads media from or deletes in."""
        return self.config.paths.data_dir / "visits"

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        conn = db.connect(self.config.paths.state_db)
        try:
            yield conn
        finally:
            conn.close()

    def camera_name(self, key: str) -> str:
        camera = self.cameras.get(key)
        return camera.name if camera else key

    def camera_order(self, key: str) -> tuple[int, str]:
        camera = self.cameras.get(key)
        return (camera.order if camera else 1_000_000, key)


def get_context(request: Request) -> WebContext:
    ctx = request.app.state.web
    assert isinstance(ctx, WebContext)
    return ctx
