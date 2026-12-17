"""C11 acceptance 2: ``docker-compose.yml`` follows the Portainer rules and the 4.1.1 tables.

Static checks with PyYAML (no Docker needed). The expected variables come from
``protect_visits.config`` (app settings) and ``c11_deploy.DEPLOY_VARS``
(deployment settings), which ``test_c11_spec_tables`` checks against the spec.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
import yaml

from c11_deploy import (
    APP_SERVICES,
    COMPOSE_FILE,
    DEPLOY_VARS,
    all_vars,
    app_vars,
    compose_refs,
    expected_compose_value,
    interpolate,
    load_compose,
    ref,
    required_env,
)
from protect_visits.config import config_from_env

DEPLOY = {v.name: v for v in DEPLOY_VARS}
APP = {v.name: v for v in app_vars()}


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    return load_compose()


def _services(compose: dict[str, Any]) -> dict[str, dict[str, Any]]:
    services = compose["services"]
    assert isinstance(services, dict)
    return services


# -- Portainer's compose rules ------------------------------------------------------------


def test_one_flat_file_without_merges_or_name(compose: dict[str, Any]) -> None:
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    code = "\n".join(
        line.split(" #")[0] for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    assert set(compose) == {"services", "volumes"}, "only services and volumes at the top"
    assert "name" not in compose
    for word in ("include", "extends", "env_file"):
        assert not re.search(rf"^\s*{word}\s*:", code, re.MULTILINE), word
    for tag in ("!override", "!reset", "!merge", "!"):
        assert tag not in code
    assert "<<" not in code, "no YAML merge keys"
    # No anchors or aliases either: every block is written out in full.
    for event in yaml.parse(text):
        assert not isinstance(event, yaml.AliasEvent)
        assert getattr(event, "anchor", None) is None
        event_tag = getattr(event, "tag", None)
        assert event_tag is None or not str(event_tag).startswith("!"), event_tag


def test_services(compose: dict[str, Any]) -> None:
    assert set(_services(compose)) == {"worker", "web", "cloudflared"}
    for name, svc in _services(compose).items():
        assert svc.get("restart") == "unless-stopped", name
        assert "env_file" not in svc, name
        assert "extends" not in svc, name


def test_every_service_has_the_deploy_nonce_label(compose: dict[str, Any]) -> None:
    for name, svc in _services(compose).items():
        assert svc["labels"] == {"protect-visits.deploy-nonce": "${PV_DEPLOY_NONCE:-0}"}, name


def test_no_test_only_variables(compose: dict[str, Any]) -> None:
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert "PV_FAKE" not in text
    assert "PROTECT_VISITS_CONFIG" not in text, "environment mode only, no config file"


# -- app services ---------------------------------------------------------------------------


@pytest.mark.parametrize("service", APP_SERVICES)
def test_app_service_environment_matches_4_1_1(compose: dict[str, Any], service: str) -> None:
    env = _services(compose)[service]["environment"]
    assert isinstance(env, dict), "explicit mapping, one line per variable"
    expected = {v.name: expected_compose_value(v) for v in app_vars()}
    expected["TZ"] = ref("PV_TIMEZONE", APP["PV_TIMEZONE"].default)
    assert env == expected


def test_required_app_variables_are_bare(compose: dict[str, Any]) -> None:
    env = _services(compose)["worker"]["environment"]
    required = sorted(name for name, value in env.items() if ":-" not in value)
    assert required == sorted(
        [
            "PV_PROTECT_USERNAME",
            "PV_PROTECT_PASSWORD",
            "PV_WEBHOOK_SECRET",
            "PV_CF_ACCESS_TEAM_DOMAIN",
            "PV_CF_ACCESS_AUD",
        ]
    )
    for name in required:
        assert env[name] == ref(name)


@pytest.mark.parametrize("service", APP_SERVICES)
def test_app_service_shape(compose: dict[str, Any], service: str) -> None:
    svc = _services(compose)[service]
    assert svc["build"] == {
        "context": ".",
        "args": {
            name: ref(name, DEPLOY[name].default)
            for name in ("PV_UID", "PV_GID", "PV_BUILD_COMMIT")
        },
    }
    assert svc["image"] == "protect-visits:local"
    assert svc["command"] == ["protect-visits", service]
    assert svc["user"] == "${PV_UID:-1032}:${PV_GID:-1032}"
    assert svc["volumes"] == ["nasnfs:/data", "state:/state"]
    assert "depends_on" not in svc


def test_both_app_services_share_build_env_user_and_volumes(compose: dict[str, Any]) -> None:
    worker, web = (_services(compose)[s] for s in APP_SERVICES)
    for key in ("build", "image", "environment", "user", "volumes", "labels", "restart"):
        assert worker[key] == web[key], key


@pytest.mark.parametrize(("service", "port"), [("worker", 8080), ("web", 8000)])
def test_healthchecks_use_python_urllib(compose: dict[str, Any], service: str, port: int) -> None:
    hc = _services(compose)[service]["healthcheck"]
    test = hc["test"]
    assert test[:3] == ["CMD", "python", "-c"]
    code = test[3]
    assert "urllib.request" in code
    assert f"http://127.0.0.1:{port}/healthz" in code
    compile(code, "<healthcheck>", "exec")
    assert "curl" not in str(test) and "wget" not in str(test)
    for key in ("interval", "timeout", "retries", "start_period"):
        assert key in hc


# -- ports ----------------------------------------------------------------------------------


def test_only_the_worker_publishes_a_port_bound_to_the_lan_ip(compose: dict[str, Any]) -> None:
    services = _services(compose)
    assert services["worker"]["ports"] == [
        "${PV_LAN_IP:-192.168.1.5}:${PV_WEBHOOK_PORT:-18080}:8080"
    ]
    assert services["worker"]["ports"][0].startswith("${PV_LAN_IP")
    for name in ("web", "cloudflared"):
        assert "ports" not in services[name], name
        assert services[name].get("network_mode") is None, name


# -- cloudflared ----------------------------------------------------------------------------


def test_cloudflared_token_mode(compose: dict[str, Any]) -> None:
    svc = _services(compose)["cloudflared"]
    assert svc["image"] == "cloudflare/cloudflared:latest"
    assert svc["command"] == ["tunnel", "--no-autoupdate", "run"]
    assert svc["environment"] == {"TUNNEL_TOKEN": "${PV_CLOUDFLARE_TUNNEL_TOKEN}"}
    assert svc["depends_on"] == {"web": {"condition": "service_healthy"}}
    assert "build" not in svc and "volumes" not in svc


# -- volumes --------------------------------------------------------------------------------


def test_volumes(compose: dict[str, Any]) -> None:
    assert compose["volumes"] == {
        "nasnfs": {
            "driver_opts": {
                "type": "nfs",
                "o": "addr=${PV_NAS_ADDR:-10.100.0.5},nfsvers=4",
                "device": ":${PV_NAS_EXPORT_PATH:-/volume1/docker/protect-visits}",
            }
        },
        "state": {},
    }


# -- variables, across the whole file -------------------------------------------------------


def test_every_variable_is_referenced_and_nothing_else() -> None:
    refs = compose_refs(COMPOSE_FILE.read_text(encoding="utf-8"))
    assert refs == {v.name for v in all_vars()}


def test_every_reference_uses_the_4_1_1_default() -> None:
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    by_name = {v.name: v for v in all_vars()}
    seen = 0
    for m in re.finditer(r"\$\{([A-Za-z0-9_]+)(:?-)?([^}]*)\}", text):
        name, op, default = m.group(1), m.group(2), m.group(3)
        var = by_name[name]
        if var.required:
            assert op is None and default == "", f"{name} must be bare: {m.group(0)}"
        else:
            assert op == ":-", f"{name} must use ':-': {m.group(0)}"
            assert default == (var.default or ""), m.group(0)
        seen += 1
    assert seen > len(by_name)


def test_resolved_environment_gives_the_default_config(compose: dict[str, Any]) -> None:
    """Compose's defaults, resolved, load to the same Config as the code's own defaults."""
    env_in = required_env()
    app_required = {k: v for k, v in env_in.items() if k in APP}
    expected = config_from_env(app_required)
    for service in APP_SERVICES:
        raw = _services(compose)[service]["environment"]
        resolved = {k: interpolate(str(v), env_in) for k, v in raw.items()}
        assert config_from_env(resolved) == expected, service
        assert resolved["TZ"] == expected.render.timezone


def test_resolved_environment_follows_stack_variables(compose: dict[str, Any]) -> None:
    env_in = {
        **required_env(),
        "PV_RENDER_FPS": "5",
        "PV_CF_ACCESS_ENFORCE": "false",
        "PV_CF_ACCESS_TEAM_DOMAIN": "",
        "PV_CF_ACCESS_AUD": "",
        "PV_TIMEZONE": "Europe/Warsaw",
    }
    raw = _services(compose)["web"]["environment"]
    resolved = {k: interpolate(str(v), env_in) for k, v in raw.items()}
    cfg = config_from_env(resolved)
    assert cfg.render.fps == 5
    assert cfg.web.access.enforce_jwt is False
    assert cfg.render.timezone == "Europe/Warsaw" and resolved["TZ"] == "Europe/Warsaw"
