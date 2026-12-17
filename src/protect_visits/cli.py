"""``protect-visits`` command line.

Subcommands ``worker``, ``web`` and ``check-protect`` dispatch, by lazy import,
to ``run(config: Config) -> int | None`` in:

- ``protect_visits.worker.main`` (C7)
- ``protect_visits.web.app`` (C9)
- ``protect_visits.protect.check`` (C1)

``run`` is synchronous (start any event loop inside it); its integer result,
if any, becomes the exit code. Until a chunk provides its module the command
exits with status 2 and says the part is not built yet.

``replay`` (C12) asks the worker running in the same container to replay a past
window: it posts to ``http://127.0.0.1:<webhook port>/admin/replay/<secret>``
and prints the answer. Exit codes: 0 done, 1 refused or failed, 2 bad arguments.

``check-protect --events --from TIME --to TIME [--camera KEY ...] [--motion]``
(C12c) lists Protect's raw events for a window instead of running the check
(``protect_visits.protect.events_list``). Exit codes: 0 done, 1 login or listing
failed, 2 bad arguments. ``--from``, ``--to``, ``--camera`` and ``--motion``
without ``--events`` are a usage error (2).
"""

from __future__ import annotations

import argparse
import importlib
import logging
import os
import sys
from collections.abc import Callable, Sequence
from typing import Any, cast

from . import __version__
from .config import CONFIG_PATH_ENV, DEFAULT_CONFIG_PATH, Config, ConfigError, load_config
from .logging_setup import setup_logging

__all__ = ["BUILD_COMMIT_ENV", "RUNNERS", "build_parser", "main", "version_text"]

log = logging.getLogger(__name__)

# subcommand -> (module, attribute)
RUNNERS: dict[str, tuple[str, str]] = {
    "worker": ("protect_visits.worker.main", "run"),
    "web": ("protect_visits.web.app", "run"),
    "check-protect": ("protect_visits.protect.check", "run"),
}

BUILD_COMMIT_ENV = "PV_BUILD_COMMIT"

EXIT_CONFIG = 1
EXIT_NOT_BUILT = 2
EXIT_REPLAY_FAILED = 1
EXIT_BAD_ARGS = 2

REPLAY_TIMEOUT_SECONDS = 120.0


class NotBuiltError(Exception):
    """The module behind a subcommand does not exist yet."""


def version_text() -> str:
    """``protect-visits <version>``, plus `` (<commit>)`` when ``PV_BUILD_COMMIT`` is set."""
    text = f"protect-visits {__version__}"
    commit = os.environ.get(BUILD_COMMIT_ENV, "").strip()
    if commit and commit != "unknown":
        text += f" ({commit})"
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="protect-visits",
        description="Turn UniFi Protect detections into one multi-camera video per visit.",
    )
    # argparse %-formats the version string, so escape any % in the commit.
    parser.add_argument("--version", action="version", version=version_text().replace("%", "%%"))
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help=(
            f"config file (default: ${CONFIG_PATH_ENV}, else {DEFAULT_CONFIG_PATH} "
            "if it exists, else PV_* environment variables)"
        ),
    )
    parser.add_argument(
        "--log-level",
        default=None,
        help="log level (default: the configured log level, PV_LOG_LEVEL in environment mode)",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    sub.add_parser("worker", help="run the worker (webhook, grouper, exporter, renderer, push)")
    sub.add_parser("web", help="run the website and API")
    sub.add_parser("reindex", help="rebuild the catalog from visit.json files on the NAS")
    sub.add_parser(
        "vapid-keys", help="print a new VAPID key pair (optional; generated automatically)"
    )
    check = sub.add_parser(
        "check-protect",
        help="check the Protect connection, cameras and export",
        description=(
            "Check the Protect connection, cameras and export. With --events, instead list "
            "Protect's raw events (smart detect zone, line and loiter, plus motion with "
            "--motion) for a window; times are local wall-clock in PV_TIMEZONE, at most "
            "6 hours. Changes nothing in Protect."
        ),
    )
    check.add_argument(
        "--events",
        action="store_true",
        help="list Protect's raw events for a window instead of running the check",
    )
    check.add_argument(
        "--from",
        dest="start",
        default=None,
        metavar="TIME",
        help='with --events: start of the window, e.g. "2026-12-17 13:00"',
    )
    check.add_argument(
        "--to",
        dest="end",
        default=None,
        metavar="TIME",
        help='with --events: end of the window, e.g. "2026-12-17 13:30"',
    )
    check.add_argument(
        "--camera",
        dest="cameras",
        action="append",
        metavar="KEY",
        help="with --events: a camera key from PV_CAMERAS (repeatable; default: every camera)",
    )
    check.add_argument(
        "--motion", action="store_true", help="with --events: list motion events too"
    )
    replay = sub.add_parser(
        "replay",
        help="replay a past window through the running worker (for testing)",
        description=(
            "Ask the worker running in this container to feed Protect's detections from a "
            "past window to the grouper, as if they had just happened. The resulting visits "
            "are marked Replay. Times are local wall-clock in PV_TIMEZONE; at most 6 hours."
        ),
    )
    replay.add_argument(
        "--from", dest="start", required=True, metavar="TIME", help='e.g. "2026-12-16 14:05"'
    )
    replay.add_argument(
        "--to", dest="end", required=True, metavar="TIME", help='e.g. "2026-12-16 14:20"'
    )
    replay.add_argument(
        "--camera",
        dest="cameras",
        action="append",
        metavar="KEY",
        help="a camera key from PV_CAMERAS (repeatable; default: every camera)",
    )
    replay.add_argument(
        "--dry-run", action="store_true", help="list what would be fed without feeding it"
    )
    return parser


def _load_runner(command: str) -> Callable[[Config], int | None]:
    module_name, attr = RUNNERS[command]
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        # Only "the module itself is missing" means not built; a missing
        # dependency inside a built module is a real error.
        if exc.name and (module_name == exc.name or module_name.startswith(exc.name + ".")):
            raise NotBuiltError(f"'{command}' is not built yet ({module_name} missing)") from exc
        raise
    runner = getattr(module, attr, None)
    if runner is None:
        raise NotBuiltError(f"'{command}' is not built yet ({module_name}.{attr} missing)")
    return cast(Callable[[Config], int | None], runner)


def _cmd_vapid_keys() -> int:
    from .vapid import generate_vapid_keys

    keys = generate_vapid_keys()
    print(f"PV_VAPID_PUBLIC_KEY={keys.public_key}")
    print(f"PV_VAPID_PRIVATE_KEY={keys.private_key}")
    return 0


def _cmd_reindex(config: Config) -> int:
    from . import db
    from .reindex import reindex

    conn = db.open_db(config.paths.state_db)
    try:
        result = reindex(conn, config.paths.data_dir)
    finally:
        conn.close()
    print(
        f"reindexed {result.visits} visits, {result.detections} detections, "
        f"{result.plates} plates; removed {result.removed}; skipped {len(result.skipped)}"
    )
    for path in result.skipped:
        print(f"skipped: {path}", file=sys.stderr)
    return 0


def _replay_url(config: Config) -> str:
    from urllib.parse import quote

    from .replay import REPLAY_PATH

    host = config.webhook.listen_host
    if host in ("", "0.0.0.0", "::", "[::]", "localhost"):
        host = "127.0.0.1"
    elif ":" in host and not host.startswith("["):
        host = f"[{host}]"
    path = REPLAY_PATH.format(secret=quote(config.webhook.secret, safe=""))
    return f"http://{host}:{config.webhook.listen_port}{path}"


def _replay_client() -> Any:
    """The HTTP client for ``replay`` (an ``httpx.Client``; tests replace this)."""
    import httpx

    return httpx.Client(timeout=REPLAY_TIMEOUT_SECONDS, follow_redirects=False)


def _replay_error(message: str) -> int:
    print(f"protect-visits replay: {message}", file=sys.stderr)
    return EXIT_BAD_ARGS


def _cmd_replay(config: Config, args: argparse.Namespace) -> int:
    import httpx

    from .replay import ReplayInputError, check_cameras, format_local, parse_window, replay_body

    tz = config.render.tz
    try:
        start, end = parse_window(args.start, args.end, tz)
        cameras = check_cameras(args.cameras or None, [c.key for c in config.cameras_by_order])
    except ReplayInputError as exc:
        return _replay_error(str(exc))

    # httpx logs each request URL at INFO, and the URL holds the secret.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    body = replay_body(start, end, cameras, dry_run=bool(args.dry_run))
    window = f"{format_local(start, tz)} to {format_local(end, tz)} ({tz.key})"
    print(f"Replaying {window}, cameras: {', '.join(cameras) if cameras else 'all'}")
    try:
        with _replay_client() as client:
            response = client.post(_replay_url(config), json=body)
    except httpx.HTTPError as exc:
        print(
            "protect-visits replay: could not reach the worker on port "
            f"{config.webhook.listen_port} ({type(exc).__name__}). Run this in the worker "
            "container while the worker is running.",
            file=sys.stderr,
        )
        return EXIT_REPLAY_FAILED

    try:
        answer = response.json()
    except ValueError:
        answer = None
    if response.status_code != 200 or not isinstance(answer, dict):
        if response.status_code == 404:
            reason = "the worker answered 404: the webhook secret does not match the worker's"
        else:
            detail = answer.get("detail") if isinstance(answer, dict) else None
            reason = str(detail or response.text.strip() or "no reason given")
            reason = f"refused ({response.status_code}): {reason}"
        print(f"protect-visits replay: {reason}", file=sys.stderr)
        return EXIT_REPLAY_FAILED

    detections = answer.get("detections") or []
    skipped = answer.get("skipped", 0)
    if not detections:
        print(f"Nothing new to feed ({skipped} detection(s) in the window already known).")
        return 0
    if answer.get("dry_run"):
        print(
            f"Dry run: would feed {len(detections)} detection(s) "
            f"({skipped} already known); nothing was fed."
        )
    else:
        print(f"Fed {answer.get('fed', len(detections))} detection(s) ({skipped} already known):")
    for d in detections:
        types = ",".join(d.get("types") or [])
        camera = str(d.get("camera_key"))
        print(f"  {d.get('local_start')}  {camera:<10} {types:<22} {d.get('event_id')}")
    if not answer.get("dry_run"):
        print(
            "The worker closes the visit within a few seconds, then exports, renders and "
            "sends the notification as usual (the visit is marked Replay)."
        )
    return 0


def _check_events_error(message: str) -> int:
    print(f"protect-visits check-protect: {message}", file=sys.stderr)
    return EXIT_BAD_ARGS


def _cmd_check_events(config: Config, args: argparse.Namespace) -> int:
    """``check-protect --events``: list Protect's raw events for a window (C12c)."""
    from .replay import ReplayInputError, check_cameras, parse_window

    missing = [name for name, value in (("--from", args.start), ("--to", args.end)) if not value]
    if missing:
        return _check_events_error(f"--events needs {' and '.join(missing)}")
    try:
        start, end = parse_window(args.start, args.end, config.render.tz)
        cameras = check_cameras(args.cameras, [c.key for c in config.cameras_by_order])
    except ReplayInputError as exc:
        return _check_events_error(str(exc))

    from .protect import events_list

    return events_list.run(config, start, end, cameras, motion=bool(args.motion))


def _event_options_without_events(args: argparse.Namespace) -> list[str]:
    """The ``--events`` options given to ``check-protect`` without ``--events``."""
    if args.command != "check-protect" or args.events:
        return []
    given = [
        ("--from", args.start is not None),
        ("--to", args.end is not None),
        ("--camera", args.cameras is not None),
        ("--motion", bool(args.motion)),
    ]
    return [name for name, present in given if present]


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command: str = args.command

    stray = _event_options_without_events(args)
    if stray:
        # argparse prints the usage and the message and exits with status 2.
        parser.error(f"check-protect: {', '.join(stray)} only work with --events")

    if command == "vapid-keys":
        return _cmd_vapid_keys()

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"protect-visits: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    secrets = [
        config.protect.password,
        config.webhook.secret,
        config.push.vapid_private_key or "",
    ]
    setup_logging(args.log_level or config.log_level, secrets=secrets)

    if command == "reindex":
        return _cmd_reindex(config)
    if command == "replay":
        return _cmd_replay(config, args)
    if command == "check-protect" and args.events:
        return _cmd_check_events(config, args)

    try:
        runner = _load_runner(command)
    except NotBuiltError as exc:
        print(f"protect-visits: {exc}", file=sys.stderr)
        return EXIT_NOT_BUILT
    result = runner(config)
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
