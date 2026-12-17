"""C0 acceptance 3 and 4 (DB half): migrations and repositories."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from ulid import ULID

from c0_samples import BASE, make_visit
from protect_visits import db
from protect_visits.models import VisitState

EXPECTED_COLUMNS = {
    "visits": [
        "id",
        "state",
        "start",
        "end",
        "opened_at",
        "closed_at",
        "capped",
        "dir",
        "cameras",
        "plate_count",
        "has_plate",
        "error",
        "created_at",
        "updated_at",
        "replayed",
    ],
    "detections": ["event_id", "visit_id", "camera_key", "types", "start", "end"],
    "plates": [
        "id",
        "visit_id",
        "plate",
        "raw",
        "camera_key",
        "event_id",
        "at",
        "confidence",
        "matched_name",
        "direction_hint",
    ],
    "jobs": ["visit_id", "stage", "attempts", "next_attempt_at", "last_error"],
    "push_subscriptions": [
        "id",
        "endpoint",
        "p256dh",
        "auth",
        "user_agent",
        "created_at",
        "last_ok_at",
    ],
    "grouper_state": ["key", "value"],
    "schema_version": ["version"],
}


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.open_db(tmp_path / "state" / "catalog.sqlite")
    yield c
    c.close()


def _tables(c: sqlite3.Connection) -> set[str]:
    return {
        r["name"]
        for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")
        if not r["name"].startswith("sqlite_")
    }


def _dump(c: sqlite3.Connection) -> str:
    return "\n".join(c.iterdump())


# -- migrations -----------------------------------------------------------------


def test_migrate_creates_schema_on_empty_db(tmp_path: Path) -> None:
    path = tmp_path / "new" / "catalog.sqlite"
    c = db.connect(path)
    assert db.schema_version(c) == 0
    assert db.migrate(c) == db.CURRENT_SCHEMA_VERSION == 2
    assert _tables(c) == set(EXPECTED_COLUMNS)
    for table, cols in EXPECTED_COLUMNS.items():
        assert [r["name"] for r in c.execute(f"PRAGMA table_info({table})")] == cols
    indexes = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"visits_start_idx", "plates_plate_idx"} <= indexes
    start_idx = c.execute("PRAGMA index_xinfo(visits_start_idx)").fetchall()
    assert start_idx[0]["name"] == "start" and start_idx[0]["desc"] == 1
    pks = {r["name"]: r["pk"] for r in c.execute("PRAGMA table_info(detections)")}
    assert pks["event_id"] == 1
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert c.execute("SELECT version FROM schema_version").fetchall()[0][0] == 2
    c.close()


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    c = db.open_db(path)
    db.upsert_visit(c, make_visit(), "visits/x")
    before = _dump(c)
    assert db.migrate(c) == 2
    assert db.migrate(c) == 2
    assert _dump(c) == before
    c.close()
    c2 = db.open_db(path)  # second process start
    assert _dump(c2) == before
    assert c2.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 1
    c2.close()


def test_concurrent_migrations(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            c = db.open_db(path)
            c.close()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    c = db.connect(path)
    assert db.schema_version(c) == 2
    c.close()


def test_newer_schema_is_refused(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE schema_version SET version = 99")
    with pytest.raises(RuntimeError, match="newer"):
        db.migrate(conn)


# -- visits ---------------------------------------------------------------------


def test_visit_round_trips_through_db(conn: sqlite3.Connection) -> None:
    visit = make_visit()
    db.upsert_visit(conn, visit, "visits/2026/12/17/" + visit.id)
    assert db.get_visit(conn, visit.id) == visit
    row = db.get_visit_row(conn, visit.id)
    assert row is not None
    assert row.dir == "visits/2026/12/17/" + visit.id
    assert row.cameras == ["gate", "driveway", "porch"]
    assert row.plate_count == 2 and row.has_plate is True
    assert row.state is VisitState.READY
    assert row.duration_seconds == 218.0
    assert db.get_visit(conn, "missing") is None
    assert db.get_visit_row(conn, "missing") is None


def test_visit_without_plates_or_end(conn: sqlite3.Connection) -> None:
    visit = make_visit(with_plates=False, state=VisitState.OPEN).model_copy(
        update={"closed_at": None, "end": None, "error": "x"}
    )
    db.upsert_visit(conn, visit)
    assert db.get_visit(conn, visit.id) == visit
    row = db.get_visit_row(conn, visit.id)
    assert row is not None and row.dir is None and row.has_plate is False
    assert row.duration_seconds is None


def test_upsert_updates_and_keeps_created_at_and_dir(conn: sqlite3.Connection) -> None:
    visit = make_visit(state=VisitState.CLOSED)
    db.upsert_visit(conn, visit, "visits/a", now=BASE)
    later = BASE + timedelta(minutes=5)
    changed = visit.model_copy(
        update={
            "state": VisitState.READY,
            "detections": visit.detections[:2],
            "plates": visit.plates[:1],
        }
    )
    db.upsert_visit(conn, changed, now=later)
    assert db.get_visit(conn, visit.id) == changed
    row = db.get_visit_row(conn, visit.id)
    assert row is not None
    assert row.created_at == BASE and row.updated_at == later
    assert row.dir == "visits/a"
    assert row.plate_count == 1
    assert conn.execute("SELECT COUNT(*) FROM detections").fetchone()[0] == 2


def test_detection_cannot_belong_to_two_visits(conn: sqlite3.Connection) -> None:
    a = make_visit(event_prefix="same")
    b = make_visit(BASE + timedelta(hours=1), event_prefix="same")
    db.upsert_visit(conn, a)
    with pytest.raises(sqlite3.IntegrityError):
        db.upsert_visit(conn, b)
    assert db.get_visit_row(conn, b.id) is None  # rolled back as a whole
    assert db.get_visit(conn, a.id) == a


def test_delete_cascades(conn: sqlite3.Connection) -> None:
    visit = make_visit()
    db.upsert_visit(conn, visit)
    db.upsert_job(conn, db.Job(visit.id, db.JobStage.EXPORT, 0, BASE))
    assert db.delete_visit(conn, visit.id) is True
    assert db.delete_visit(conn, visit.id) is False
    for table in ("visits", "detections", "plates", "jobs"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_set_visit_state(conn: sqlite3.Connection) -> None:
    visit = make_visit(state=VisitState.RENDERING)
    db.upsert_visit(conn, visit)
    assert db.set_visit_state(conn, visit.id, VisitState.FAILED, error="ffmpeg died")
    got = db.get_visit(conn, visit.id)
    assert got is not None and got.state is VisitState.FAILED and got.error == "ffmpeg died"
    assert db.set_visit_state(conn, visit.id, VisitState.READY)
    got = db.get_visit(conn, visit.id)
    assert got is not None and got.state is VisitState.READY and got.error is None
    assert db.set_visit_state(conn, "missing", VisitState.READY) is False


def _seed(conn: sqlite3.Connection, n: int) -> list[str]:
    ids = []
    for i in range(n):
        start = BASE + timedelta(minutes=10 * i)
        v = make_visit(start, event_prefix=f"e{i}", with_plates=(i % 2 == 0))
        if i % 3 == 0:  # some visits have no porch detection
            v = v.model_copy(update={"detections": v.detections[:2]})
        db.upsert_visit(conn, v)
        ids.append(v.id)
    return ids


def test_list_visits_newest_first_and_paging(conn: sqlite3.Connection) -> None:
    ids = _seed(conn, 7)
    newest_first = list(reversed(ids))
    page1 = db.list_visits(conn, limit=3)
    assert [r.id for r in page1] == newest_first[:3]
    page2 = db.list_visits(conn, before=page1[-1].id, limit=3)
    assert [r.id for r in page2] == newest_first[3:6]
    page3 = db.list_visits(conn, before=page2[-1].id, limit=3)
    assert [r.id for r in page3] == newest_first[6:]
    assert db.list_visits(conn, before=page3[-1].id) == []


def test_list_visits_cursor_of_deleted_visit_uses_ulid_time(conn: sqlite3.Connection) -> None:
    ids = _seed(conn, 5)
    db.delete_visit(conn, ids[2])
    rows = db.list_visits(conn, before=ids[2])
    assert [r.id for r in rows] == [ids[1], ids[0]]
    with pytest.raises(ValueError):
        db.list_visits(conn, before="../../etc/passwd")


def test_list_visits_same_start_tie_breaks_by_id(conn: sqlite3.Connection) -> None:
    a = make_visit(visit_id=str(ULID.from_datetime(BASE)), event_prefix="a")
    b = make_visit(visit_id=str(ULID.from_datetime(BASE)), event_prefix="b")
    db.upsert_visit(conn, a)
    db.upsert_visit(conn, b)
    first, second = sorted([a.id, b.id], reverse=True)
    rows = db.list_visits(conn, limit=1)
    assert [r.id for r in rows] == [first]
    assert [r.id for r in db.list_visits(conn, before=first)] == [second]


def test_list_visits_filters(conn: sqlite3.Connection) -> None:
    ids = _seed(conn, 6)
    with_plate = {ids[i] for i in range(6) if i % 2 == 0}
    with_porch = {ids[i] for i in range(6) if i % 3 != 0}
    assert {r.id for r in db.list_visits(conn, has_plate=True)} == with_plate
    assert {r.id for r in db.list_visits(conn, has_plate=False)} == set(ids) - with_plate
    assert {r.id for r in db.list_visits(conn, camera="porch")} == with_porch
    assert {r.id for r in db.list_visits(conn, camera="porch", has_plate=True)} == (
        with_porch & with_plate
    )
    assert db.list_visits(conn, camera="garage") == []


def test_list_plates_for_visits(conn: sqlite3.Connection) -> None:
    ids = _seed(conn, 3)
    plates = db.list_plates_for_visits(conn, ids)
    assert [len(plates[i]) for i in ids] == [2, 0, 2]
    assert plates[ids[0]][0].plate == "ABC123"
    assert db.list_plates_for_visits(conn, []) == {}


# -- jobs ------------------------------------------------------------------------------


def test_jobs(conn: sqlite3.Connection) -> None:
    a, b = make_visit(event_prefix="a"), make_visit(BASE + timedelta(hours=1), event_prefix="b")
    db.upsert_visit(conn, a)
    db.upsert_visit(conn, b)
    ja = db.Job(a.id, db.JobStage.EXPORT, 0, BASE + timedelta(seconds=15))
    jb = db.Job(b.id, db.JobStage.RENDER, 1, BASE + timedelta(seconds=5), "timeout")
    db.upsert_job(conn, ja)
    db.upsert_job(conn, jb)
    assert db.get_job(conn, a.id) == ja
    assert db.get_due_jobs(conn, BASE) == []
    assert db.get_due_jobs(conn, BASE + timedelta(seconds=10)) == [jb]
    assert db.get_due_jobs(conn, BASE + timedelta(seconds=20)) == [jb, ja]
    assert db.get_due_jobs(conn, BASE + timedelta(seconds=20), limit=1) == [jb]
    assert db.list_jobs(conn) == [jb, ja]

    moved = db.Job(a.id, db.JobStage.RENDER, 0, BASE + timedelta(seconds=1))
    assert db.update_job(conn, moved) is True
    assert db.get_job(conn, a.id) == moved
    assert db.update_job(conn, db.Job("nope", "export", 0, BASE)) is False
    db.upsert_job(conn, ja)  # upsert overwrites
    assert db.get_job(conn, a.id) == ja
    assert db.delete_job(conn, a.id) is True
    assert db.delete_job(conn, a.id) is False
    assert db.get_job(conn, a.id) is None
    with pytest.raises(sqlite3.IntegrityError):  # visit must exist
        db.upsert_job(conn, db.Job("ghost", "export", 0, BASE))


# -- push subscriptions --------------------------------------------------------------------


def test_push_subscriptions(conn: sqlite3.Connection) -> None:
    s1 = db.add_push_subscription(conn, "https://push.example/1", "p1", "a1", "Chrome", now=BASE)
    assert s1.endpoint == "https://push.example/1" and s1.created_at == BASE
    assert s1.last_ok_at is None
    s2 = db.add_push_subscription(conn, "https://push.example/2", "p2", "a2")
    again = db.add_push_subscription(conn, "https://push.example/1", "p1b", "a1b", "Firefox")
    assert again.id == s1.id and again.p256dh == "p1b" and again.user_agent == "Firefox"
    assert again.created_at == BASE
    assert [s.endpoint for s in db.list_push_subscriptions(conn)] == [s1.endpoint, s2.endpoint]
    assert db.mark_push_subscription_ok(conn, s2.endpoint, BASE) is True
    got = db.get_push_subscription(conn, s2.endpoint)
    assert got is not None and got.last_ok_at == BASE
    assert db.mark_push_subscription_ok(conn, "https://nope") is False
    assert db.remove_push_subscription(conn, s1.endpoint) is True
    assert db.remove_push_subscription(conn, s1.endpoint) is False
    assert db.get_push_subscription(conn, s1.endpoint) is None
    assert [s.endpoint for s in db.list_push_subscriptions(conn)] == [s2.endpoint]


# -- grouper state --------------------------------------------------------------------------


def test_grouper_state(conn: sqlite3.Connection) -> None:
    assert db.get_grouper_state(conn, "open_visit") is None
    db.set_grouper_state(conn, "open_visit", '{"a": 1}')
    db.set_grouper_state(conn, "open_visit", '{"a": 2}')
    assert db.get_grouper_state(conn, "open_visit") == '{"a": 2}'
    db.set_grouper_state(conn, "open_visit", None)
    assert db.get_grouper_state(conn, "open_visit") is None
    db.set_grouper_state(conn, "k", "v")
    assert db.delete_grouper_state(conn, "k") is True
    assert db.delete_grouper_state(conn, "k") is False


# -- transactions -----------------------------------------------------------------------------


def test_transaction_rolls_back_and_nests(conn: sqlite3.Connection) -> None:
    with pytest.raises(RuntimeError):
        with db.transaction(conn):
            db.set_grouper_state(conn, "a", "1")
            raise RuntimeError
    assert db.get_grouper_state(conn, "a") is None
    with db.transaction(conn):
        db.set_grouper_state(conn, "outer", "1")
        with pytest.raises(RuntimeError):
            with db.transaction(conn):
                db.set_grouper_state(conn, "inner", "1")
                raise RuntimeError
        assert db.get_grouper_state(conn, "inner") is None
    assert db.get_grouper_state(conn, "outer") == "1"
    assert not conn.in_transaction


def test_second_connection_sees_committed_data(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    writer = db.open_db(path)
    reader = db.open_db(path)
    visit = make_visit()
    db.upsert_visit(writer, visit)
    assert db.get_visit(reader, visit.id) == visit
    writer.close()
    reader.close()
