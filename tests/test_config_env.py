"""C0 acceptance 7-11: environment mode (PV_*), PV_CAMERAS and source selection."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from c0_samples import REQUIRED_ENV, make_config
from protect_visits import config as config_mod
from protect_visits.config import (
    DEFAULT_CAMERAS,
    Config,
    ConfigError,
    PlateDirection,
    config_from_env,
    load_config,
    parse_cameras_env,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "protect-visits.example.yaml"

# -- acceptance 7: defaults ---------------------------------------------------------------


def test_required_only_equals_example_file() -> None:
    env_cfg = config_from_env(REQUIRED_ENV)
    file_cfg = load_config(EXAMPLE, env=REQUIRED_ENV)
    assert env_cfg == file_cfg
    assert env_cfg.push.vapid_public_key is None and env_cfg.push.vapid_private_key is None
    assert config_from_env(REQUIRED_ENV) == file_cfg


def test_make_config_ignores_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PV_RENDER_FPS", "5")
    monkeypatch.delenv("PV_PROTECT_USERNAME", raising=False)
    cfg = make_config()
    assert cfg.render.fps == 15
    assert cfg.protect.username == "test-user"


def test_config_from_env_defaults_to_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for k, v in REQUIRED_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("PV_RENDER_FPS", "5")
    assert config_from_env().render.fps == 5


def test_every_default_in_the_table() -> None:
    cfg = config_from_env(REQUIRED_ENV)
    # protect
    assert cfg.protect.host == "192.168.1.4"  # PV_PROTECT_HOST
    assert cfg.protect.port == 443  # PV_PROTECT_PORT
    assert cfg.protect.verify_ssl is False  # PV_PROTECT_VERIFY_SSL
    # PV_CAMERAS
    assert [(c.key, c.name, c.protect_name, c.order) for c in cfg.cameras] == [
        ("gate", "Front Gate", "Front Gate", 1),
        ("entrance", "Entrance Driveway", "Entrance Driveway", 2),
        ("driveway", "Driveway", "Driveway", 3),
        ("circle", "Circle Drive", "Circle Drive", 4),
        ("porch", "Front Door", "Front Door", 5),
        ("garage", "Garage Back", "Garage Back", 6),
    ]
    assert [c.plate_direction for c in cfg.cameras] == [
        PlateDirection.OUTGOING,
        PlateDirection.UNKNOWN,
        PlateDirection.INCOMING,
        PlateDirection.UNKNOWN,
        PlateDirection.UNKNOWN,
        PlateDirection.OUTGOING,
    ]
    assert [c.person_starts_visit for c in cfg.cameras] == [True, False, False, False, False, False]
    # visits
    assert cfg.visits.start_types == ["vehicle"]  # PV_VISIT_START_TYPES
    assert cfg.visits.extend_types == ["vehicle", "person"]  # PV_VISIT_EXTEND_TYPES
    assert cfg.visits.quiet_seconds == 30  # PV_VISIT_QUIET_SECONDS
    assert cfg.visits.max_visit_minutes == 15  # PV_VISIT_MAX_MINUTES
    assert cfg.visits.event_poll_seconds == 3  # PV_EVENT_POLL_SECONDS
    assert cfg.visits.reconcile_seconds == 60  # PV_RECONCILE_SECONDS
    assert cfg.visits.reconcile_lookback_minutes == 20  # PV_RECONCILE_LOOKBACK_MINUTES
    # export
    assert cfg.export.pre_roll_seconds == 5  # PV_EXPORT_PRE_ROLL_SECONDS
    assert cfg.export.post_roll_seconds == 5  # PV_EXPORT_POST_ROLL_SECONDS
    assert cfg.export.settle_seconds == 15  # PV_EXPORT_SETTLE_SECONDS
    assert cfg.export.concurrency == 2  # PV_EXPORT_CONCURRENCY
    assert cfg.export.retries == 3  # PV_EXPORT_RETRIES
    assert cfg.export.retry_backoff_seconds == [10, 30, 90]  # PV_EXPORT_RETRY_BACKOFF_SECONDS
    # render
    assert cfg.render.grid_width == cfg.render.sequence_width == 1920  # PV_RENDER_WIDTH
    assert cfg.render.grid_height == cfg.render.sequence_height == 1080  # PV_RENDER_HEIGHT
    assert cfg.render.fps == 15  # PV_RENDER_FPS
    assert cfg.render.crf == 23  # PV_RENDER_CRF
    assert cfg.render.preset == "veryfast"  # PV_RENDER_PRESET
    assert cfg.render.min_shot_seconds == 2.0  # PV_MIN_SHOT_SECONDS
    assert cfg.render.gap_hold_seconds == 2.0  # PV_GAP_HOLD_SECONDS
    assert cfg.render.gap_skip_seconds == 3.0  # PV_GAP_SKIP_SECONDS
    assert cfg.render.timezone == "America/New_York"  # PV_TIMEZONE
    # web and access
    assert cfg.web.public_base_url == "https://cameras.windsor.rusek.org"  # PV_PUBLIC_BASE_URL
    assert cfg.web.worker_url == "http://worker:8080"  # PV_WORKER_URL
    assert cfg.web.access.enforce_jwt is True  # PV_CF_ACCESS_ENFORCE
    assert (  # PV_CF_ACCESS_JWKS_URL
        cfg.web.access.jwks_url == "https://test.cloudflareaccess.com/cdn-cgi/access/certs"
    )
    # push
    assert cfg.push.vapid_public_key is None  # PV_VAPID_PUBLIC_KEY
    assert cfg.push.vapid_private_key is None  # PV_VAPID_PRIVATE_KEY
    assert cfg.push.vapid_subject == "https://cameras.windsor.rusek.org"  # PV_VAPID_SUBJECT
    assert cfg.log_level == "info"  # PV_LOG_LEVEL
    # fixed in environment mode
    assert cfg.webhook.listen == "0.0.0.0:8080"
    assert cfg.web.listen == "0.0.0.0:8000"
    assert cfg.paths.data_dir == Path("/data")
    assert cfg.paths.state_db == Path("/state/protect-visits.sqlite")
    assert cfg.render.overlay_font == "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def test_required_values_are_used() -> None:
    cfg = make_config()
    assert cfg.protect.username == REQUIRED_ENV["PV_PROTECT_USERNAME"]
    assert cfg.protect.password == REQUIRED_ENV["PV_PROTECT_PASSWORD"]
    assert cfg.webhook.secret == REQUIRED_ENV["PV_WEBHOOK_SECRET"]
    assert cfg.web.access.team_domain == "test.cloudflareaccess.com"
    assert cfg.web.access.audience == "test-aud"


Getter = Callable[[Config], Any]

OVERRIDES: list[tuple[str, str, Getter, Any]] = [
    ("PV_PROTECT_HOST", "unvr.lan", lambda c: c.protect.host, "unvr.lan"),
    ("PV_PROTECT_PORT", " 7443 ", lambda c: c.protect.port, 7443),
    ("PV_PROTECT_VERIFY_SSL", "yes", lambda c: c.protect.verify_ssl, True),
    ("PV_CAMERAS", "gate:Gate", lambda c: [x.key for x in c.cameras], ["gate"]),
    ("PV_VISIT_START_TYPES", "vehicle,person", lambda c: c.visits.start_types,
     ["vehicle", "person"]),
    ("PV_VISIT_EXTEND_TYPES", " vehicle , person , animal ", lambda c: c.visits.extend_types,
     ["vehicle", "person", "animal"]),
    ("PV_VISIT_QUIET_SECONDS", "45", lambda c: c.visits.quiet_seconds, 45),
    ("PV_VISIT_MAX_MINUTES", "20", lambda c: c.visits.max_visit_minutes, 20),
    ("PV_EVENT_POLL_SECONDS", "1.5", lambda c: c.visits.event_poll_seconds, 1.5),
    ("PV_RECONCILE_SECONDS", "120", lambda c: c.visits.reconcile_seconds, 120),
    ("PV_RECONCILE_LOOKBACK_MINUTES", "30", lambda c: c.visits.reconcile_lookback_minutes, 30),
    ("PV_EXPORT_PRE_ROLL_SECONDS", "2", lambda c: c.export.pre_roll_seconds, 2),
    ("PV_EXPORT_POST_ROLL_SECONDS", "3", lambda c: c.export.post_roll_seconds, 3),
    ("PV_EXPORT_SETTLE_SECONDS", "20", lambda c: c.export.settle_seconds, 20),
    ("PV_EXPORT_CONCURRENCY", "4", lambda c: c.export.concurrency, 4),
    ("PV_EXPORT_RETRIES", "0", lambda c: c.export.retries, 0),
    ("PV_EXPORT_RETRY_BACKOFF_SECONDS", " 5, 15 ,45.5", lambda c: c.export.retry_backoff_seconds,
     [5, 15, 45.5]),
    ("PV_RENDER_WIDTH", "1280",
     lambda c: (c.render.grid_width, c.render.sequence_width), (1280, 1280)),
    ("PV_RENDER_HEIGHT", "720",
     lambda c: (c.render.grid_height, c.render.sequence_height), (720, 720)),
    ("PV_RENDER_FPS", "30", lambda c: c.render.fps, 30),
    ("PV_RENDER_CRF", "28", lambda c: c.render.crf, 28),
    ("PV_RENDER_PRESET", "fast", lambda c: c.render.preset, "fast"),
    ("PV_MIN_SHOT_SECONDS", "1", lambda c: c.render.min_shot_seconds, 1.0),
    ("PV_GAP_HOLD_SECONDS", "1.5", lambda c: c.render.gap_hold_seconds, 1.5),
    ("PV_GAP_SKIP_SECONDS", "4", lambda c: c.render.gap_skip_seconds, 4.0),
    ("PV_TIMEZONE", "Europe/Prague", lambda c: c.render.tz.key, "Europe/Prague"),
    ("PV_PUBLIC_BASE_URL", "https://cams.example/",
     lambda c: (c.web.public_base_url, c.push.vapid_subject),
     ("https://cams.example", "https://cams.example")),
    ("PV_WORKER_URL", "http://10.0.0.7:18080/", lambda c: c.web.worker_url,
     "http://10.0.0.7:18080"),
    ("PV_CF_ACCESS_JWKS_URL", "https://keys.example/certs", lambda c: c.web.access.jwks_url,
     "https://keys.example/certs"),
    ("PV_VAPID_SUBJECT", "mailto:a@b.example", lambda c: c.push.vapid_subject,
     "mailto:a@b.example"),
    ("PV_LOG_LEVEL", "DEBUG", lambda c: c.log_level, "debug"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("var", "value", "getter", "expected"), OVERRIDES, ids=[o[0] for o in OVERRIDES]
)
def test_each_variable_is_read(var: str, value: str, getter: Getter, expected: Any) -> None:
    assert getter(make_config(**{var: value})) == expected


@pytest.mark.parametrize("var", [o[0] for o in OVERRIDES])
def test_empty_optional_variable_uses_default(var: str) -> None:
    assert config_from_env({**REQUIRED_ENV, var: ""}) == config_from_env(REQUIRED_ENV)


def test_vapid_keys_both_set() -> None:
    cfg = make_config(PV_VAPID_PUBLIC_KEY="pub", PV_VAPID_PRIVATE_KEY="priv")
    assert (cfg.push.vapid_public_key, cfg.push.vapid_private_key) == ("pub", "priv")


# -- acceptance 8: required variables ----------------------------------------------------


@pytest.mark.parametrize("var", sorted(REQUIRED_ENV))
@pytest.mark.parametrize("how", ["unset", "empty"])
def test_each_required_variable_missing_fails_naming_it(var: str, how: str) -> None:
    env = {k: v for k, v in REQUIRED_ENV.items() if k != var}
    if how == "empty":
        env[var] = ""
    with pytest.raises(ConfigError) as info:
        config_from_env(env)
    assert var in str(info.value)
    assert sum(name in str(info.value) for name in REQUIRED_ENV) == 1


def test_all_missing_are_reported_together() -> None:
    with pytest.raises(ConfigError) as info:
        config_from_env({})
    for var in REQUIRED_ENV:
        assert var in str(info.value)


@pytest.mark.parametrize("value", ["false", "0", "no", "FALSE"])
def test_access_values_not_required_when_not_enforcing(value: str) -> None:
    env = {
        k: v
        for k, v in REQUIRED_ENV.items()
        if k not in ("PV_CF_ACCESS_TEAM_DOMAIN", "PV_CF_ACCESS_AUD")
    }
    cfg = config_from_env({**env, "PV_CF_ACCESS_ENFORCE": value})
    assert cfg.web.access.enforce_jwt is False
    assert cfg.web.access.team_domain is None
    assert cfg.web.access.audience is None
    assert cfg.web.access.jwks_url is None


def test_access_values_still_used_when_not_enforcing() -> None:
    cfg = make_config(PV_CF_ACCESS_ENFORCE="false")
    assert cfg.web.access.team_domain == "test.cloudflareaccess.com"
    assert cfg.web.access.jwks_url == "https://test.cloudflareaccess.com/cdn-cgi/access/certs"


# -- acceptance 9: PV_CAMERAS -----------------------------------------------------------


def test_default_cameras_string() -> None:
    cams = parse_cameras_env(DEFAULT_CAMERAS)
    assert cams == config_from_env(REQUIRED_ENV).cameras
    assert [c.order for c in cams] == [1, 2, 3, 4, 5, 6]


def test_cameras_whitespace_is_trimmed() -> None:
    cams = parse_cameras_env(
        "  gate : Gate : outgoing : person ,driveway:  Front Drive  ,\tporch:Porch:person  "
    )
    assert [(c.key, c.name, c.protect_name, c.order) for c in cams] == [
        ("gate", "Gate", "Gate", 1),
        ("driveway", "Front Drive", "Front Drive", 2),
        ("porch", "Porch", "Porch", 3),
    ]
    assert [c.person_starts_visit for c in cams] == [True, False, True]
    assert [c.plate_direction for c in cams] == [
        PlateDirection.OUTGOING,
        PlateDirection.UNKNOWN,
        PlateDirection.UNKNOWN,
    ]


def test_cameras_name_person_without_direction() -> None:
    (cam,) = parse_cameras_env("side-gate-2:Side Gate:person")
    assert cam.key == "side-gate-2"
    assert cam.person_starts_visit is True
    assert cam.plate_direction is PlateDirection.UNKNOWN


@pytest.mark.parametrize("direction", [d.value for d in PlateDirection])
def test_cameras_every_direction(direction: str) -> None:
    (cam,) = parse_cameras_env(f"gate:Gate:{direction}")
    assert cam.plate_direction is PlateDirection(direction)
    assert cam.person_starts_visit is False
    (cam,) = parse_cameras_env(f"gate:Gate:{direction}:person")
    assert cam.plate_direction is PlateDirection(direction)
    assert cam.person_starts_visit is True


def test_cameras_stray_comma_is_ignored() -> None:
    assert [c.key for c in parse_cameras_env("gate:Gate,,porch:Porch,")] == ["gate", "porch"]


def test_cameras_lookup_helpers_work() -> None:
    cfg = make_config(PV_CAMERAS="porch:Porch,gate:Front Gate:incoming")
    assert [c.key for c in cfg.cameras_by_order] == ["porch", "gate"]
    assert cfg.camera("gate").name == "Front Gate"
    assert cfg.camera_by_protect_name("front gate") is cfg.camera("gate")


@pytest.mark.parametrize(
    ("value", "entry", "fragment"),
    [
        (" , ", None, "no cameras"),
        ("gate:Gate,gate:Other", "gate:Other", "duplicate key"),
        ("gate:Gate,front:GATE", "front:GATE", "duplicate Protect name"),
        ("gate:Gate:sideways", "gate:Gate:sideways", "unknown flag 'sideways'"),
        ("gate:Gate:outgoing:dog", "gate:Gate:outgoing:dog", "unknown flag 'dog'"),
        ("gate:Gate:person:outgoing", "gate:Gate:person:outgoing", "unknown flag"),
        ("gate:Gate:outgoing:person:x", "gate:Gate:outgoing:person:x", "too many"),
        ("gate", "gate", "key:Protect name"),
        ("gate:", "gate:", "empty field"),
        ("gate:Gate:", "gate:Gate:", "empty field"),
        (":Gate", ":Gate", "empty field"),
        ("Gate:Gate", "Gate:Gate", "key 'Gate'"),
        ("ga_te:Gate", "ga_te:Gate", "key 'ga_te'"),
        ("ga te:Gate", "ga te:Gate", "key 'ga te'"),
    ],
)
def test_cameras_errors_name_variable_and_entry(
    value: str, entry: str | None, fragment: str
) -> None:
    with pytest.raises(ConfigError) as info:
        parse_cameras_env(value)
    msg = str(info.value)
    assert msg.startswith("PV_CAMERAS: ")
    if entry is not None:
        assert repr(entry) in msg
    assert fragment in msg
    # and through config_from_env
    with pytest.raises(ConfigError, match="PV_CAMERAS"):
        make_config(PV_CAMERAS=value)


# -- acceptance 10: bad values -------------------------------------------------------------


@pytest.mark.parametrize(
    ("var", "value", "fragment"),
    [
        ("PV_PROTECT_PORT", "https", "must be an integer"),
        ("PV_PROTECT_PORT", "443.0", "must be an integer"),
        ("PV_PROTECT_PORT", "70000", ""),
        ("PV_VISIT_QUIET_SECONDS", "soon", "must be a number"),
        ("PV_VISIT_QUIET_SECONDS", "nan", "finite"),
        ("PV_VISIT_QUIET_SECONDS", "-1", ""),
        ("PV_VISIT_MAX_MINUTES", "0", ""),
        ("PV_EXPORT_CONCURRENCY", "0", ""),
        ("PV_EXPORT_CONCURRENCY", "two", "must be an integer"),
        ("PV_EXPORT_RETRIES", "-1", ""),
        ("PV_EXPORT_RETRY_BACKOFF_SECONDS", "10,x,90", "'x' is not a number"),
        ("PV_EXPORT_RETRY_BACKOFF_SECONDS", ",", "at least one"),
        ("PV_VISIT_START_TYPES", " , ", "at least one"),
        ("PV_RENDER_WIDTH", "1.5", "must be an integer"),
        ("PV_RENDER_HEIGHT", "0", ""),
        ("PV_RENDER_CRF", "99", ""),
        ("PV_RENDER_FPS", "fast", "must be an integer"),
        ("PV_MIN_SHOT_SECONDS", "2s", "must be a number"),
        ("PV_TIMEZONE", "Mars/Olympus", "unknown time zone"),
        ("PV_PROTECT_VERIFY_SSL", "maybe", "must be true or false"),
        ("PV_PROTECT_VERIFY_SSL", "2", "must be true or false"),
        ("PV_CF_ACCESS_ENFORCE", "on", "must be true or false"),
        ("PV_PUBLIC_BASE_URL", "cameras.example", "https://"),
        ("PV_WORKER_URL", "worker:8080", "http://"),
        ("PV_WORKER_URL", "ftp://worker:8080", "http://"),
        ("PV_WORKER_URL", "http://", "http://"),
        ("PV_WORKER_URL", "http://worker:99999", "http://"),
        ("PV_WORKER_URL", "http://worker:8080/?x=1", "http://"),
        ("PV_VAPID_SUBJECT", "stefan", "mailto:"),
        ("PV_CF_ACCESS_JWKS_URL", "http://keys.example", "https://"),
        ("PV_LOG_LEVEL", "loud", "debug, info"),
        ("PV_WEBHOOK_SECRET", "too-short-secret", "32"),
    ],
)
def test_bad_values_fail_naming_the_variable(var: str, value: str, fragment: str) -> None:
    with pytest.raises(ConfigError) as info:
        make_config(**{var: value})
    msg = str(info.value)
    assert f"{var}: " in msg
    assert fragment in msg
    if var == "PV_WEBHOOK_SECRET":
        assert value not in msg  # secrets are not echoed


@pytest.mark.parametrize(
    ("value", "expected"),
    [("true", True), ("TRUE", True), ("1", True), ("Yes", True), (" yes ", True),
     ("false", False), ("False", False), ("0", False), ("no", False), ("NO", False)],
)  # fmt: skip
def test_boolean_spellings(value: str, expected: bool) -> None:
    assert make_config(PV_PROTECT_VERIFY_SSL=value).protect.verify_ssl is expected


@pytest.mark.parametrize("var", ["PV_VAPID_PUBLIC_KEY", "PV_VAPID_PRIVATE_KEY"])
def test_only_one_vapid_key_fails(var: str) -> None:
    with pytest.raises(ConfigError) as info:
        make_config(**{var: "only-one"})
    msg = str(info.value)
    assert "PV_VAPID_PUBLIC_KEY" in msg and "PV_VAPID_PRIVATE_KEY" in msg
    assert "both or neither" in msg
    assert "only-one" not in msg


def test_several_bad_values_reported_together() -> None:
    with pytest.raises(ConfigError) as info:
        make_config(PV_PROTECT_PORT="x", PV_RENDER_FPS="y", PV_CAMERAS="Bad:Key")
    msg = str(info.value)
    assert "PV_PROTECT_PORT" in msg and "PV_RENDER_FPS" in msg and "PV_CAMERAS" in msg


def test_render_width_range_error_is_reported_once() -> None:
    with pytest.raises(ConfigError) as info:
        make_config(PV_RENDER_WIDTH="0")
    assert str(info.value).count("PV_RENDER_WIDTH") == 1


# -- acceptance 11: source selection -------------------------------------------------------


def _write_yaml(path: Path, host: str) -> Path:
    path.write_text(EXAMPLE.read_text().replace("host: 192.168.1.4", f"host: {host}"))
    return path


def test_protect_visits_config_wins_over_default_path(tmp_path: Path) -> None:
    named = _write_yaml(tmp_path / "named.yaml", "named.lan")
    default = _write_yaml(tmp_path / "default.yaml", "default.lan")
    env = {**REQUIRED_ENV, "PROTECT_VISITS_CONFIG": str(named), "PV_PROTECT_HOST": "env.lan"}
    assert load_config(env=env, default_path=default).protect.host == "named.lan"


def test_explicit_path_wins_over_protect_visits_config(tmp_path: Path) -> None:
    named = _write_yaml(tmp_path / "named.yaml", "named.lan")
    cli_path = _write_yaml(tmp_path / "cli.yaml", "cli.lan")
    env = {**REQUIRED_ENV, "PROTECT_VISITS_CONFIG": str(named)}
    assert load_config(cli_path, env=env).protect.host == "cli.lan"


def test_protect_visits_config_must_exist(tmp_path: Path) -> None:
    default = _write_yaml(tmp_path / "default.yaml", "default.lan")
    env = {**REQUIRED_ENV, "PROTECT_VISITS_CONFIG": str(tmp_path / "missing.yaml")}
    with pytest.raises(ConfigError, match="cannot read config file"):
        load_config(env=env, default_path=default)


def test_default_path_used_when_it_exists(tmp_path: Path) -> None:
    default = _write_yaml(tmp_path / "default.yaml", "default.lan")
    env = {**REQUIRED_ENV, "PROTECT_VISITS_CONFIG": "", "PV_PROTECT_HOST": "env.lan"}
    assert load_config(env=env, default_path=default).protect.host == "default.lan"


def test_environment_mode_when_no_file(tmp_path: Path) -> None:
    env = {**REQUIRED_ENV, "PV_PROTECT_HOST": "env.lan"}
    cfg = load_config(env=env, default_path=tmp_path / "absent.yaml")
    assert cfg.protect.host == "env.lan"


def test_environment_mode_errors_name_variables(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="PV_WEBHOOK_SECRET"):
        load_config(env={}, default_path=tmp_path / "absent.yaml")


def test_default_path_module_constant_is_patchable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = _write_yaml(tmp_path / "default.yaml", "default.lan")
    monkeypatch.setattr(config_mod, "DEFAULT_CONFIG_PATH", default)
    assert load_config(env=REQUIRED_ENV).protect.host == "default.lan"
    monkeypatch.setattr(config_mod, "DEFAULT_CONFIG_PATH", tmp_path / "absent.yaml")
    assert load_config(env={**REQUIRED_ENV, "PV_PROTECT_HOST": "env.lan"}).protect.host == (
        "env.lan"
    )


def test_load_config_reads_process_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PROTECT_VISITS_CONFIG", raising=False)
    for k, v in REQUIRED_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("PV_RENDER_FPS", "10")
    assert load_config(default_path=tmp_path / "absent.yaml").render.fps == 10
