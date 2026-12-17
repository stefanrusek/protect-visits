"""db.open_db on a brand-new file from several threads at once (WAL switch race)."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, cast

import pytest

from protect_visits import db

ROUNDS = 60
THREADS = 6


def _open_concurrently(path: Path, threads: int) -> list[BaseException]:
    errors: list[BaseException] = []
    barrier = threading.Barrier(threads)

    def worker() -> None:
        try:
            barrier.wait()
            c = db.open_db(path)
            c.close()
        except BaseException as exc:  # pragma: no cover - reported by the caller
            errors.append(exc)

    pool = [threading.Thread(target=worker) for _ in range(threads)]
    for t in pool:
        t.start()
    for t in pool:
        t.join()
    return errors


def test_concurrent_open_of_a_new_file_never_fails(tmp_path: Path) -> None:
    """Before the fix about 8 % of rounds with 4 threads failed with "database is locked"."""
    started = time.monotonic()
    for i in range(ROUNDS):
        path = tmp_path / f"catalog-{i}.sqlite"
        errors = _open_concurrently(path, THREADS)
        assert errors == [], f"round {i}: {errors!r}"
        c = db.connect(path)
        assert db.schema_version(c) == db.CURRENT_SCHEMA_VERSION
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        c.close()
    assert time.monotonic() - started < 10  # normally well under 2 s


class _LockedThenOk:
    """Stands in for a connection whose first ``journal_mode`` switches hit a lock."""

    def __init__(self, failures: int, message: str = "database is locked") -> None:
        self.failures = failures
        self.message = message
        self.calls = 0

    def execute(self, sql: str) -> Any:
        self.calls += 1
        if self.calls <= self.failures:
            raise sqlite3.OperationalError(self.message)
        return self

    def fetchone(self) -> tuple[str]:
        return ("wal",)


def test_wal_switch_retries_while_locked() -> None:
    fake = _LockedThenOk(failures=5)
    db._enable_wal(cast(sqlite3.Connection, fake))
    assert fake.calls == 6


def test_wal_switch_does_not_retry_other_errors() -> None:
    fake = _LockedThenOk(failures=1, message="disk I/O error")
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        db._enable_wal(cast(sqlite3.Connection, fake))
    assert fake.calls == 1


def test_wal_switch_gives_up_after_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "_WAL_SWITCH_TIMEOUT_SECONDS", 0.05)
    fake = _LockedThenOk(failures=10**9)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        db._enable_wal(cast(sqlite3.Connection, fake))
