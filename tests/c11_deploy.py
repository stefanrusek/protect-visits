"""Shared expectations for the C11 deployment tests.

The expected variables come from one place each, so the compose file,
``.env.example``, the README and the config code cannot drift apart:

- app settings: :data:`protect_visits.config._ENV_VARS` (the code that reads them);
- deployment settings: :data:`DEPLOY_VARS` below (read only by compose);
- both are checked against the tables in ``docs/SPEC.md`` 4.1.1.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from protect_visits import config as config_mod

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = ROOT / "docker-compose.yml"
ENV_EXAMPLE = ROOT / ".env.example"
README = ROOT / "README.md"
SPEC = ROOT / "docs" / "SPEC.md"
DOCKERFILE = ROOT / "Dockerfile"
SMOKE_OVERRIDE = ROOT / ".github" / "smoke" / "compose.smoke.yml"

APP_SERVICES = ("worker", "web")


@dataclass(frozen=True)
class Var:
    name: str
    default: str | None  # literal default; None when there is none
    required: bool  # startup (or compose's cloudflared) cannot do without it
    secret: bool  # must be blank in committed files


# Deployment variables (spec 4.1.1, second table). Read only by docker-compose.yml.
DEPLOY_VARS: tuple[Var, ...] = (
    Var("PV_CLOUDFLARE_TUNNEL_TOKEN", None, required=True, secret=True),
    Var("PV_LAN_IP", "192.168.1.5", required=False, secret=False),
    Var("PV_WEBHOOK_PORT", "18080", required=False, secret=False),
    Var("PV_NAS_ADDR", "10.100.0.5", required=False, secret=False),
    Var("PV_NAS_EXPORT_PATH", "/volume1/docker/protect-visits", required=False, secret=False),
    Var("PV_UID", "1032", required=False, secret=False),
    Var("PV_GID", "1032", required=False, secret=False),
    Var("PV_BUILD_COMMIT", "unknown", required=False, secret=False),
    Var("PV_DEPLOY_NONCE", "0", required=False, secret=False),
)

# App variables whose values are secret (or account-specific); blank when committed.
_SECRET_APP_VARS = frozenset(
    {
        "PV_PROTECT_USERNAME",
        "PV_PROTECT_PASSWORD",
        "PV_WEBHOOK_SECRET",
        "PV_CF_ACCESS_TEAM_DOMAIN",
        "PV_CF_ACCESS_AUD",
        "PV_VAPID_PUBLIC_KEY",
        "PV_VAPID_PRIVATE_KEY",
    }
)

REQUIRED_APP = frozenset(config_mod._ALWAYS_REQUIRED) | frozenset(
    config_mod._REQUIRED_WHEN_ENFORCING
)


def app_vars() -> tuple[Var, ...]:
    """The app settings, straight from the config code (spec 4.1.1, first table)."""
    return tuple(
        Var(
            v.name,
            v.default,
            required=v.name in REQUIRED_APP,
            secret=v.name in _SECRET_APP_VARS,
        )
        for v in config_mod._ENV_VARS
    )


def all_vars() -> tuple[Var, ...]:
    return app_vars() + DEPLOY_VARS


def required_env() -> dict[str, str]:
    """Dummy values for every required variable (what Portainer must be given)."""
    return {
        "PV_PROTECT_USERNAME": "protect-user",
        "PV_PROTECT_PASSWORD": "protect-password",
        "PV_WEBHOOK_SECRET": "w" * 40,
        "PV_CF_ACCESS_TEAM_DOMAIN": "team.cloudflareaccess.com",
        "PV_CF_ACCESS_AUD": "aud-tag",
        "PV_CLOUDFLARE_TUNNEL_TOKEN": "tunnel-token",
    }


def ref(name: str, default: str | None = None) -> str:
    """``${NAME}``, or ``${NAME:-default}`` when ``default`` is given."""
    if default is None:
        return "${" + name + "}"
    return "${" + name + ":-" + default + "}"


def expected_compose_value(var: Var) -> str:
    """How compose passes ``var`` (spec C11): bare when required, else with its default."""
    if var.required:
        return ref(var.name)
    return ref(var.name, var.default or "")


def load_compose() -> dict[str, Any]:
    data = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


# ``${VAR}``, ``${VAR:-default}`` and ``${VAR-default}`` (the forms compose supports here).
_INTERP_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?-)([^}]*))?\}")


def interpolate(text: str, env: Mapping[str, str]) -> str:
    """Resolve ``${...}`` like Compose does for the forms this repo uses."""

    def repl(m: re.Match[str]) -> str:
        name, op, default = m.group(1), m.group(2), m.group(3)
        value = env.get(name)
        if op == ":-":
            return value if value else default
        if op == "-":
            return value if value is not None else default
        return value or ""

    return _INTERP_RE.sub(repl, text)


def compose_refs(text: str) -> set[str]:
    """Every variable name referenced with ``${...}`` in ``text``."""
    return {m.group(1) for m in _INTERP_RE.finditer(text)}


def parse_env_file(path: Path) -> list[tuple[str, str]]:
    """``KEY=value`` lines of a dotenv file, in order (comments and blanks skipped)."""
    out: list[tuple[str, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        assert sep, f"not KEY=value: {raw!r}"
        out.append((key.strip(), value))
    return out


def markdown_table_rows(text: str, heading: str) -> list[list[str]]:
    """Rows (cells stripped) of every table under ``heading`` up to the next heading
    of the same or a higher level."""
    lines = text.splitlines()
    level = len(heading) - len(heading.lstrip("#"))
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == heading)
    except StopIteration:
        raise AssertionError(f"heading {heading!r} not found") from None
    rows: list[list[str]] = []
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            if hashes <= level:
                break
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if all(set(c) <= {"-", ":", " "} for c in cells):
            continue  # separator row
        rows.append(cells)
    return rows


_BACKTICKED = re.compile(r"^`([^`]*)`$")


def literal(cell: str) -> str | None:
    """The literal inside a cell that is exactly one backticked value."""
    m = _BACKTICKED.match(cell)
    return m.group(1) if m else None
