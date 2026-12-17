"""``protect-visits`` command line.

Subcommands ``worker``, ``web`` and ``check-protect`` dispatch, by lazy import,
to ``run(config: Config) -> int | None`` in:

- ``protect_visits.worker.main`` (C7)
- ``protect_visits.web.app`` (C9)
- ``protect_visits.protect.check`` (C1)

``run`` is synchronous (start any event loop inside it); its integer result,
if any, becomes the exit code. Until a chunk provides its module the command
exits with status 2 and says the part is not built yet.
"""

from __future__ import annotations

import argparse
import importlib
import logging
import os
import sys
from collections.abc import Callable, Sequence
from typing import cast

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
    sub.add_parser("check-protect", help="check the Protect connection, cameras and export")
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


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    command: str = args.command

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

    try:
        runner = _load_runner(command)
    except NotBuiltError as exc:
        print(f"protect-visits: {exc}", file=sys.stderr)
        return EXIT_NOT_BUILT
    result = runner(config)
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
