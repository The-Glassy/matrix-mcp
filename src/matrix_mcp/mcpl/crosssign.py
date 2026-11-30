"""Cross-signing: the account's master key signs a self-signing key, which signs the device.

Clients then show the device as verified by its owner instead of as an unknown session. The
private keys live beside the encryption store (0600) and are created once; the first upload
needs no interactive auth (MSC3967). If the account already has cross-signing keys this
store does not hold, nothing is changed.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from typing import TYPE_CHECKING, Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from nio.api import Api

if TYPE_CHECKING:
    from pathlib import Path

    from nio import AsyncClient

    from matrix_mcp.matrix_http import MatrixHTTP

_LOGGER = logging.getLogger(__name__)
_USAGES = {"master": "master", "self_signing": "self_signing", "user_signing": "user_signing"}


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii").rstrip("=")


def _unb64(data: str) -> bytes:
    return base64.b64decode(data + "=" * (-len(data) % 4))


def _public(key: Ed25519PrivateKey) -> str:
    return _b64(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))


def _signable(obj: dict[str, Any]) -> str:
    return str(
        Api.to_canonical_json({k: v for k, v in obj.items() if k not in {"signatures", "unsigned"}})
    )


def sign_json(obj: dict[str, Any], user_id: str, key: Ed25519PrivateKey) -> dict[str, Any]:
    signature = _b64(key.sign(_signable(obj).encode("utf-8")))
    signatures = {u: dict(s) for u, s in (obj.get("signatures") or {}).items()}
    signatures.setdefault(user_id, {})[f"ed25519:{_public(key)}"] = signature
    return {**obj, "signatures": signatures}


def keys_path(store_path: Path) -> Path:
    return store_path.with_name(f"{store_path.name}.cross-signing.json")


def _load(path: Path) -> dict[str, Ed25519PrivateKey] | None:
    try:
        seeds = json.loads(path.read_text(encoding="utf-8"))
        return {name: Ed25519PrivateKey.from_private_bytes(_unb64(seeds[name])) for name in _USAGES}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError):
        _LOGGER.warning("cross-signing key file is unreadable; cross-signing left unchanged")
        raise


def _create(path: Path) -> dict[str, Ed25519PrivateKey]:
    keys = {name: Ed25519PrivateKey.generate() for name in _USAGES}
    seeds = {name: _b64(key.private_bytes_raw()) for name, key in keys.items()}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(seeds, handle)
        handle.flush()
        os.fsync(handle.fileno())
    return keys


def _key_object(user_id: str, usage: str, key: Ed25519PrivateKey) -> dict[str, Any]:
    public = _public(key)
    return {"user_id": user_id, "usage": [usage], "keys": {f"ed25519:{public}": public}}


async def ensure(client: AsyncClient, http: MatrixHTTP, store_path: Path) -> None:
    """Best effort: a failure is logged and messaging continues without cross-signing."""
    try:
        await _ensure(client, http, store_path)
    except Exception:
        _LOGGER.warning("cross-signing setup failed; the device stays unsigned", exc_info=True)


async def _ensure(client: AsyncClient, http: MatrixHTTP, store_path: Path) -> None:
    user_id, device_id = client.user_id, client.device_id
    query = await http.json(
        "POST", "/_matrix/client/v3/keys/query", body={"device_keys": {user_id: []}}
    )
    published_master = (query.get("master_keys") or {}).get(user_id)
    path = keys_path(store_path)
    keys = _load(path)
    if published_master is None:
        keys = keys or _create(path)
        master = _key_object(user_id, "master", keys["master"])
        body: dict[str, object] = {
            "master_key": master,
            "self_signing_key": sign_json(
                _key_object(user_id, "self_signing", keys["self_signing"]), user_id, keys["master"]
            ),
            "user_signing_key": sign_json(
                _key_object(user_id, "user_signing", keys["user_signing"]), user_id, keys["master"]
            ),
        }
        await http.json("POST", "/_matrix/client/v3/keys/device_signing/upload", body=body)
        # The device vouches for its master key, as other clients' first device does.
        olm = client.olm
        if olm is not None:
            signed_master = {
                **master,
                "signatures": {
                    user_id: {f"ed25519:{device_id}": olm.account.sign(_signable(master))}
                },
            }
            await http.json(
                "POST",
                "/_matrix/client/v3/keys/signatures/upload",
                body={user_id: {_public(keys["master"]): signed_master}},
            )
        _LOGGER.info("cross-signing keys created and published")
    elif keys is None or f"ed25519:{_public(keys['master'])}" not in published_master.get(
        "keys", {}
    ):
        _LOGGER.warning("the account has cross-signing keys this store does not hold; not signing")
        return
    device = ((query.get("device_keys") or {}).get(user_id) or {}).get(device_id)
    if device is None:
        # Freshly uploaded device keys are not listed until the next query; sign next start.
        _LOGGER.info("device keys not yet published; the device is signed on the next start")
        return
    ssk = f"ed25519:{_public(keys['self_signing'])}"
    if ssk in ((device.get("signatures") or {}).get(user_id) or {}):
        return
    signed = sign_json(device, user_id, keys["self_signing"])
    await http.json(
        "POST", "/_matrix/client/v3/keys/signatures/upload", body={user_id: {device_id: signed}}
    )
    _LOGGER.info("device %s signed with the self-signing key", device_id)
