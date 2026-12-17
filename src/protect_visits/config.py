"""Configuration (spec 4.1 and 4.1.1), validated by one pydantic model, :class:`Config`.

Two sources (:func:`load_config` picks one):

- **Environment mode** (default): no config file found, so every setting comes
  from ``PV_*`` environment variables (:func:`config_from_env`), with the
  defaults of the spec's 4.1.1 table. Container-internal values (listen
  addresses, ``/data``, the state DB path, the font) are fixed to the model
  defaults. Errors name the variable, e.g. ``PV_EXPORT_CONCURRENCY: must be an
  integer``.
- **File mode**: ``$PROTECT_VISITS_CONFIG`` (must exist), else
  ``/config/protect-visits.yaml`` if it exists. ``${VAR}`` (unset is an error)
  and ``${VAR:-default}`` are expanded inside every string value after YAML
  parsing. Errors name the key path, e.g. ``cameras[0].protect_name: ...``.

In both modes an empty environment value counts as unset. Unknown YAML keys are
errors. Every error is a :class:`ConfigError`.

Derived values:

- ``web.access.jwks_url`` is filled in after validation as
  ``https://<team_domain>/cdn-cgi/access/certs`` when not set (it stays ``None``
  only when JWT checks are off and no team domain is given).
- ``push.vapid_subject`` defaults to ``web.public_base_url``.
- ``push.vapid_public_key`` / ``vapid_private_key`` are both set or both
  ``None``; with ``None`` the pair comes from
  :func:`protect_visits.vapid.resolve_vapid_keys`.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

__all__ = [
    "CONFIG_PATH_ENV",
    "DEFAULT_CAMERAS",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_WORKER_URL",
    "LOG_LEVELS",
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
    "config_from_env",
    "expand_env",
    "load_config",
    "parse_cameras_env",
    "parse_config",
    "parse_listen",
]

DEFAULT_CONFIG_PATH = Path("/config/protect-visits.yaml")
CONFIG_PATH_ENV = "PROTECT_VISITS_CONFIG"

# ${VAR} or ${VAR:-default}; the default runs to the first "}".
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_CAMERA_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_ENV_CAMERA_KEY_RE = re.compile(r"^[a-z0-9-]+$")  # PV_CAMERAS keys (spec 4.1.1)

LOG_LEVELS = ("debug", "info", "warning", "error", "critical")

DEFAULT_CAMERAS = (
    "gate:Front Gate:outgoing:person,entrance:Entrance Driveway,"
    "driveway:Driveway:incoming,circle:Circle Drive,porch:Front Door,"
    "garage:Garage Back:outgoing"
)

# The worker as the web container reaches it (compose service name, spec C12b).
DEFAULT_WORKER_URL = "http://worker:8080"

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
    # Optional override. After validation it holds the effective URL: when not
    # given, https://<team_domain>/cdn-cgi/access/certs (None only when there
    # is no team_domain, which is allowed only with enforce_jwt false).
    jwks_url: str | None = None

    @field_validator("team_domain", "audience")
    @classmethod
    def _required_when_enforced(cls, value: str | None, info: ValidationInfo) -> str | None:
        if not value:
            if info.data.get("enforce_jwt", True):
                raise ValueError("required when enforce_jwt is true")
            return None
        return value

    @field_validator("jwks_url")
    @classmethod
    def _valid_jwks_url(cls, value: str | None) -> str | None:
        if not value:
            return None
        if not value.startswith("https://") or value == "https://":
            raise ValueError("must be an https:// URL")
        return value

    @model_validator(mode="after")
    def _default_jwks_url(self) -> Self:
        if self.jwks_url is None and self.team_domain:
            self.jwks_url = f"https://{self.team_domain}/cdn-cgi/access/certs"
        return self


class WebConfig(_Strict):
    listen: NonEmptyStr = "0.0.0.0:8000"
    public_base_url: NonEmptyStr
    # Where the web app reaches the worker's webhook app for C12b's replay
    # (the compose service name on the stack's internal network).
    worker_url: NonEmptyStr = DEFAULT_WORKER_URL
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

    @field_validator("worker_url")
    @classmethod
    def _valid_worker_url(cls, value: str) -> str:
        value = value.rstrip("/")
        try:
            parts = urlsplit(value)
            _ = parts.port  # raises ValueError on a bad port
        except ValueError:
            raise ValueError("must be an http:// or https:// URL") from None
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.query
            or parts.fragment
            or any(ch.isspace() for ch in value)
        ):
            raise ValueError("must be an http:// or https:// URL such as http://worker:8080")
        return value

    @property
    def listen_host(self) -> str:
        return parse_listen(self.listen)[0]

    @property
    def listen_port(self) -> int:
        return parse_listen(self.listen)[1]


class PushConfig(_Strict):
    # Both or neither. Neither: resolve_vapid_keys() keeps a generated pair in
    # <state dir>/vapid-keys.json. An empty string counts as not set.
    vapid_public_key: str | None = None
    vapid_private_key: str | None = None
    vapid_subject: NonEmptyStr  # Config fills it from web.public_base_url when absent

    @field_validator("vapid_public_key", "vapid_private_key")
    @classmethod
    def _empty_is_unset(cls, value: str | None) -> str | None:
        return value or None

    @model_validator(mode="after")
    def _both_or_neither(self) -> Self:
        if (self.vapid_public_key is None) != (self.vapid_private_key is None):
            raise ValueError("set both vapid_public_key and vapid_private_key, or neither")
        return self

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
    log_level: str = "info"  # one of LOG_LEVELS (case-insensitive, stored lower-case)

    @model_validator(mode="before")
    @classmethod
    def _push_defaults(cls, data: Any) -> Any:
        """``push`` may be omitted; ``push.vapid_subject`` defaults to the public URL."""
        if not isinstance(data, Mapping):
            return data
        data = dict(data)
        push = data.get("push")
        if push is None:
            push = {}
        if isinstance(push, Mapping) and not push.get("vapid_subject"):
            web = data.get("web")
            url = web.get("public_base_url") if isinstance(web, Mapping) else None
            if isinstance(url, str) and url:
                push = {**push, "vapid_subject": url.rstrip("/")}
        data["push"] = push
        return data

    @field_validator("log_level")
    @classmethod
    def _valid_log_level(cls, value: str) -> str:
        level = value.strip().lower()
        if level not in LOG_LEVELS:
            raise ValueError(f"must be one of {', '.join(LOG_LEVELS)}")
        return level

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


# -- loading: shared ------------------------------------------------------------


def _path_str(loc: tuple[int | str, ...]) -> str:
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out or "<root>"


def _validation_lines(exc: ValidationError, names: Mapping[str, str] | None = None) -> list[str]:
    """One ``<where>: <message>`` line per error, without duplicates.

    ``names`` maps a key path (or a prefix of one) to what to call it instead,
    e.g. ``{"protect.port": "PV_PROTECT_PORT"}``.
    """
    lines: list[str] = []
    for err in exc.errors(include_url=False):
        msg = str(err.get("msg", "invalid"))
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, ") :]
        loc = tuple(err.get("loc", ()))
        if err.get("type") == "missing":
            msg = "required key is missing"
        where = _path_str(loc)
        if names:
            for n in range(len(loc), 0, -1):
                name = names.get(_path_str(loc[:n]))
                if name is not None:
                    where = name
                    break
        line = f"{where}: {msg}"
        if line not in lines:
            lines.append(line)
    return lines


def _format_validation_error(exc: ValidationError) -> str:
    return "invalid configuration:\n  " + "\n  ".join(_validation_lines(exc))


# -- loading: file mode -----------------------------------------------------------


def expand_env(value: Any, env: Mapping[str, str], _loc: tuple[int | str, ...] = ()) -> Any:
    """Return ``value`` with ``${VAR}`` and ``${VAR:-default}`` replaced in every string.

    An empty variable counts as unset. ``${VAR}`` with ``VAR`` unset raises
    :class:`ConfigError` naming the key path and the variable; ``${VAR:-default}``
    uses ``default`` (which may be empty) instead.
    """
    if isinstance(value, str):

        def repl(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            current = env.get(name)
            if current:
                return current
            if default is not None:
                return default
            raise ConfigError(
                f"{_path_str(_loc)}: environment variable {name} is referenced but not set"
            )

        return _ENV_RE.sub(repl, value)
    if isinstance(value, Mapping):
        return {k: expand_env(v, env, (*_loc, str(k))) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v, env, (*_loc, i)) for i, v in enumerate(value)]
    return value


def parse_config(data: Any, env: Mapping[str, str] | None = None) -> Config:
    """Validate an already-parsed YAML document (expanding ``${...}`` first)."""
    if not isinstance(data, Mapping):
        raise ConfigError("invalid configuration: the top level must be a mapping")
    expanded = expand_env(data, os.environ if env is None else env)
    try:
        return Config.model_validate(expanded)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc)) from None


def _load_file(path: Path, env: Mapping[str, str]) -> Config:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror or exc}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"config file {path} is not valid YAML: {exc}") from None
    return parse_config(data, env)


# -- loading: environment mode ----------------------------------------------------


def _parse_int(raw: str) -> int:
    try:
        return int(raw.strip())
    except ValueError:
        raise ValueError("must be an integer") from None


def _parse_float(raw: str) -> float:
    try:
        value = float(raw.strip())
    except ValueError:
        raise ValueError("must be a number") from None
    if not math.isfinite(value):
        raise ValueError("must be a finite number")
    return value


_TRUE = frozenset({"true", "1", "yes"})
_FALSE = frozenset({"false", "0", "no"})


def _parse_bool(raw: str) -> bool:
    text = raw.strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ValueError("must be true or false (also accepted: 1/0, yes/no)")


def _split_list(raw: str) -> list[str]:
    items = [item.strip() for item in raw.split(",")]
    items = [item for item in items if item]
    if not items:
        raise ValueError("must list at least one value")
    return items


def _parse_str_list(raw: str) -> list[str]:
    return _split_list(raw)


def _parse_float_list(raw: str) -> list[float]:
    out = []
    for item in _split_list(raw):
        try:
            out.append(_parse_float(item))
        except ValueError:
            raise ValueError(f"{item!r} is not a number") from None
    return out


def _parse_str(raw: str) -> str:
    return raw


def parse_cameras_env(value: str) -> list[CameraConfig]:
    """Parse ``PV_CAMERAS`` (spec 4.1.1).

    Comma-separated entries in grid order (``order`` = position from 1), each
    ``key:Protect name[:plate direction][:person]``; the Protect name is also
    the display name. ``key:Name:person`` is accepted. Whitespace around
    entries and fields is trimmed and empty entries (a stray comma) are
    skipped. Errors raise :class:`ConfigError` naming ``PV_CAMERAS`` and the entry.
    """
    directions = {d.value for d in PlateDirection}
    cameras: list[CameraConfig] = []
    keys: set[str] = set()
    names: set[str] = set()
    entries = [e.strip() for e in value.split(",")]
    for entry in (e for e in entries if e):

        def fail(msg: str, entry: str = entry) -> ConfigError:
            return ConfigError(f"PV_CAMERAS: entry {entry!r}: {msg}")

        fields = [f.strip() for f in entry.split(":")]
        if len(fields) < 2:
            raise fail("must be key:Protect name[:plate direction][:person]")
        if len(fields) > 4:
            raise fail("too many ':'-separated fields")
        if any(not f for f in fields):
            raise fail("empty field")
        key, name, *flags = fields
        if not _ENV_CAMERA_KEY_RE.match(key):
            raise fail(f"key {key!r} must be lower-case letters, digits or '-'")
        direction = PlateDirection.UNKNOWN
        person = False
        lowered = [f.lower() for f in flags]
        if lowered and lowered[-1] == "person":
            person = True
            lowered.pop()
        if len(lowered) > 1:
            raise fail(f"unknown flag {flags[-1]!r}")
        if lowered:
            if lowered[0] not in directions:
                raise fail(
                    f"unknown flag {flags[0]!r} (expected incoming, outgoing, both, "
                    "unknown or person)"
                )
            direction = PlateDirection(lowered[0])
        if key in keys:
            raise fail(f"duplicate key {key!r}")
        if name.casefold() in names:
            raise fail(f"duplicate Protect name {name!r}")
        keys.add(key)
        names.add(name.casefold())
        try:
            cameras.append(
                CameraConfig(
                    key=key,
                    name=name,
                    protect_name=name,
                    order=len(cameras) + 1,
                    person_starts_visit=person,
                    plate_direction=direction,
                )
            )
        except ValidationError as exc:
            raise fail("; ".join(_validation_lines(exc))) from None
    if not cameras:
        raise ConfigError("PV_CAMERAS: no cameras listed")
    return cameras


@dataclass(frozen=True)
class _EnvVar:
    name: str
    targets: tuple[str, ...]  # dotted key paths in the YAML shape
    parse: Callable[[str], Any]
    default: str | None  # raw default, as in the spec's table; None: no default


# The spec's 4.1.1 table. Defaults are kept as the raw strings the table
# shows, parsed like a set value; test_config checks they equal the example
# YAML. PV_VAPID_SUBJECT, when unset, follows web.public_base_url through
# Config's own default (so it is PV_PUBLIC_BASE_URL's value).
_ENV_VARS: tuple[_EnvVar, ...] = (
    _EnvVar("PV_PROTECT_HOST", ("protect.host",), _parse_str, "192.168.1.4"),
    _EnvVar("PV_PROTECT_PORT", ("protect.port",), _parse_int, "443"),
    _EnvVar("PV_PROTECT_USERNAME", ("protect.username",), _parse_str, None),
    _EnvVar("PV_PROTECT_PASSWORD", ("protect.password",), _parse_str, None),
    _EnvVar("PV_PROTECT_VERIFY_SSL", ("protect.verify_ssl",), _parse_bool, "false"),
    _EnvVar("PV_CAMERAS", ("cameras",), parse_cameras_env, DEFAULT_CAMERAS),
    _EnvVar("PV_VISIT_START_TYPES", ("visits.start_types",), _parse_str_list, "vehicle"),
    _EnvVar("PV_VISIT_EXTEND_TYPES", ("visits.extend_types",), _parse_str_list, "vehicle,person"),
    _EnvVar("PV_VISIT_QUIET_SECONDS", ("visits.quiet_seconds",), _parse_float, "30"),
    _EnvVar("PV_VISIT_MAX_MINUTES", ("visits.max_visit_minutes",), _parse_float, "15"),
    _EnvVar("PV_EVENT_POLL_SECONDS", ("visits.event_poll_seconds",), _parse_float, "3"),
    _EnvVar("PV_RECONCILE_SECONDS", ("visits.reconcile_seconds",), _parse_float, "60"),
    _EnvVar(
        "PV_RECONCILE_LOOKBACK_MINUTES",
        ("visits.reconcile_lookback_minutes",),
        _parse_float,
        "20",
    ),
    _EnvVar("PV_EXPORT_PRE_ROLL_SECONDS", ("export.pre_roll_seconds",), _parse_float, "5"),
    _EnvVar("PV_EXPORT_POST_ROLL_SECONDS", ("export.post_roll_seconds",), _parse_float, "5"),
    _EnvVar("PV_EXPORT_SETTLE_SECONDS", ("export.settle_seconds",), _parse_float, "15"),
    _EnvVar("PV_EXPORT_CONCURRENCY", ("export.concurrency",), _parse_int, "2"),
    _EnvVar("PV_EXPORT_RETRIES", ("export.retries",), _parse_int, "3"),
    _EnvVar(
        "PV_EXPORT_RETRY_BACKOFF_SECONDS",
        ("export.retry_backoff_seconds",),
        _parse_float_list,
        "10,30,90",
    ),
    _EnvVar("PV_RENDER_WIDTH", ("render.grid_width", "render.sequence_width"), _parse_int, "1920"),
    _EnvVar(
        "PV_RENDER_HEIGHT", ("render.grid_height", "render.sequence_height"), _parse_int, "1080"
    ),
    _EnvVar("PV_RENDER_FPS", ("render.fps",), _parse_int, "15"),
    _EnvVar("PV_RENDER_CRF", ("render.crf",), _parse_int, "23"),
    _EnvVar("PV_RENDER_PRESET", ("render.preset",), _parse_str, "veryfast"),
    _EnvVar("PV_MIN_SHOT_SECONDS", ("render.min_shot_seconds",), _parse_float, "2.0"),
    _EnvVar("PV_GAP_HOLD_SECONDS", ("render.gap_hold_seconds",), _parse_float, "2.0"),
    _EnvVar("PV_GAP_SKIP_SECONDS", ("render.gap_skip_seconds",), _parse_float, "3.0"),
    _EnvVar("PV_TIMEZONE", ("render.timezone",), _parse_str, "America/New_York"),
    _EnvVar("PV_WEBHOOK_SECRET", ("webhook.secret",), _parse_str, None),
    _EnvVar(
        "PV_PUBLIC_BASE_URL",
        ("web.public_base_url",),
        _parse_str,
        "https://cameras.windsor.rusek.org",
    ),
    _EnvVar("PV_WORKER_URL", ("web.worker_url",), _parse_str, DEFAULT_WORKER_URL),
    _EnvVar("PV_CF_ACCESS_ENFORCE", ("web.access.enforce_jwt",), _parse_bool, "true"),
    _EnvVar("PV_CF_ACCESS_TEAM_DOMAIN", ("web.access.team_domain",), _parse_str, None),
    _EnvVar("PV_CF_ACCESS_AUD", ("web.access.audience",), _parse_str, None),
    _EnvVar("PV_CF_ACCESS_JWKS_URL", ("web.access.jwks_url",), _parse_str, None),
    _EnvVar("PV_VAPID_PUBLIC_KEY", ("push.vapid_public_key",), _parse_str, None),
    _EnvVar("PV_VAPID_PRIVATE_KEY", ("push.vapid_private_key",), _parse_str, None),
    _EnvVar("PV_VAPID_SUBJECT", ("push.vapid_subject",), _parse_str, None),
    _EnvVar("PV_LOG_LEVEL", ("log_level",), _parse_str, "info"),
)

_ALWAYS_REQUIRED = ("PV_PROTECT_USERNAME", "PV_PROTECT_PASSWORD", "PV_WEBHOOK_SECRET")
_REQUIRED_WHEN_ENFORCING = ("PV_CF_ACCESS_TEAM_DOMAIN", "PV_CF_ACCESS_AUD")

# key path -> variable, for naming pydantic errors in environment mode
_ENV_NAMES: dict[str, str] = {t: v.name for v in _ENV_VARS for t in v.targets}


def _set_path(data: dict[str, Any], path: str, value: Any) -> None:
    *parents, last = path.split(".")
    node = data
    for part in parents:
        node = node.setdefault(part, {})
    node[last] = value


def config_from_env(env: Mapping[str, str] | None = None) -> Config:
    """Build the configuration from ``PV_*`` variables (environment mode, spec 4.1.1).

    ``env`` defaults to ``os.environ``. An empty value counts as unset. All
    problems are reported together in one :class:`ConfigError`, each line
    naming its variable.
    """
    env = os.environ if env is None else env

    def raw(name: str) -> str | None:
        return env.get(name) or None

    errors: list[str] = []
    data: dict[str, Any] = {}

    enforce = True
    try:
        enforce = _parse_bool(raw("PV_CF_ACCESS_ENFORCE") or "true")
    except ValueError:
        pass  # reported below with the other values
    required = set(_ALWAYS_REQUIRED)
    if enforce:
        required.update(_REQUIRED_WHEN_ENFORCING)

    for var in _ENV_VARS:
        text = raw(var.name)
        if text is None:
            text = var.default
        if text is None:
            if var.name in required:
                if var.name in _REQUIRED_WHEN_ENFORCING:
                    errors.append(
                        f"{var.name}: required when PV_CF_ACCESS_ENFORCE is true (not set)"
                    )
                else:
                    errors.append(f"{var.name}: required environment variable is not set")
            continue
        try:
            value = var.parse(text)
        except ConfigError as exc:  # PV_CAMERAS names itself
            errors.append(str(exc))
            continue
        except ValueError as exc:
            errors.append(f"{var.name}: {exc}")
            continue
        for target in var.targets:
            _set_path(data, target, value)

    if (raw("PV_VAPID_PUBLIC_KEY") is None) != (raw("PV_VAPID_PRIVATE_KEY") is None):
        errors.append("PV_VAPID_PUBLIC_KEY, PV_VAPID_PRIVATE_KEY: set both or neither")

    if errors:
        raise ConfigError("invalid configuration from environment:\n  " + "\n  ".join(errors))
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        lines = _validation_lines(exc, _ENV_NAMES)
        raise ConfigError(
            "invalid configuration from environment:\n  " + "\n  ".join(lines)
        ) from None


# -- loading: source selection ----------------------------------------------------


def load_config(
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    *,
    default_path: str | Path | None = None,
) -> Config:
    """Load the configuration from the right source (spec 4.1).

    1. ``path`` if given (the CLI's ``--config``), else ``$PROTECT_VISITS_CONFIG``
       if set: file mode, and the file must exist.
    2. Else ``default_path`` (default :data:`DEFAULT_CONFIG_PATH`,
       ``/config/protect-visits.yaml``) if it exists: file mode.
    3. Else environment mode (:func:`config_from_env`).

    ``env`` defaults to ``os.environ``; it is used for ``PROTECT_VISITS_CONFIG``,
    for ``${...}`` expansion in file mode and for ``PV_*`` in environment mode.
    """
    env = os.environ if env is None else env
    if path is None:
        path = env.get(CONFIG_PATH_ENV) or None
    if path is not None:
        return _load_file(Path(path), env)
    default = Path(DEFAULT_CONFIG_PATH if default_path is None else default_path)
    if default.exists():
        return _load_file(default, env)
    return config_from_env(env)
