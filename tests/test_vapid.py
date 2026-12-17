"""C0 acceptance 12: resolve_vapid_keys (configured pair, or kept in vapid-keys.json)."""

from __future__ import annotations

import json
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from c0_samples import make_config
from protect_visits import vapid as vapid_mod
from protect_visits.config import Config, PathsConfig
from protect_visits.vapid import (
    VAPID_KEYS_FILENAME,
    VapidKeys,
    VapidKeysError,
    b64url_decode,
    b64url_encode,
    generate_vapid_keys,
    resolve_vapid_keys,
)


def _with_state(cfg: Config, state_dir: Path) -> Config:
    paths = PathsConfig(data_dir=state_dir.parent / "data", state_db=state_dir / "pv.sqlite")
    return cfg.model_copy(update={"paths": paths})


def _assert_valid_pair(keys: VapidKeys) -> None:
    from py_vapid import Vapid

    raw_pub, raw_priv = b64url_decode(keys.public_key), b64url_decode(keys.private_key)
    assert len(raw_pub) == 65 and raw_pub[0] == 4
    assert len(raw_priv) == 32
    vapid = Vapid.from_string(keys.private_key)
    pub = vapid.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    assert b64url_encode(pub) == keys.public_key


def test_configured_keys_are_returned(tmp_path: Path) -> None:
    cfg = make_config(PV_VAPID_PUBLIC_KEY="pub", PV_VAPID_PRIVATE_KEY="priv")
    keys = resolve_vapid_keys(cfg, tmp_path)
    assert keys == VapidKeys(public_key="pub", private_key="priv")
    assert not (tmp_path / VAPID_KEYS_FILENAME).exists()


def test_creates_file_with_mode_0600_and_reuses_it(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    first = resolve_vapid_keys(make_config(), state)
    path = state / VAPID_KEYS_FILENAME
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {
        "public_key": first.public_key,
        "private_key": first.private_key,
    }
    _assert_valid_pair(first)
    assert resolve_vapid_keys(make_config(), state) == first
    assert resolve_vapid_keys(make_config(), str(state)) == first


def test_state_dir_defaults_to_state_db_directory(tmp_path: Path) -> None:
    state = tmp_path / "state" / "nested"  # created if missing
    cfg = _with_state(make_config(), state)
    keys = resolve_vapid_keys(cfg)
    assert (state / VAPID_KEYS_FILENAME).is_file()
    assert resolve_vapid_keys(cfg, state) == keys


def test_existing_file_is_used(tmp_path: Path) -> None:
    kept = generate_vapid_keys()
    (tmp_path / VAPID_KEYS_FILENAME).write_text(
        json.dumps({"public_key": kept.public_key, "private_key": kept.private_key})
    )
    assert resolve_vapid_keys(make_config(), tmp_path) == kept


def test_concurrent_callers_get_the_same_pair(tmp_path: Path) -> None:
    cfg = make_config()
    callers = 8
    barrier = threading.Barrier(callers)

    def call() -> VapidKeys:
        barrier.wait()
        return resolve_vapid_keys(cfg, tmp_path)

    with ThreadPoolExecutor(callers) as pool:
        results = list(pool.map(lambda _: call(), range(callers)))
    assert len(set(results)) == 1
    stored = json.loads((tmp_path / VAPID_KEYS_FILENAME).read_text())
    assert stored["public_key"] == results[0].public_key


def test_loser_waits_for_a_file_still_being_written(tmp_path: Path) -> None:
    path = tmp_path / VAPID_KEYS_FILENAME
    path.touch(mode=0o600)  # the winner has created it but not written yet
    winner = generate_vapid_keys()

    def finish_writing() -> None:
        time.sleep(0.3)
        path.write_text(
            json.dumps({"public_key": winner.public_key, "private_key": winner.private_key})
        )

    writer = threading.Thread(target=finish_writing)
    writer.start()
    try:
        assert resolve_vapid_keys(make_config(), tmp_path) == winner
    finally:
        writer.join()


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{not json",
        "[]",
        '{"public_key": "abc"}',
        '{"public_key": "AAAA", "private_key": "AAAA"}',
    ],
)
def test_invalid_file_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    monkeypatch.setattr(vapid_mod, "_READ_ATTEMPTS", 2)
    monkeypatch.setattr(vapid_mod, "_READ_DELAY_SECONDS", 0.01)
    (tmp_path / VAPID_KEYS_FILENAME).write_text(content)
    with pytest.raises(VapidKeysError, match="vapid-keys.json"):
        resolve_vapid_keys(make_config(), tmp_path)


def test_private_key_not_in_repr() -> None:
    keys = generate_vapid_keys()
    assert keys.private_key not in repr(keys)
    assert keys.public_key in repr(keys)
