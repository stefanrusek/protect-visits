"""VAPID key generation for Web Push.

Formats (what browsers and ``pywebpush``/``py_vapid`` accept):

- public key: URL-safe base64, no padding, of the 65-byte uncompressed P-256 point
  (``0x04 || X || Y``); this is the browser's ``applicationServerKey``.
- private key: URL-safe base64, no padding, of the raw 32-byte private scalar.
"""

from __future__ import annotations

import base64
from typing import NamedTuple

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

__all__ = ["VapidKeys", "b64url_decode", "b64url_encode", "generate_vapid_keys"]


class VapidKeys(NamedTuple):
    public_key: str
    private_key: str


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
