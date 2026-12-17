"""C0 acceptance 1 and 2: config loading, required keys, ${VAR} expansion."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from protect_visits.config import (
    Config,
    ConfigError,
    PlateDirection,
    expand_env,
    load_config,
    parse_config,
    parse_listen,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "protect-visits.example.yaml"

ENV = {
    "PROTECT_USERNAME": "visits",
    "PROTECT_PASSWORD": "pw-secret",
    "WEBHOOK_SECRET": "s" * 40,
    "CF_ACCESS_TEAM_DOMAIN": "team.cloudflareaccess.com",
    "CF_ACCESS_AUD": "aud-tag",
    "VAPID_PUBLIC_KEY": "pub",
    "VAPID_PRIVATE_KEY": "priv",
    "VAPID_CONTACT": "stefan@example.com",
}

REQUIRED_KEYS = [
    "protect",
    "protect.host",
    "protect.username",
    "protect.password",
    "cameras",
    "cameras[0].key",
    "cameras[0].name",
    "cameras[0].protect_name",
    "cameras[0].order",
    "webhook",
    "webhook.secret",
    "web",
    "web.public_base_url",
    "web.access",
    "web.access.team_domain",
    "web.access.audience",
    "push",
    "push.vapid_public_key",
    "push.vapid_private_key",
    "push.vapid_subject",
]


def example_data() -> dict[str, Any]:
    data = yaml.safe_load(EXAMPLE.read_text())
    assert isinstance(data, dict)
    return data


def _remove(data: dict[str, Any], path: str) -> None:
    parts: list[str | int] = []
    for seg in path.split("."):
        if "[" in seg:
            name, idx = seg.rstrip("]").split("[")
            parts += [name, int(idx)]
        else:
            parts.append(seg)
    node: Any = data
    for part in parts[:-1]:
        node = node[part]
    del node[parts[-1]]


def test_example_loads_from_file() -> None:
    cfg = load_config(EXAMPLE, env=ENV)
    assert isinstance(cfg, Config)
    assert cfg.protect.host == "192.168.1.4"
    assert cfg.protect.port == 443
    assert cfg.protect.username == "visits"
    assert cfg.protect.password == "pw-secret"
    assert cfg.protect.verify_ssl is False
    assert [c.key for c in cfg.cameras] == ["gate", "driveway", "circle", "porch", "garage"]
    gate = cfg.camera("gate")
    assert gate.name == "Gate" and gate.protect_name == "Gate" and gate.order == 1
    assert gate.person_starts_visit is True
    assert gate.plate_direction is PlateDirection.OUTGOING
    assert cfg.camera("driveway").plate_direction is PlateDirection.INCOMING
    assert cfg.camera("circle").plate_direction is PlateDirection.UNKNOWN
    assert cfg.camera_by_protect_name("PORCH") is cfg.camera("porch")
    assert cfg.camera_by_protect_name("nope") is None
    assert cfg.visits.start_types == ["vehicle"]
    assert cfg.visits.extend_types == ["vehicle", "person"]
    assert cfg.visits.quiet_seconds == 30
    assert cfg.visits.max_visit_minutes == 15
    assert cfg.visits.event_poll_seconds == 3
    assert cfg.visits.reconcile_seconds == 60
    assert cfg.visits.reconcile_lookback_minutes == 20
    assert cfg.export.pre_roll_seconds == 5
    assert cfg.export.post_roll_seconds == 5
    assert cfg.export.settle_seconds == 15
    assert cfg.export.concurrency == 2
    assert cfg.export.retries == 3
    assert cfg.export.retry_backoff_seconds == [10, 30, 90]
    assert cfg.render.grid_width == 1920 and cfg.render.grid_height == 1080
    assert cfg.render.sequence_width == 1920 and cfg.render.sequence_height == 1080
    assert cfg.render.fps == 15 and cfg.render.crf == 23 and cfg.render.preset == "veryfast"
    assert cfg.render.min_shot_seconds == 2.0
    assert cfg.render.gap_hold_seconds == 2.0
    assert cfg.render.gap_skip_seconds == 3.0
    assert cfg.render.overlay_font.endswith("DejaVuSans.ttf")
    assert cfg.render.timezone == "America/New_York"
    assert cfg.render.tz.key == "America/New_York"
    assert cfg.webhook.listen_host == "0.0.0.0" and cfg.webhook.listen_port == 8080
    assert cfg.webhook.secret == "s" * 40
    assert cfg.web.listen_port == 8000
    assert cfg.web.public_base_url == "https://cameras.windsor.rusek.org"
    assert cfg.web.access.enforce_jwt is True
    assert cfg.web.access.team_domain == "team.cloudflareaccess.com"
    assert cfg.web.access.audience == "aud-tag"
    assert cfg.push.vapid_public_key == "pub"
    assert cfg.push.vapid_private_key == "priv"
    assert cfg.push.vapid_subject == "mailto:stefan@example.com"
    assert cfg.paths.data_dir == Path("/data")
    assert cfg.paths.state_db == Path("/state/protect-visits.sqlite")
    assert [c.key for c in cfg.cameras_by_order] == [
        "gate",
        "driveway",
        "circle",
        "porch",
        "garage",
    ]


def test_example_loads_with_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    cfg = load_config(EXAMPLE)
    assert cfg.protect.username == "visits"


def test_config_path_from_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("PROTECT_VISITS_CONFIG", str(EXAMPLE))
    assert load_config().protect.host == "192.168.1.4"


@pytest.mark.parametrize("key", REQUIRED_KEYS)
def test_each_required_key_removed_fails_naming_it(key: str) -> None:
    data = example_data()
    _remove(data, key)
    with pytest.raises(ConfigError) as info:
        parse_config(data, env=ENV)
    assert key in str(info.value)


def test_optional_sections_default_to_example_values() -> None:
    data = example_data()
    for section in ("visits", "export", "render", "paths"):
        del data[section]
    for cam in data["cameras"]:
        cam.pop("person_starts_visit")
        cam.pop("plate_direction")
    full = parse_config(example_data(), env=ENV)
    cfg = parse_config(data, env=ENV)
    assert cfg.visits == full.visits
    assert cfg.export == full.export
    assert cfg.render == full.render
    assert cfg.paths == full.paths
    assert all(c.person_starts_visit is False for c in cfg.cameras)
    assert all(c.plate_direction is PlateDirection.UNKNOWN for c in cfg.cameras)


def test_env_expansion_inside_strings() -> None:
    data = example_data()
    data["protect"]["host"] = "${HOST_A}.${HOST_B}"
    data["protect"]["port"] = "${PORT}"
    cfg = parse_config(data, env={**ENV, "HOST_A": "unvr", "HOST_B": "lan", "PORT": "7443"})
    assert cfg.protect.host == "unvr.lan"
    assert cfg.protect.port == 7443
    assert cfg.push.vapid_subject == "mailto:stefan@example.com"


@pytest.mark.parametrize(
    ("var", "key"),
    [
        ("PROTECT_PASSWORD", "protect.password"),
        ("WEBHOOK_SECRET", "webhook.secret"),
        ("VAPID_CONTACT", "push.vapid_subject"),
        ("CF_ACCESS_AUD", "web.access.audience"),
    ],
)
def test_unset_referenced_variable_is_an_error(var: str, key: str) -> None:
    env = {k: v for k, v in ENV.items() if k != var}
    with pytest.raises(ConfigError) as info:
        load_config(EXAMPLE, env=env)
    msg = str(info.value)
    assert var in msg
    assert key in msg


def test_unset_variable_in_list_names_index() -> None:
    data = example_data()
    data["visits"]["start_types"] = ["vehicle", "${MISSING_TYPE}"]
    with pytest.raises(ConfigError, match=r"visits\.start_types\[1\].*MISSING_TYPE"):
        parse_config(data, env=ENV)


def test_expand_env_leaves_non_strings() -> None:
    assert expand_env({"a": 1, "b": [True, None, "${X}"]}, {"X": "y"}) == {
        "a": 1,
        "b": [True, None, "y"],
    }


def test_empty_variable_counts_as_set_but_required_strings_must_be_non_empty() -> None:
    with pytest.raises(ConfigError, match=r"protect\.username"):
        load_config(EXAMPLE, env={**ENV, "PROTECT_USERNAME": ""})


def test_jwt_settings_optional_when_not_enforced() -> None:
    data = example_data()
    data["web"]["access"] = {"enforce_jwt": False}
    cfg = parse_config(data, env=ENV)
    assert cfg.web.access.enforce_jwt is False
    assert cfg.web.access.team_domain is None
    assert cfg.web.access.audience is None


@pytest.mark.parametrize(
    ("mutate", "key"),
    [
        (lambda d: d["webhook"].__setitem__("secret", "short"), "webhook.secret"),
        (
            lambda d: d["cameras"][1].__setitem__("plate_direction", "sideways"),
            "cameras[1].plate_direction",
        ),
        (lambda d: d["cameras"][1].__setitem__("key", "gate"), "cameras"),
        (lambda d: d["cameras"][1].__setitem__("protect_name", "GATE"), "cameras"),
        (lambda d: d["cameras"][2].__setitem__("key", "Bad/Key"), "cameras[2].key"),
        (lambda d: d["render"].__setitem__("timezone", "Mars/Olympus"), "render.timezone"),
        (lambda d: d["protect"].__setitem__("port", "not-a-port"), "protect.port"),
        (lambda d: d["webhook"].__setitem__("listen", "8080"), "webhook.listen"),
        (
            lambda d: d["web"].__setitem__("public_base_url", "cameras.example"),
            "web.public_base_url",
        ),
        (lambda d: d["push"].__setitem__("vapid_subject", "stefan"), "push.vapid_subject"),
        (lambda d: d["visits"].__setitem__("quiet_secs", 30), "visits.quiet_secs"),
        (lambda d: d.__setitem__("cameras", []), "cameras"),
        (lambda d: d["export"].__setitem__("concurrency", 0), "export.concurrency"),
    ],
)
def test_invalid_values_name_the_key(mutate: Any, key: str) -> None:
    data = copy.deepcopy(example_data())
    mutate(data)
    with pytest.raises(ConfigError) as info:
        parse_config(data, env=ENV)
    assert key in str(info.value)


def test_missing_file_and_bad_yaml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "nope.yaml", env=ENV)
    bad = tmp_path / "bad.yaml"
    bad.write_text("protect: [unclosed\n")
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(bad, env=ENV)
    scalar = tmp_path / "scalar.yaml"
    scalar.write_text("42\n")
    with pytest.raises(ConfigError, match="mapping"):
        load_config(scalar, env=ENV)


def test_parse_listen() -> None:
    assert parse_listen("0.0.0.0:8080") == ("0.0.0.0", 8080)
    assert parse_listen("[::]:8000") == ("::", 8000)
    for bad in ("8080", ":80", "host:", "host:99999"):
        with pytest.raises(ValueError):
            parse_listen(bad)
