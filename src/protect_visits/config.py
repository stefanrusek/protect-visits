"""Configuration (spec 4.1): YAML file with ``${VAR}`` expansion, validated by pydantic.

Rules:

- ``${VAR}`` is expanded inside every string value (not keys), after YAML parsing.
  A referenced variable that is not set is an error naming the key and the variable.
- Unknown keys are errors (catches typos).
- Tunables default to the values in the spec's example; site identity and
  secrets (Protect host and credentials, cameras, webhook secret, public URL,
  Access team domain and audience, VAPID keys) are required.
- Every error is reported as :class:`ConfigError` whose message names the bad
  key path, e.g. ``cameras[0].protect_name: field required``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
)

__all__ = [
    "DEFAULT_CONFIG_PATH",
    "AccessConfig",
    "CameraConfig",
    "Config",
    "ConfigError",
    "ExportConfig",
    "PathsConfig",
    "PlateDirection",
    "ProtectConfig",
    "PushConfig",
    "RenderConfig",
    "VisitsConfig",
    "WebConfig",
    "WebhookConfig",
    "expand_env",
    "load_config",
    "parse_config",
    "parse_listen",
]

DEFAULT_CONFIG_PATH = Path("/config/protect-visits.yaml")
CONFIG_PATH_ENV = "PROTECT_VISITS_CONFIG"

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_CAMERA_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

NonEmptyStr = Annotated[str, Field(min_length=1)]


class ConfigError(Exception):
    """Invalid or unreadable configuration. The message names the bad key(s)."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def parse_listen(value: str) -> tuple[str, int]:
    """Split ``host:port`` (``[v6]:port`` allowed) into its parts."""
    host, sep, port_text = value.rpartition(":")
    if not sep or not host or not port_text.isdigit():
        raise ValueError(f"must be host:port, got {value!r}")
    port = int(port_text)
    if not 0 < port < 65536:
        raise ValueError(f"port out of range in {value!r}")
    return host.strip("[]"), port


class PlateDirection(StrEnum):
    INCOMING = "incoming"
    OUTGOING = "outgoing"
    BOTH = "both"
    UNKNOWN = "unknown"


class ProtectConfig(_Strict):
    host: NonEmptyStr
    port: int = Field(default=443, gt=0, lt=65536)
    username: NonEmptyStr
    password: NonEmptyStr
    verify_ssl: bool = False


class CameraConfig(_Strict):
    key: NonEmptyStr  # short name used in paths and UI
    name: NonEmptyStr  # display name
    protect_name: NonEmptyStr  # matched to Protect's camera name (case-insensitive)
    order: int  # grid position and tie-break order
    person_starts_visit: bool = False
    plate_direction: PlateDirection = PlateDirection.UNKNOWN

    @field_validator("key")
    @classmethod
    def _key_is_path_safe(cls, value: str) -> str:
        if not _CAMERA_KEY_RE.match(value):
            raise ValueError("must be lower-case letters, digits, '-' or '_' (used in file paths)")
        return value


class VisitsConfig(_Strict):
    start_types: list[str] = Field(default_factory=lambda: ["vehicle"])
    extend_types: list[str] = Field(default_factory=lambda: ["vehicle", "person"])
    quiet_seconds: float = Field(default=30, ge=0)
    max_visit_minutes: float = Field(default=15, gt=0)
    event_poll_seconds: float = Field(default=3, gt=0)
    reconcile_seconds: float = Field(default=60, gt=0)
    reconcile_lookback_minutes: float = Field(default=20, gt=0)


class ExportConfig(_Strict):
    pre_roll_seconds: float = Field(default=5, ge=0)
    post_roll_seconds: float = Field(default=5, ge=0)
    settle_seconds: float = Field(default=15, ge=0)
    concurrency: int = Field(default=2, ge=1)
    retries: int = Field(default=3, ge=0)
    retry_backoff_seconds: list[float] = Field(default_factory=lambda: [10.0, 30.0, 90.0])


class RenderConfig(_Strict):
    grid_width: int = Field(default=1920, gt=0)
    grid_height: int = Field(default=1080, gt=0)
    sequence_width: int = Field(default=1920, gt=0)
    sequence_height: int = Field(default=1080, gt=0)
    fps: int = Field(default=15, gt=0)
    crf: int = Field(default=23, ge=0, le=51)
    preset: NonEmptyStr = "veryfast"
    min_shot_seconds: float = Field(default=2.0, ge=0)
    gap_hold_seconds: float = Field(default=2.0, ge=0)
    gap_skip_seconds: float = Field(default=3.0, ge=0)
    overlay_font: NonEmptyStr = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    timezone: NonEmptyStr = "America/New_York"

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


class WebhookConfig(_Strict):
    listen: NonEmptyStr = "0.0.0.0:8080"
    secret: str = Field(min_length=32)

    @field_validator("listen")
    @classmethod
    def _valid_listen(cls, value: str) -> str:
        parse_listen(value)
        return value

    @property
    def listen_host(self) -> str:
        return parse_listen(self.listen)[0]

    @property
    def listen_port(self) -> int:
        return parse_listen(self.listen)[1]


class AccessConfig(_Strict):
    enforce_jwt: bool = True  # verify Cf-Access-Jwt-Assertion on every request
    # Both required when enforce_jwt is true. team_domain: <team>.cloudflareaccess.com
    team_domain: str | None = Field(default=None, validate_default=True)
    audience: str | None = Field(default=None, validate_default=True)

    @field_validator("team_domain", "audience")
    @classmethod
    def _required_when_enforced(cls, value: str | None, info: ValidationInfo) -> str | None:
        if not value:
            if info.data.get("enforce_jwt", True):
                raise ValueError("required when enforce_jwt is true")
            return None
        return value


class WebConfig(_Strict):
    listen: NonEmptyStr = "0.0.0.0:8000"
    public_base_url: NonEmptyStr
    access: AccessConfig

    @field_validator("listen")
    @classmethod
    def _valid_listen(cls, value: str) -> str:
        parse_listen(value)
        return value

    @field_validator("public_base_url")
    @classmethod
    def _valid_url(cls, value: str) -> str:
        if not value.startswith(("https://", "http://")):
            raise ValueError("must start with https:// or http://")
        return value.rstrip("/")

    @property
    def listen_host(self) -> str:
        return parse_listen(self.listen)[0]

    @property
    def listen_port(self) -> int:
        return parse_listen(self.listen)[1]


class PushConfig(_Strict):
    vapid_public_key: NonEmptyStr
    vapid_private_key: NonEmptyStr
    vapid_subject: NonEmptyStr

    @field_validator("vapid_subject")
    @classmethod
    def _valid_subject(cls, value: str) -> str:
        if not value.startswith(("mailto:", "https://")) or value in ("mailto:", "https://"):
            raise ValueError("must be a mailto: or https:// URI")
        return value


class PathsConfig(_Strict):
    data_dir: Path = Path("/data")
    state_db: Path = Path("/state/protect-visits.sqlite")


class Config(_Strict):
    protect: ProtectConfig
    cameras: list[CameraConfig] = Field(min_length=1)
    visits: VisitsConfig = Field(default_factory=VisitsConfig)
    export: ExportConfig = Field(default_factory=ExportConfig)
    render: RenderConfig = Field(default_factory=RenderConfig)
    webhook: WebhookConfig
    web: WebConfig
    push: PushConfig
    paths: PathsConfig = Field(default_factory=PathsConfig)

    @field_validator("cameras")
    @classmethod
    def _unique_cameras(cls, cameras: list[CameraConfig]) -> list[CameraConfig]:
        for attr, fold in (("key", False), ("protect_name", True), ("order", False)):
            seen: set[object] = set()
            for cam in cameras:
                value: object = getattr(cam, attr)
                if fold and isinstance(value, str):
                    value = value.casefold()
                if value in seen:
                    raise ValueError(f"duplicate camera {attr} {getattr(cam, attr)!r}")
                seen.add(value)
        return cameras

    # -- helpers -----------------------------------------------------------

    @property
    def cameras_by_order(self) -> list[CameraConfig]:
        """Cameras sorted by ``order`` (grid position, tie-break order)."""
        return sorted(self.cameras, key=lambda c: c.order)

    def camera(self, key: str) -> CameraConfig:
        """The camera with ``key``. Raises ``KeyError`` if not configured."""
        for cam in self.cameras:
            if cam.key == key:
                return cam
        raise KeyError(key)

    def camera_by_protect_name(self, protect_name: str) -> CameraConfig | None:
        """The camera whose ``protect_name`` matches (case-insensitive), if any."""
        wanted = protect_name.casefold()
        for cam in self.cameras:
            if cam.protect_name.casefold() == wanted:
                return cam
        return None


# -- loading -----------------------------------------------------------------


def _path_str(loc: tuple[int | str, ...]) -> str:
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out or "<root>"


def expand_env(value: Any, env: Mapping[str, str], _loc: tuple[int | str, ...] = ()) -> Any:
    """Return ``value`` with ``${VAR}`` replaced in every string, recursively.

    Raises :class:`ConfigError` naming the key path when a variable is unset.
    """
    if isinstance(value, str):

        def repl(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in env:
                raise ConfigError(
                    f"{_path_str(_loc)}: environment variable {name} is referenced but not set"
                )
            return env[name]

        return _ENV_RE.sub(repl, value)
    if isinstance(value, Mapping):
        return {k: expand_env(v, env, (*_loc, str(k))) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v, env, (*_loc, i)) for i, v in enumerate(value)]
    return value


def _format_validation_error(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors(include_url=False):
        msg = str(err.get("msg", "invalid"))
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, ") :]
        loc = tuple(err.get("loc", ()))
        if err.get("type") == "missing":
            msg = "required key is missing"
        lines.append(f"{_path_str(loc)}: {msg}")
    return "invalid configuration:\n  " + "\n  ".join(lines)


def parse_config(data: Any, env: Mapping[str, str] | None = None) -> Config:
    """Validate an already-parsed YAML document (expanding ``${VAR}`` first)."""
    if not isinstance(data, Mapping):
        raise ConfigError("invalid configuration: the top level must be a mapping")
    expanded = expand_env(data, os.environ if env is None else env)
    try:
        return Config.model_validate(expanded)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc)) from None


def load_config(path: str | Path | None = None, env: Mapping[str, str] | None = None) -> Config:
    """Load and validate the YAML config file.

    ``path`` defaults to ``$PROTECT_VISITS_CONFIG`` or ``/config/protect-visits.yaml``.
    ``env`` defaults to ``os.environ``.
    """
    if path is None:
        path = os.environ.get(CONFIG_PATH_ENV) or DEFAULT_CONFIG_PATH
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror or exc}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"config file {path} is not valid YAML: {exc}") from None
    return parse_config(data, env)
