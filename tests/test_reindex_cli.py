"""C0 acceptance 5 and 6: vapid-keys and reindex, plus CLI wiring."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from c0_samples import BASE, REQUIRED_ENV, make_record, make_visit
from protect_visits import __version__, cli, db
from protect_visits.config import Config
from protect_visits.models import VisitState
from protect_visits.reindex import find_visit_files, reindex
from protect_visits.vapid import b64url_decode, b64url_encode
from protect_visits.visitfile import VisitRecord, visit_dir, write_visit_json

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "protect-visits.example.yaml"
ENV = dict(REQUIRED_ENV)


# -- vapid-keys ------------------------------------------------------------------------


def _parse_env_lines(text: str) -> dict[str, str]:
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 2
    out = {}
    for line in lines:
        key, _, value = line.partition("=")
        out[key] = value
    return out


def test_vapid_keys_prints_valid_pair(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["vapid-keys"]) == 0
    env = _parse_env_lines(capsys.readouterr().out)
    assert set(env) == {"PV_VAPID_PUBLIC_KEY", "PV_VAPID_PRIVATE_KEY"}
    pub, priv = env["PV_VAPID_PUBLIC_KEY"], env["PV_VAPID_PRIVATE_KEY"]
    for value in (pub, priv):
        assert re.fullmatch(r"[A-Za-z0-9_-]+", value), "urlsafe base64 without padding"
    raw_pub, raw_priv = b64url_decode(pub), b64url_decode(priv)
    assert len(raw_pub) == 65 and raw_pub[0] == 4
    assert len(raw_priv) == 32
    key = ec.derive_private_key(int.from_bytes(raw_priv, "big"), ec.SECP256R1())
    derived = key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    assert b64url_encode(derived) == pub


def test_vapid_keys_accepted_by_py_vapid(capsys: pytest.CaptureFixture[str]) -> None:
    from py_vapid import Vapid

    cli.main(["vapid-keys"])
    env = _parse_env_lines(capsys.readouterr().out)
    vapid = Vapid.from_string(env["PV_VAPID_PRIVATE_KEY"])
    pub = vapid.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    assert b64url_encode(pub) == env["PV_VAPID_PUBLIC_KEY"]


def test_vapid_keys_are_new_each_time(capsys: pytest.CaptureFixture[str]) -> None:
    cli.main(["vapid-keys"])
    first = capsys.readouterr().out
    cli.main(["vapid-keys"])
    assert capsys.readouterr().out != first


def test_console_script_runs() -> None:
    exe = Path(sys.executable).parent / "protect-visits"
    if not exe.exists():
        pytest.skip("console script not installed")
    out = subprocess.run([str(exe), "vapid-keys"], capture_output=True, text=True, check=True)
    assert out.stdout.startswith("PV_VAPID_PUBLIC_KEY=")
    help_out = subprocess.run([str(exe), "--help"], capture_output=True, text=True, check=True)
    for command in ("worker", "web", "reindex", "vapid-keys", "check-protect"):
        assert command in help_out.stdout


# -- reindex -----------------------------------------------------------------------------


def _write(data_dir: Path, record: VisitRecord) -> Path:
    d = visit_dir(data_dir, record.visit)
    d.mkdir(parents=True, exist_ok=True)
    write_visit_json(d, record)
    return d


def _make_tree(data_dir: Path) -> list[VisitRecord]:
    records = [
        make_record(make_visit(BASE, event_prefix="a")),
        VisitRecord(
            visit=make_visit(BASE + timedelta(days=1), event_prefix="b", with_plates=False)
        ),
        make_record(make_visit(BASE + timedelta(days=40), event_prefix="c")),
    ]
    for r in records:
        _write(data_dir, r)
    # Unfinished work dir (C7 renames <id>.tmp to <id> once visit.json exists).
    tmp_dir = data_dir / "visits/2026/12/17/01TMPVISIT.tmp"
    tmp_dir.mkdir(parents=True)
    write_visit_json(
        tmp_dir, VisitRecord(visit=make_visit(BASE, visit_id="01TMPVISIT", event_prefix="t"))
    )
    return records


def test_find_visit_files_skips_tmp(tmp_path: Path) -> None:
    _make_tree(tmp_path)
    files = find_visit_files(tmp_path)
    assert len(files) == 3
    assert all(".tmp" not in str(f) for f in files)
    assert find_visit_files(tmp_path / "empty") == []


def test_reindex_rebuilds_tables(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    records = _make_tree(data_dir)
    conn = db.open_db(tmp_path / "state.sqlite")
    result = reindex(conn, data_dir)
    assert (result.visits, result.detections, result.plates) == (3, 12, 4)
    assert result.skipped == [] and result.removed == 0
    for r in records:
        assert db.get_visit(conn, r.visit.id) == r.visit
        row = db.get_visit_row(conn, r.visit.id)
        assert row is not None
        assert row.dir == visit_dir(".", r.visit).as_posix().removeprefix("./")
        assert (data_dir / row.dir / "visit.json").is_file()
    assert [r.id for r in db.list_visits(conn)] == [r.visit.id for r in reversed(records)]
    conn.close()


def test_reindex_replaces_stale_catalog(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    records = _make_tree(data_dir)
    conn = db.open_db(tmp_path / "state.sqlite")
    # Stale catalog: a wrong copy of a real visit, a deleted visit, and an
    # in-progress visit that has a job but no visit.json yet.
    wrong = records[0].visit.model_copy(update={"state": VisitState.FAILED, "plates": []})
    db.upsert_visit(conn, wrong, "visits/wrong")
    gone = make_visit(BASE + timedelta(days=3), event_prefix="gone")
    db.upsert_visit(conn, gone)
    pending = make_visit(BASE + timedelta(days=50), event_prefix="p", state=VisitState.EXPORTING)
    db.upsert_visit(conn, pending)
    db.upsert_job(conn, db.Job(pending.id, db.JobStage.EXPORT, 0, BASE))
    db.upsert_visit(conn, records[1].visit)
    db.upsert_job(conn, db.Job(records[1].visit.id, db.JobStage.NOTIFY, 0, BASE))

    result = reindex(conn, data_dir)
    assert result.visits == 3 and result.removed == 1
    assert db.get_visit(conn, records[0].visit.id) == records[0].visit
    row = db.get_visit_row(conn, records[0].visit.id)
    assert row is not None and row.dir is not None and row.dir.startswith("visits/2026/")
    assert db.get_visit(conn, gone.id) is None
    assert db.get_visit(conn, pending.id) == pending
    assert db.get_job(conn, records[1].visit.id) is not None  # job of a file visit survives
    assert conn.execute("SELECT COUNT(*) FROM detections").fetchone()[0] == 16

    # Running it again changes nothing.
    before = conn.execute("SELECT * FROM detections ORDER BY event_id").fetchall()
    reindex(conn, data_dir)
    after = conn.execute("SELECT * FROM detections ORDER BY event_id").fetchall()
    assert [tuple(r) for r in before] == [tuple(r) for r in after]
    conn.close()


def test_reindex_skips_bad_files(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    records = _make_tree(data_dir)
    broken = data_dir / "visits/2027/01/01/01BROKEN"
    broken.mkdir(parents=True)
    (broken / "visit.json").write_text("{not json")
    clash = make_visit(BASE + timedelta(days=2), event_prefix="a")  # same event ids as records[0]
    clash_dir = _write(data_dir, VisitRecord(visit=clash))
    conn = db.open_db(tmp_path / "state.sqlite")
    result = reindex(conn, data_dir)
    assert result.visits == 3
    assert sorted(result.skipped) == sorted(
        [str(broken / "visit.json"), str(clash_dir / "visit.json")]
    )
    assert {r.id for r in db.list_visits(conn)} == {r.visit.id for r in records}
    conn.close()


def _write_config(tmp_path: Path, data_dir: Path, state_db: Path) -> Path:
    text = EXAMPLE.read_text()
    text = text.replace("data_dir: /data", f"data_dir: {json.dumps(str(data_dir))}")
    text = text.replace(
        "state_db: /state/protect-visits.sqlite", f"state_db: {json.dumps(str(state_db))}"
    )
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return path


def test_reindex_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    data_dir = tmp_path / "data"
    state_db = tmp_path / "state" / "catalog.sqlite"
    records = _make_tree(data_dir)
    config = _write_config(tmp_path, data_dir, state_db)
    assert cli.main(["--config", str(config), "reindex"]) == 0
    assert "reindexed 3 visits, 12 detections, 4 plates" in capsys.readouterr().out
    conn = db.open_db(state_db)
    assert {r.id for r in db.list_visits(conn)} == {r.visit.id for r in records}
    for r in records:
        assert db.get_visit(conn, r.visit.id) == r.visit
    conn.close()


# -- other CLI wiring ------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["worker", "web", "check-protect"])
def test_unbuilt_subcommands_exit_cleanly(
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    module_name = cli.RUNNERS[command][0]
    try:
        __import__(module_name)
    except ModuleNotFoundError:
        pass
    else:
        pytest.skip(f"{module_name} is built")
    config = _write_config(tmp_path, tmp_path / "data", tmp_path / "s.sqlite")
    assert cli.main(["--config", str(config), command]) == cli.EXIT_NOT_BUILT
    assert "not built yet" in capsys.readouterr().err


def test_subcommand_dispatches_to_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    seen: list[object] = []
    fake = types.ModuleType("fake_runner_mod")

    def run(config: object) -> int:
        seen.append(config)
        return 7

    fake.run = run  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fake_runner_mod", fake)
    monkeypatch.setitem(cli.RUNNERS, "worker", ("fake_runner_mod", "run"))
    config = _write_config(tmp_path, tmp_path / "data", tmp_path / "s.sqlite")
    assert cli.main(["--config", str(config), "worker"]) == 7
    assert len(seen) == 1 and type(seen[0]).__name__ == "Config"


def test_bad_config_exits_non_zero_naming_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("PV_WEBHOOK_SECRET")
    assert cli.main(["--config", str(EXAMPLE), "reindex"]) == cli.EXIT_CONFIG
    err = capsys.readouterr().err
    assert "webhook.secret" in err and "PV_WEBHOOK_SECRET" in err


def test_python_dash_m(tmp_path: Path) -> None:
    out = subprocess.run(
        [sys.executable, "-m", "protect_visits", "vapid-keys"],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ},
    )
    assert out.stdout.startswith("PV_VAPID_PUBLIC_KEY=")


def test_environment_mode_through_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import logging
    import types

    from protect_visits import config as config_mod

    monkeypatch.delenv("PROTECT_VISITS_CONFIG", raising=False)
    monkeypatch.setattr(config_mod, "DEFAULT_CONFIG_PATH", tmp_path / "absent.yaml")
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("PV_PROTECT_HOST", "env.lan")
    monkeypatch.setenv("PV_LOG_LEVEL", "warning")
    seen: list[Config] = []
    fake = types.ModuleType("fake_env_runner")
    fake.run = lambda config: seen.append(config)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fake_env_runner", fake)
    monkeypatch.setitem(cli.RUNNERS, "worker", ("fake_env_runner", "run"))
    root = logging.getLogger()
    old_level, old_handlers = root.level, list(root.handlers)
    try:
        assert cli.main(["worker"]) == 0
        assert root.level == logging.WARNING
        assert cli.main(["--log-level", "debug", "worker"]) == 0
        assert root.level == logging.DEBUG
    finally:
        root.handlers[:] = old_handlers
        root.setLevel(old_level)
    assert seen[0].protect.host == "env.lan"


def test_environment_mode_error_through_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from protect_visits import config as config_mod

    monkeypatch.delenv("PROTECT_VISITS_CONFIG", raising=False)
    monkeypatch.setattr(config_mod, "DEFAULT_CONFIG_PATH", tmp_path / "absent.yaml")
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("PV_EXPORT_CONCURRENCY", "lots")
    assert cli.main(["reindex"]) == cli.EXIT_CONFIG
    assert "PV_EXPORT_CONCURRENCY: must be an integer" in capsys.readouterr().err


# -- --version ---------------------------------------------------------------------------


@pytest.mark.parametrize("commit", [None, "", "unknown"])
def test_version_without_commit(
    commit: str | None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if commit is None:
        monkeypatch.delenv(cli.BUILD_COMMIT_ENV, raising=False)
    else:
        monkeypatch.setenv(cli.BUILD_COMMIT_ENV, commit)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"protect-visits {__version__}"


def test_version_with_commit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(cli.BUILD_COMMIT_ENV, "abc1234")
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"protect-visits {__version__} (abc1234)"
