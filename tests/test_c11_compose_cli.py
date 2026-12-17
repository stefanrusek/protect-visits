"""C11 acceptance 1: ``docker compose config`` accepts the stack (skipped without the docker CLI).

Two cases: ``.env.example`` copied to ``.env`` (local use), and only the
required variables in the environment with no ``.env`` (the Portainer case).
Each runs in a temporary directory with a scrubbed environment, so neither the
repo's own ``.env`` nor the test runner's ``PV_*`` variables leak in.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from c11_deploy import (
    APP_SERVICES,
    COMPOSE_FILE,
    ENV_EXAMPLE,
    SMOKE_OVERRIDE,
    app_vars,
    required_env,
)
from protect_visits.config import config_from_env


def _compose_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "compose", "version"], capture_output=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


pytestmark = pytest.mark.skipif(not _compose_available(), reason="docker compose CLI not found")


def _base_env() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    for key in ("HOME", "DOCKER_CONFIG"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _config(project: Path, env: dict[str, str], *files: Path) -> tuple[dict[str, Any], str]:
    args = ["docker", "compose"]
    for f in files:
        args += ["-f", str(f)]
    result = subprocess.run(
        [*args, "config", "--format", "json"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert isinstance(data, dict)
    return data, result.stderr


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "stack"
    project.mkdir()
    shutil.copy(COMPOSE_FILE, project / "docker-compose.yml")
    return project


def _check_resolved(data: dict[str, Any], project: Path) -> None:
    # Compose always prints a project name; with no top-level name in the file it is
    # the directory's name (Portainer uses the stack's name the same way).
    assert data["name"] == re.sub(r"[^a-z0-9_-]", "", project.name.lower())
    assert set(data["services"]) == {"worker", "web", "cloudflared"}
    for svc in data["services"].values():
        assert "extends" not in svc and "env_file" not in svc
    assert "include" not in data
    assert data["volumes"]["nasnfs"]["driver_opts"]["type"] == "nfs"


def test_config_with_env_example(tmp_path: Path) -> None:
    project = _project(tmp_path)
    shutil.copy(ENV_EXAMPLE, project / ".env")
    data, stderr = _config(project, _base_env(), project / "docker-compose.yml")
    assert "is not set" not in stderr, stderr
    _check_resolved(data, project)
    env = data["services"]["worker"]["environment"]
    assert env["PV_PROTECT_HOST"] == "192.168.1.4"
    assert env["PV_PROTECT_PASSWORD"] == ""


def test_config_with_required_variables_only(tmp_path: Path) -> None:
    project = _project(tmp_path)
    env = {**_base_env(), **required_env()}
    data, stderr = _config(project, env, project / "docker-compose.yml")
    assert "is not set" not in stderr, stderr
    _check_resolved(data, project)

    worker = data["services"]["worker"]
    assert worker["user"] == "1032:1032"
    assert worker["build"]["args"] == {
        "PV_UID": "1032",
        "PV_GID": "1032",
        "PV_BUILD_COMMIT": "unknown",
    }
    port = worker["ports"][0]
    assert (port["host_ip"], port["published"], port["target"]) == ("192.168.1.5", "18080", 8080)
    assert data["volumes"]["nasnfs"]["driver_opts"] == {
        "type": "nfs",
        "o": "addr=10.100.0.5,nfsvers=4",
        "device": ":/volume1/docker/protect-visits",
    }
    assert data["services"]["cloudflared"]["environment"] == {"TUNNEL_TOKEN": "tunnel-token"}
    for service in data["services"].values():
        assert service["labels"] == {"protect-visits.deploy-nonce": "0"}

    names = {v.name for v in app_vars()}
    expected = config_from_env({k: v for k, v in required_env().items() if k in names})
    for service in APP_SERVICES:
        resolved = data["services"][service]["environment"]
        assert config_from_env({k: v or "" for k, v in resolved.items()}) == expected


def test_ci_smoke_override_swaps_the_nas_volume(tmp_path: Path) -> None:
    project = _project(tmp_path)
    env = {**_base_env(), **required_env(), "PV_CF_ACCESS_ENFORCE": "false"}
    data, _ = _config(project, env, project / "docker-compose.yml", SMOKE_OVERRIDE)
    assert "driver_opts" not in data["volumes"]["nasnfs"]
    assert data["services"]["worker"]["environment"]["PV_FAKE_PROTECT"] == "1"
    assert "PV_FAKE_PROTECT" not in data["services"]["web"]["environment"]
