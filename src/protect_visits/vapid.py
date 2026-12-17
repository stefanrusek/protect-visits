"""VAPID keys for Web Push: generation and resolution (spec 4.1.1).

Formats (what browsers and ``pywebpush``/``py_vapid`` accept):

- public key: URL-safe base64, no padding, of the 65-byte uncompressed P-256 point
  (``0x04 || X || Y``); this is the browser's ``applicationServerKey``.
- private key: URL-safe base64, no padding, of the raw 32-byte private scalar.

:func:`resolve_vapid_keys` returns the configured pair, or else the pair kept in
``<state_dir>/vapid-keys.json``, creating that file (exclusively, mode 0600) the
first time. ``worker`` and ``web`` share the state volume, so they get the same
pair. Keys are never logged; :class:`VapidKeys` leaves the private key out of
its ``repr``.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "VAPID_KEYS_FILENAME",
    "VapidKeys",
    "VapidKeysError",
    "b64url_decode",
    "b64url_encode",
    "generate_vapid_keys",
    "resolve_vapid_keys",
]

VAPID_KEYS_FILENAME = "vapid-keys.json"

# A process that lost the race to create the file reads the winner's file; the
# winner may not have finished writing it yet, so retry for up to ~5 s.
_READ_ATTEMPTS = 50
_READ_DELAY_SECONDS = 0.1


class VapidKeysError(Exception):
    """The kept key file cannot be read or is not a valid key pair."""


@dataclass(frozen=True, slots=True)
class VapidKeys:
    public_key: str
    private_key: str = field(repr=False)


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def generate_vapid_keys() -> VapidKeys:
    """A new ECDSA P-256 VAPID key pair."""
    private = ec.generate_private_key(ec.SECP256R1())
    raw_private = private.private_numbers().private_value.to_bytes(32, "big")
    raw_public = private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return VapidKeys(public_key=b64url_encode(raw_public), private_key=b64url_encode(raw_private))


def _keys_from_json(text: str) -> VapidKeys:
    """Parse the key file. Raises ``ValueError`` if it is not a valid pair."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    public, private = data.get("public_key"), data.get("private_key")
    if not isinstance(public, str) or not isinstance(private, str):
        raise ValueError("public_key and private_key must be strings")
    try:
        raw_public, raw_private = b64url_decode(public), b64url_decode(private)
    except (binascii.Error, ValueError):
        raise ValueError("keys are not URL-safe base64") from None
    if len(raw_public) != 65 or raw_public[0] != 4 or len(raw_private) != 32:
        raise ValueError("keys have the wrong length")
    return VapidKeys(public_key=public, private_key=private)


def _read_keys(path: Path) -> VapidKeys:
    """Read the key file, retrying while it may still be being written."""
    problem = "empty"
    for attempt in range(_READ_ATTEMPTS):
        if attempt:
            time.sleep(_READ_DELAY_SECONDS)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise VapidKeysError(f"cannot read {path}: {exc.strerror or exc}") from None
        if not text.strip():
            problem = "empty"
            continue
        try:
            return _keys_from_json(text)
        except ValueError as exc:  # json.JSONDecodeError is a ValueError
            problem = str(exc)
    raise VapidKeysError(
        f"{path} is not a valid VAPID key pair ({problem}); delete it to generate a new pair"
    )


def _create_keys(path: Path) -> VapidKeys | None:
    """Create ``path`` with a new pair. ``None`` if another process created it first."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return None
    keys = generate_vapid_keys()
    payload = json.dumps({"public_key": keys.public_key, "private_key": keys.private_key})
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        # Leave no half-written file behind for the next start to trip over.
        path.unlink(missing_ok=True)
        raise
    return keys


def resolve_vapid_keys(config: Config, state_dir: str | Path | None = None) -> VapidKeys:
    """The VAPID key pair to use (spec 4.1.1).

    - Both keys configured (``push.vapid_public_key``/``vapid_private_key``):
      that pair.
    - Neither: the pair in ``<state_dir>/vapid-keys.json``, created with a new
      pair (exclusive create, mode 0600) if missing. A caller that loses a
      concurrent create reads the winner's file.

    ``state_dir`` defaults to the directory holding ``paths.state_db``.
    Raises :class:`VapidKeysError` if the kept file is unreadable or invalid.
    """
    push = config.push
    if push.vapid_public_key and push.vapid_private_key:
        return VapidKeys(public_key=push.vapid_public_key, private_key=push.vapid_private_key)
    directory = Path(state_dir) if state_dir is not None else config.paths.state_db.parent
    path = directory / VAPID_KEYS_FILENAME
    if not path.exists():
        directory.mkdir(parents=True, exist_ok=True)
        created = _create_keys(path)
        if created is not None:
            return created
    return _read_keys(path)
