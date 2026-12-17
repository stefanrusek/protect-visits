"""SQLite catalog (spec 4.4): connection setup, migrations and small typed repositories.

Conventions:

- Use :func:`connect` / :func:`open_db`: autocommit mode (``isolation_level=None``),
  WAL journal, ``foreign_keys=ON``, a busy timeout, and ``sqlite3.Row`` rows.
- Every repository function is atomic on its own. Wrap several calls in
  :func:`transaction` to make them atomic together (nesting uses savepoints).
- Times are stored as fixed-width ISO 8601 UTC strings with ``Z``
  (:func:`protect_visits.timeutil.to_iso_z`), so text order is time order.
- ``visits.dir`` holds the visit directory relative to ``paths.data_dir``
  (``visits/YYYY/MM/DD/<id>``, see :func:`protect_visits.visitfile.visit_rel_dir`).
- ``visits.cameras`` and ``detections.types`` are comma-separated lists.
- ``visits.replayed`` (added by migration 2) is nullable; ``NULL`` reads as false.
- Deleting a visit cascades to its detections, plates and job.
"""

from __future__ import annotations

import itertools
import random
import sqlite3
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from ulid import ULID

from .models import Detection, PlateRead, Visit, VisitState
from .timeutil import parse_iso, to_iso_z, utc_now

__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "MIGRATIONS",
    "Job",
    "JobStage",
    "PushSubscription",
    "VisitRow",
    "add_push_subscription",
    "connect",
    "delete_grouper_state",
    "delete_job",
    "delete_visit",
    "get_due_jobs",
    "get_grouper_state",
    "get_job",
    "get_push_subscription",
    "get_visit",
    "get_visit_row",
    "list_jobs",
    "list_plates_for_visits",
    "list_push_subscriptions",
    "list_visits",
    "mark_push_subscription_ok",
    "migrate",
    "open_db",
    "remove_push_subscription",
    "schema_version",
    "set_grouper_state",
    "set_visit_state",
    "transaction",
    "update_job",
    "upsert_job",
    "upsert_visit",
]

# Each migration is a list of single SQL statements, applied in one transaction.
MIGRATIONS: list[list[str]] = [
    # version 1
    [
        """CREATE TABLE visits (
            id TEXT PRIMARY KEY,
            state TEXT NOT NULL,
            start TEXT NOT NULL,
            "end" TEXT,
            opened_at TEXT NOT NULL,
            closed_at TEXT,
            capped INTEGER NOT NULL DEFAULT 0,
            dir TEXT,
            cameras TEXT NOT NULL DEFAULT '',
            plate_count INTEGER NOT NULL DEFAULT 0,
            has_plate INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        "CREATE INDEX visits_start_idx ON visits (start DESC)",
        """CREATE TABLE detections (
            event_id TEXT NOT NULL,
            visit_id TEXT NOT NULL REFERENCES visits (id) ON DELETE CASCADE,
            camera_key TEXT NOT NULL,
            types TEXT NOT NULL,
            start TEXT NOT NULL,
            "end" TEXT,
            PRIMARY KEY (event_id)
        )""",
        "CREATE INDEX detections_visit_idx ON detections (visit_id)",
        "CREATE INDEX detections_camera_idx ON detections (camera_key, visit_id)",
        """CREATE TABLE plates (
            id INTEGER PRIMARY KEY,
            visit_id TEXT NOT NULL REFERENCES visits (id) ON DELETE CASCADE,
            plate TEXT NOT NULL,
            raw TEXT NOT NULL,
            camera_key TEXT NOT NULL,
            event_id TEXT NOT NULL,
            at TEXT,
            confidence INTEGER,
            matched_name TEXT,
            direction_hint TEXT NOT NULL
        )""",
        "CREATE INDEX plates_plate_idx ON plates (plate)",
        "CREATE INDEX plates_visit_idx ON plates (visit_id)",
        """CREATE TABLE jobs (
            visit_id TEXT PRIMARY KEY REFERENCES visits (id) ON DELETE CASCADE,
            stage TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT NOT NULL,
            last_error TEXT
        )""",
        "CREATE INDEX jobs_due_idx ON jobs (next_attempt_at)",
        """CREATE TABLE push_subscriptions (
            id INTEGER PRIMARY KEY,
            endpoint TEXT NOT NULL UNIQUE,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            user_agent TEXT,
            created_at TEXT NOT NULL,
            last_ok_at TEXT
        )""",
        """CREATE TABLE grouper_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""",
    ],
    # version 2 (C12): visits fed by ``protect-visits replay``; NULL (old rows) reads as false
    [
        "ALTER TABLE visits ADD COLUMN replayed INTEGER",
    ],
]

CURRENT_SCHEMA_VERSION = len(MIGRATIONS)

_savepoint_ids = itertools.count(1)


# -- connection and migrations -------------------------------------------------


def connect(path: str | Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open the catalog with the project's settings (creates parent dirs).

    Does not migrate; use :func:`open_db` for that.
    """
    target = str(path)
    if target != ":memory:" and not target.startswith("file:"):
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        target, timeout=30.0, isolation_level=None, check_same_thread=check_same_thread
    )
    conn.row_factory = sqlite3.Row
    try:
        _enable_wal(conn)
    except BaseException:
        conn.close()
        raise
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


# How long :func:`connect` keeps retrying the switch to WAL (same as the busy timeout).
_WAL_SWITCH_TIMEOUT_SECONDS = 30.0


def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch ``conn``'s database to WAL, retrying while another connection holds a lock.

    Changing the journal mode needs an exclusive lock, and SQLite does not always
    run the busy handler for it: when several connections open a brand-new file
    at the same moment, ``PRAGMA journal_mode=WAL`` can fail at once with
    "database is locked" despite the busy timeout. Once the file is in WAL mode
    the setting is persistent and the pragma no longer needs that lock, so a
    short retry loop is enough.
    """
    deadline = time.monotonic() + _WAL_SWITCH_TIMEOUT_SECONDS
    delay = 0.001
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL").fetchone()
            return
        except sqlite3.OperationalError as exc:
            if not _is_locked_error(exc) or time.monotonic() >= deadline:
                raise
        time.sleep(delay + random.uniform(0, delay))
        delay = min(delay * 2, 0.05)


@contextmanager
def transaction(
    conn: sqlite3.Connection, *, immediate: bool = True
) -> Iterator[sqlite3.Connection]:
    """Run the block atomically. The outermost level uses ``BEGIN IMMEDIATE``
    (or a deferred ``BEGIN`` for read-only blocks with ``immediate=False``);
    nested levels use savepoints."""
    if conn.in_transaction:
        name = f"sp_{next(_savepoint_ids)}"
        conn.execute(f"SAVEPOINT {name}")
        try:
            yield conn
        except BaseException:
            conn.execute(f"ROLLBACK TO {name}")
            conn.execute(f"RELEASE {name}")
            raise
        conn.execute(f"RELEASE {name}")
    else:
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


def schema_version(conn: sqlite3.Connection) -> int:
    """The applied schema version (0 for an empty database)."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if row is None:
        return 0
    v = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    return int(v) if v is not None else 0


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations. Idempotent and safe to run concurrently
    from several processes. Returns the resulting schema version."""
    with transaction(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        current = schema_version(conn)
        if current > CURRENT_SCHEMA_VERSION:
            raise RuntimeError(
                f"database schema version {current} is newer than this app "
                f"({CURRENT_SCHEMA_VERSION})"
            )
        for version in range(current + 1, CURRENT_SCHEMA_VERSION + 1):
            for statement in MIGRATIONS[version - 1]:
                conn.execute(statement)
            conn.execute("DELETE FROM schema_version")
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
    return schema_version(conn)


def open_db(path: str | Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """:func:`connect` and :func:`migrate`."""
    conn = connect(path, check_same_thread=check_same_thread)
    migrate(conn)
    return conn


# -- helpers --------------------------------------------------------------------


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else to_iso_z(dt)


def _dt(text: str | None) -> datetime | None:
    return None if text is None else parse_iso(text)


def _req_dt(text: str) -> datetime:
    return parse_iso(text)


def _csv(items: Iterable[str]) -> str:
    return ",".join(items)


def _uncsv(text: str | None) -> list[str]:
    return [part for part in (text or "").split(",") if part]


# -- visits -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VisitRow:
    """One row of the ``visits`` table (no detections or plates)."""

    id: str
    state: VisitState
    start: datetime
    end: datetime | None
    opened_at: datetime
    closed_at: datetime | None
    capped: bool
    dir: str | None
    cameras: list[str]
    plate_count: int
    has_plate: bool
    error: str | None
    created_at: datetime
    updated_at: datetime
    replayed: bool = False

    @property
    def duration_seconds(self) -> float | None:
        if self.end is None:
            return None
        return (self.end - self.start).total_seconds()


def _visit_row(row: sqlite3.Row) -> VisitRow:
    return VisitRow(
        id=row["id"],
        state=VisitState(row["state"]),
        start=_req_dt(row["start"]),
        end=_dt(row["end"]),
        opened_at=_req_dt(row["opened_at"]),
        closed_at=_dt(row["closed_at"]),
        capped=bool(row["capped"]),
        dir=row["dir"],
        cameras=_uncsv(row["cameras"]),
        plate_count=int(row["plate_count"]),
        has_plate=bool(row["has_plate"]),
        error=row["error"],
        created_at=_req_dt(row["created_at"]),
        updated_at=_req_dt(row["updated_at"]),
        replayed=bool(row["replayed"]),
    )


def _plate(row: sqlite3.Row) -> PlateRead:
    return PlateRead(
        plate=row["plate"],
        raw=row["raw"],
        camera_key=row["camera_key"],
        event_id=row["event_id"],
        at=_dt(row["at"]),
        confidence=row["confidence"],
        matched_name=row["matched_name"],
        direction_hint=row["direction_hint"],
    )


def upsert_visit(
    conn: sqlite3.Connection,
    visit: Visit,
    dir: str | None = None,
    *,
    now: datetime | None = None,
) -> None:
    """Insert or replace a visit with its detections and plates.

    ``dir`` is relative to ``data_dir``; ``None`` keeps the stored value.
    ``created_at`` is kept on update. A detection whose ``event_id`` already
    belongs to another visit raises ``sqlite3.IntegrityError``.
    """
    stamp = to_iso_z(now or utc_now())
    cameras: list[str] = []
    for d in visit.detections:
        if d.camera_key not in cameras:
            cameras.append(d.camera_key)
    with transaction(conn):
        conn.execute(
            """INSERT INTO visits (id, state, start, "end", opened_at, closed_at, capped, dir,
                                   cameras, plate_count, has_plate, error, created_at, updated_at,
                                   replayed)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (id) DO UPDATE SET
                   state = excluded.state, start = excluded.start, "end" = excluded."end",
                   opened_at = excluded.opened_at, closed_at = excluded.closed_at,
                   capped = excluded.capped, dir = COALESCE(excluded.dir, visits.dir),
                   cameras = excluded.cameras, plate_count = excluded.plate_count,
                   has_plate = excluded.has_plate, error = excluded.error,
                   updated_at = excluded.updated_at, replayed = excluded.replayed""",
            (
                visit.id,
                visit.state.value,
                to_iso_z(visit.start),
                _iso(visit.end),
                to_iso_z(visit.opened_at),
                _iso(visit.closed_at),
                int(visit.capped),
                dir,
                _csv(cameras),
                len(visit.plates),
                int(bool(visit.plates)),
                visit.error,
                stamp,
                stamp,
                int(visit.replayed),
            ),
        )
        conn.execute("DELETE FROM detections WHERE visit_id = ?", (visit.id,))
        conn.execute("DELETE FROM plates WHERE visit_id = ?", (visit.id,))
        conn.executemany(
            """INSERT INTO detections (event_id, visit_id, camera_key, types, start, "end")
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                (d.event_id, visit.id, d.camera_key, _csv(d.types), to_iso_z(d.start), _iso(d.end))
                for d in visit.detections
            ],
        )
        conn.executemany(
            """INSERT INTO plates (visit_id, plate, raw, camera_key, event_id, at, confidence,
                                   matched_name, direction_hint)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    visit.id,
                    p.plate,
                    p.raw,
                    p.camera_key,
                    p.event_id,
                    _iso(p.at),
                    p.confidence,
                    p.matched_name,
                    p.direction_hint,
                )
                for p in visit.plates
            ],
        )


def get_visit_row(conn: sqlite3.Connection, visit_id: str) -> VisitRow | None:
    row = conn.execute("SELECT * FROM visits WHERE id = ?", (visit_id,)).fetchone()
    return None if row is None else _visit_row(row)


def get_visit(conn: sqlite3.Connection, visit_id: str) -> Visit | None:
    """The full visit with detections and plates in their stored order."""
    with transaction(conn, immediate=False):
        row = get_visit_row(conn, visit_id)
        if row is None:
            return None
        detections = [
            Detection(
                event_id=d["event_id"],
                camera_key=d["camera_key"],
                types=_uncsv(d["types"]),
                start=_req_dt(d["start"]),
                end=_dt(d["end"]),
            )
            for d in conn.execute(
                "SELECT * FROM detections WHERE visit_id = ? ORDER BY rowid", (visit_id,)
            )
        ]
        plates = [
            _plate(p)
            for p in conn.execute(
                "SELECT * FROM plates WHERE visit_id = ? ORDER BY id", (visit_id,)
            )
        ]
    return Visit(
        id=row.id,
        state=row.state,
        opened_at=row.opened_at,
        closed_at=row.closed_at,
        start=row.start,
        end=row.end,
        capped=row.capped,
        detections=detections,
        plates=plates,
        error=row.error,
        replayed=row.replayed,
    )


def list_visits(
    conn: sqlite3.Connection,
    *,
    before: str | None = None,
    limit: int = 30,
    camera: str | None = None,
    has_plate: bool | None = None,
) -> list[VisitRow]:
    """Visits newest first (by ``start``, then ``id``).

    ``before`` is a visit id cursor: only visits older than it are returned. If
    that visit no longer exists, the time encoded in its ULID is used instead;
    a ``before`` that is not a valid ULID raises ``ValueError``.
    ``camera`` keeps visits with a detection on that camera key.
    """
    where: list[str] = []
    params: list[object] = []
    if before is not None:
        cursor = conn.execute("SELECT start FROM visits WHERE id = ?", (before,)).fetchone()
        if cursor is not None:
            where.append("(start < ? OR (start = ? AND id < ?))")
            params += [cursor["start"], cursor["start"], before]
        else:
            try:
                cutoff = ULID.from_str(before).datetime
            except ValueError as exc:
                raise ValueError(f"invalid visit id cursor: {before!r}") from exc
            where.append("start < ?")
            params.append(to_iso_z(cutoff))
    if camera is not None:
        where.append(
            "EXISTS (SELECT 1 FROM detections d WHERE d.visit_id = visits.id AND d.camera_key = ?)"
        )
        params.append(camera)
    if has_plate is not None:
        where.append("has_plate = ?")
        params.append(int(has_plate))
    sql = "SELECT * FROM visits"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY start DESC, id DESC LIMIT ?"
    params.append(int(limit))
    return [_visit_row(r) for r in conn.execute(sql, params)]


def list_plates_for_visits(
    conn: sqlite3.Connection, visit_ids: Sequence[str]
) -> dict[str, list[PlateRead]]:
    """Plate reads per visit id (every requested id is a key, possibly empty)."""
    out: dict[str, list[PlateRead]] = {vid: [] for vid in visit_ids}
    ids = list(out)
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"SELECT * FROM plates WHERE visit_id IN ({marks}) ORDER BY id", chunk
        ):
            out[row["visit_id"]].append(_plate(row))
    return out


def delete_visit(conn: sqlite3.Connection, visit_id: str) -> bool:
    """Delete a visit and (by cascade) its detections, plates and job."""
    cur = conn.execute("DELETE FROM visits WHERE id = ?", (visit_id,))
    return cur.rowcount > 0


def set_visit_state(
    conn: sqlite3.Connection,
    visit_id: str,
    state: VisitState,
    *,
    error: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Set ``state`` and ``error`` (``None`` clears it). False if no such visit."""
    cur = conn.execute(
        "UPDATE visits SET state = ?, error = ?, updated_at = ? WHERE id = ?",
        (VisitState(state).value, error, to_iso_z(now or utc_now()), visit_id),
    )
    return cur.rowcount > 0


# -- jobs ---------------------------------------------------------------------------


class JobStage(StrEnum):
    EXPORT = "export"
    RENDER = "render"
    NOTIFY = "notify"


@dataclass(frozen=True, slots=True)
class Job:
    visit_id: str
    stage: str  # a JobStage value
    attempts: int
    next_attempt_at: datetime
    last_error: str | None = None


def _job(row: sqlite3.Row) -> Job:
    return Job(
        visit_id=row["visit_id"],
        stage=row["stage"],
        attempts=int(row["attempts"]),
        next_attempt_at=_req_dt(row["next_attempt_at"]),
        last_error=row["last_error"],
    )


def upsert_job(conn: sqlite3.Connection, job: Job) -> None:
    """Insert or replace the job of ``job.visit_id`` (the visit row must exist)."""
    conn.execute(
        """INSERT INTO jobs (visit_id, stage, attempts, next_attempt_at, last_error)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (visit_id) DO UPDATE SET
               stage = excluded.stage, attempts = excluded.attempts,
               next_attempt_at = excluded.next_attempt_at, last_error = excluded.last_error""",
        (job.visit_id, str(job.stage), job.attempts, to_iso_z(job.next_attempt_at), job.last_error),
    )


def update_job(conn: sqlite3.Connection, job: Job) -> bool:
    """Update an existing job. False if there is no job for ``job.visit_id``."""
    cur = conn.execute(
        """UPDATE jobs SET stage = ?, attempts = ?, next_attempt_at = ?, last_error = ?
           WHERE visit_id = ?""",
        (str(job.stage), job.attempts, to_iso_z(job.next_attempt_at), job.last_error, job.visit_id),
    )
    return cur.rowcount > 0


def get_job(conn: sqlite3.Connection, visit_id: str) -> Job | None:
    row = conn.execute("SELECT * FROM jobs WHERE visit_id = ?", (visit_id,)).fetchone()
    return None if row is None else _job(row)


def get_due_jobs(
    conn: sqlite3.Connection, now: datetime | None = None, limit: int | None = None
) -> list[Job]:
    """Jobs with ``next_attempt_at <= now``, earliest first."""
    sql = "SELECT * FROM jobs WHERE next_attempt_at <= ? ORDER BY next_attempt_at, visit_id"
    params: list[object] = [to_iso_z(now or utc_now())]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [_job(r) for r in conn.execute(sql, params)]


def list_jobs(conn: sqlite3.Connection) -> list[Job]:
    """Every job, earliest ``next_attempt_at`` first."""
    return [_job(r) for r in conn.execute("SELECT * FROM jobs ORDER BY next_attempt_at, visit_id")]


def delete_job(conn: sqlite3.Connection, visit_id: str) -> bool:
    cur = conn.execute("DELETE FROM jobs WHERE visit_id = ?", (visit_id,))
    return cur.rowcount > 0


# -- push subscriptions -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PushSubscription:
    id: int
    endpoint: str
    p256dh: str
    auth: str
    user_agent: str | None
    created_at: datetime
    last_ok_at: datetime | None


def _sub(row: sqlite3.Row) -> PushSubscription:
    return PushSubscription(
        id=int(row["id"]),
        endpoint=row["endpoint"],
        p256dh=row["p256dh"],
        auth=row["auth"],
        user_agent=row["user_agent"],
        created_at=_req_dt(row["created_at"]),
        last_ok_at=_dt(row["last_ok_at"]),
    )


def add_push_subscription(
    conn: sqlite3.Connection,
    endpoint: str,
    p256dh: str,
    auth: str,
    user_agent: str | None = None,
    *,
    now: datetime | None = None,
) -> PushSubscription:
    """Store a subscription; an existing endpoint gets its keys and user agent updated."""
    with transaction(conn):
        conn.execute(
            """INSERT INTO push_subscriptions (endpoint, p256dh, auth, user_agent, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (endpoint) DO UPDATE SET
                   p256dh = excluded.p256dh, auth = excluded.auth,
                   user_agent = excluded.user_agent""",
            (endpoint, p256dh, auth, user_agent, to_iso_z(now or utc_now())),
        )
        sub = get_push_subscription(conn, endpoint)
    assert sub is not None
    return sub


def get_push_subscription(conn: sqlite3.Connection, endpoint: str) -> PushSubscription | None:
    row = conn.execute(
        "SELECT * FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
    ).fetchone()
    return None if row is None else _sub(row)


def remove_push_subscription(conn: sqlite3.Connection, endpoint: str) -> bool:
    cur = conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
    return cur.rowcount > 0


def list_push_subscriptions(conn: sqlite3.Connection) -> list[PushSubscription]:
    return [_sub(r) for r in conn.execute("SELECT * FROM push_subscriptions ORDER BY id")]


def mark_push_subscription_ok(
    conn: sqlite3.Connection, endpoint: str, at: datetime | None = None
) -> bool:
    """Record a successful send to ``endpoint`` (sets ``last_ok_at``)."""
    cur = conn.execute(
        "UPDATE push_subscriptions SET last_ok_at = ? WHERE endpoint = ?",
        (to_iso_z(at or utc_now()), endpoint),
    )
    return cur.rowcount > 0


# -- grouper state -------------------------------------------------------------------------


def get_grouper_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM grouper_state WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def set_grouper_state(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    """Store ``value`` under ``key``; ``None`` deletes the key."""
    if value is None:
        delete_grouper_state(conn, key)
        return
    conn.execute(
        """INSERT INTO grouper_state (key, value) VALUES (?, ?)
           ON CONFLICT (key) DO UPDATE SET value = excluded.value""",
        (key, value),
    )


def delete_grouper_state(conn: sqlite3.Connection, key: str) -> bool:
    cur = conn.execute("DELETE FROM grouper_state WHERE key = ?", (key,))
    return cur.rowcount > 0
