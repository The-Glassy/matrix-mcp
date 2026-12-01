"""Encrypted history sharing (MSC4268): new members read what was sent before they joined.

Element (matrix-rust-sdk >= 0.17) does this on invite: the inviter uploads an encrypted *key
bundle* — the room's Megolm sessions that were sent while history was `shared` — and sends its
location and key to each of the invitee's cross-signed devices in an Olm-encrypted to-device
event `m.room_key_bundle`. This module does the same, for both sides:

- **Flags.** A session is shareable only if its sender marked it `shared_history` (MSC3061
  flag, in `m.room_key`). Received flags are recorded per session; our own outbound sessions
  carry the flag when the room's history is `shared`/`world_readable`, and are rotated when
  that changes (MSC4268).
- **Sending** (`share_history`): only while the room's history is currently shared (as
  Element), only flagged sessions (the rest are listed as withheld), only to the given devices
  of a user this server may share with (`MATRIX_MCP_SHARE_HISTORY_TO`), and only if each device
  is signed by its owner's cross-signing keys (MSC4268).
- **Receiving**: a bundle is kept in the store directory until it can be judged. It is imported
  only from a trusted sharer (`MATRIX_MCP_HISTORY_FROM`, e.g. the spawner that made this
  device), or from a user whose invitation to that room we accepted within 24 hours (MSC4268,
  as Element and matrix-rust-sdk). It must carry `sender_device_keys` matching the Olm
  sender. Only keys for the bundle's own room are imported; who shared them is recorded.

The record (`history.json`, 0600) sits inside the crypto store directory: flags, invitations,
pending bundle locations (with the key of the encrypted bundle) and who shared what. No Megolm
key is ever written outside the store.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import time
from typing import TYPE_CHECKING, Any, cast

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from nio.crypto.attachments import encrypt_attachment
from nio.crypto.sessions import InboundGroupSession

from matrix_mcp.matrix_http import quote_matrix_id
from matrix_mcp.matrix_media import EventAttachment, MatrixMedia
from matrix_mcp.mcpl.crosssign import _signable, _unb64

if TYPE_CHECKING:
    from pathlib import Path

    from nio import AsyncClient

    from matrix_mcp.matrix_http import MatrixHTTP

_LOGGER = logging.getLogger(__name__)

BUNDLE_TYPES = ("m.room_key_bundle", "io.element.msc4268.room_key_bundle")
SEND_TYPE = "m.room_key_bundle"
FLAG_KEYS = ("shared_history", "org.matrix.msc3061.shared_history")
SHAREABLE = frozenset({"shared", "world_readable"})
RECENT_INVITE_SECONDS = 24 * 3600
PENDING_BUNDLE_SECONDS = 7 * 24 * 3600
MEGOLM = "m.megolm.v1.aes-sha2"
MAX_BUNDLE_BYTES = 20 * 1024 * 1024


def _users(value: str | None) -> frozenset[str]:
    return frozenset(item.strip() for item in (value or "").split(",") if item.strip())


def trusted_sharers() -> frozenset[str]:
    """MATRIX_MCP_HISTORY_FROM: users whose bundles are imported without a recent invitation."""
    return _users(os.environ.get("MATRIX_MCP_HISTORY_FROM"))


def share_recipients() -> re.Pattern[str] | None:
    """MATRIX_MCP_SHARE_HISTORY_TO: a full-match regex of users this server may share with."""
    value = os.environ.get("MATRIX_MCP_SHARE_HISTORY_TO", "").strip()
    return re.compile(value) if value else None


class HistoryStore:
    """history.json inside the crypto store directory (0600, written atomically)."""

    def __init__(self, store_path: Path) -> None:
        self.path = store_path / "history.json"
        self.flags: dict[str, dict[str, bool]] = {}
        self.outbound: dict[str, bool] = {}
        self.invites: dict[str, dict[str, Any]] = {}
        self.bundles: list[dict[str, Any]] = []
        self.shared_by: dict[str, list[dict[str, Any]]] = {}
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.flags = {r: dict(s) for r, s in raw.get("flags", {}).items()}
            self.invites = dict(raw.get("invites", {}))
            self.bundles = list(raw.get("bundles", []))
            self.shared_by = {r: list(v) for r, v in raw.get("shared_by", {}).items()}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{secrets.token_hex(4)}")
        data = {
            "flags": self.flags,
            "invites": self.invites,
            "bundles": self.bundles,
            "shared_by": self.shared_by,
        }
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        tmp.replace(self.path)

    def flag(self, room_id: str, session_id: str) -> bool:
        return self.flags.get(room_id, {}).get(session_id) is True

    def set_flag(self, room_id: str, session_id: str, value: bool) -> None:  # noqa: FBT001
        if self.flags.get(room_id, {}).get(session_id) != value:
            self.flags.setdefault(room_id, {})[session_id] = value
            self.save()

    def note_invite(self, room_id: str, inviter: str, now: float | None = None) -> None:
        self.invites[room_id] = {"inviter": inviter, "at": now if now is not None else time.time()}
        self.save()


def install(client: AsyncClient, store: HistoryStore) -> None:
    """Hook the client's Olm machine: record flags, flag our own room keys, keep bundles."""
    olm = client.olm
    if olm is None or getattr(olm, "_history_store", None) is not None:
        return
    setattr(olm, "_history_store", store)  # noqa: B010 - nio's Olm has no such slot.
    handle = olm._handle_olm_event  # noqa: SLF001
    encrypt = olm._olm_encrypt  # noqa: SLF001

    def handle_olm_event(sender: str, sender_key: str, payload: dict[str, Any]) -> Any:
        kind = payload.get("type")
        if kind in BUNDLE_TYPES:
            content = payload.get("content")
            keys = payload.get("keys")
            if isinstance(content, dict) and isinstance(keys, dict):
                store.bundles.append(
                    {"sender": sender, "sender_key": sender_key, "ed25519": keys.get("ed25519"),
                     "content": content, "received": time.time()}
                )  # fmt: skip
                store.save()
                _LOGGER.info("received a room key bundle from %s", sender)
            return None
        result = handle(sender, sender_key, payload)
        content = payload.get("content")
        if kind == "m.room_key" and isinstance(content, dict) and result is not None:
            room_id, session_id = content.get("room_id"), content.get("session_id")
            if isinstance(room_id, str) and isinstance(session_id, str):
                store.set_flag(room_id, session_id, any(content.get(k) is True for k in FLAG_KEYS))
        return result

    def olm_encrypt(session: Any, device: Any, message_type: str, content: dict[str, Any]) -> Any:
        if message_type == "m.room_key" and isinstance(content.get("room_id"), str):
            room_id = content["room_id"]
            shared = store.outbound.get(room_id, False)
            content = {**content, "shared_history": shared}
            if isinstance(content.get("session_id"), str):
                store.set_flag(room_id, content["session_id"], shared)
        return encrypt(session, device, message_type, content)

    setattr(olm, "_handle_olm_event", handle_olm_event)  # noqa: B010 - Wraps nio's method.
    setattr(olm, "_olm_encrypt", olm_encrypt)  # noqa: B010 - Wraps nio's method.


def store_of(client: AsyncClient) -> HistoryStore | None:
    return getattr(client.olm, "_history_store", None) if client.olm is not None else None


async def history_visibility(http: MatrixHTTP, room_id: str) -> str:
    room = quote_matrix_id(room_id, sigil="!", label="room ID")
    try:
        state = await http.json(
            "GET", f"/_matrix/client/v3/rooms/{room}/state/m.room.history_visibility/"
        )
    except RuntimeError:
        return "shared"  # The spec's default when the room has no such state.
    value = state.get("history_visibility")
    return value if isinstance(value, str) else "shared"


async def prepare_outbound(client: AsyncClient, http: MatrixHTTP, room_id: str) -> None:
    """Before sharing a new outbound session: flag it by the room's history visibility, and
    rotate the current one if the visibility changed since it was made (MSC4268)."""
    store = store_of(client)
    olm = client.olm
    if store is None or olm is None:
        return
    shared = await history_visibility(http, room_id) in SHAREABLE
    session = olm.outbound_group_sessions.get(room_id)
    if session is not None and store.flags.get(room_id, {}).get(session.id, shared) != shared:
        _LOGGER.info("history visibility of %s changed; rotating its room key", room_id)
        olm.outbound_group_sessions.pop(room_id, None)
    store.outbound[room_id] = shared


# -- receiving -------------------------------------------------------------------------------


def _bundle_sender_ok(bundle: dict[str, Any]) -> bool:
    """sender_device_keys (MSC4147) must name the Olm sender: its user, curve25519 and ed25519."""
    device = bundle["content"].get("sender_device_keys")
    if not isinstance(device, dict) or device.get("user_id") != bundle["sender"]:
        return False
    device_id = device.get("device_id")
    keys = device.get("keys") or {}
    return (
        isinstance(device_id, str)
        and keys.get(f"curve25519:{device_id}") == bundle["sender_key"]
        and keys.get(f"ed25519:{device_id}") == bundle.get("ed25519")
    )


def _bundle_trusted(
    store: HistoryStore, bundle: dict[str, Any], trusted: frozenset[str], now: float
) -> bool | None:
    """True: import. False: drop. None: keep (an invitation from this sender may come)."""
    sender, room_id = bundle["sender"], bundle["content"].get("room_id")
    if sender in trusted:
        return True
    invite = store.invites.get(room_id) if isinstance(room_id, str) else None
    if (
        invite
        and invite.get("inviter") == sender
        and now - float(invite.get("at", 0)) <= RECENT_INVITE_SECONDS
    ):
        return True
    return None if now - float(bundle.get("received", now)) < PENDING_BUNDLE_SECONDS else False


def _import_keys(olm: Any, room_id: str, parsed: object, sharer_key: str) -> int:
    """Import the bundle's keys for room_id; returns how many sessions it held."""
    count = 0
    keys = cast("dict[str, Any]", parsed).get("room_keys") if isinstance(parsed, dict) else None
    for key in keys if isinstance(keys, list) else []:
        if (
            not isinstance(key, dict)
            or key.get("room_id") != room_id
            or key.get("algorithm") != MEGOLM
        ):
            continue
        claimed = (key.get("sender_claimed_keys") or {}).get("ed25519")
        sender_key, session_key = key.get("sender_key"), key.get("session_key")
        if not (
            isinstance(claimed, str)
            and isinstance(sender_key, str)
            and isinstance(session_key, str)
        ):
            continue
        try:
            session = InboundGroupSession.import_session(
                session_key, claimed, sender_key, room_id, [sharer_key]
            )
        except Exception:  # noqa: BLE001 - One bad key never stops the rest.
            _LOGGER.warning("skipped an unreadable key in a room key bundle for %s", room_id)
            continue
        if olm.inbound_group_store.add(session):
            olm.save_inbound_group_session(session)
        count += 1
    return count


async def _download(media: MatrixMedia, content: dict[str, Any]) -> object:
    file = content.get("file")
    url = file.get("url") if isinstance(file, dict) else None
    if not isinstance(file, dict) or not isinstance(url, str):
        msg = "the bundle names no file"
        raise TypeError(msg)
    data, _ = await media.download_bytes(
        url,
        attachment=EventAttachment(url=url, encryption=file),
        max_bytes=MAX_BUNDLE_BYTES,
    )
    return json.loads(data)


async def process_bundles(client: AsyncClient, http: MatrixHTTP, now: float | None = None) -> int:
    """Import every bundle that may be imported now; returns the number of sessions imported."""
    store = store_of(client)
    olm = client.olm
    if store is None or olm is None or not store.bundles:
        return 0
    now = now if now is not None else time.time()
    trusted = trusted_sharers()
    media = MatrixMedia(http)
    imported = 0
    keep: list[dict[str, Any]] = []
    for bundle in list(store.bundles):
        room_id = bundle["content"].get("room_id")
        if not isinstance(room_id, str) or not _bundle_sender_ok(bundle):
            _LOGGER.warning(
                "dropped a room key bundle from %s: sender keys mismatch", bundle["sender"]
            )
            continue
        verdict = _bundle_trusted(store, bundle, trusted, now)
        if verdict is None:
            keep.append(bundle)
            continue
        if not verdict:
            _LOGGER.warning("dropped a room key bundle from %s: not trusted", bundle["sender"])
            continue
        try:
            parsed = await _download(media, bundle["content"])
        except (RuntimeError, TypeError, ValueError) as exc:
            _LOGGER.warning("room key bundle from %s unusable: %s", bundle["sender"], exc)
            continue
        count = _import_keys(olm, room_id, parsed, bundle["sender_key"])
        store.shared_by.setdefault(room_id, []).append(
            {"sender": bundle["sender"], "sessions": count, "at": now}
        )
        imported += count
        _LOGGER.info("imported %d room key(s) for %s from %s", count, room_id, bundle["sender"])
    store.bundles = keep
    store.save()
    return imported


# -- sending ---------------------------------------------------------------------------------


def _verify(obj: dict[str, Any], user_id: str, key_id: str, public_b64: str) -> bool:
    signature = ((obj.get("signatures") or {}).get(user_id) or {}).get(key_id)
    if not isinstance(signature, str):
        return False
    try:
        Ed25519PublicKey.from_public_bytes(_unb64(public_b64)).verify(
            _unb64(signature), _signable(obj).encode()
        )
    except (InvalidSignature, ValueError):
        return False
    return True


def cross_signed_devices(query: dict[str, Any], user_id: str) -> dict[str, dict[str, Any]]:
    """The user's devices signed by its self-signing key, itself signed by its master key."""
    master = (query.get("master_keys") or {}).get(user_id)
    ssk = (query.get("self_signing_keys") or {}).get(user_id)
    if not isinstance(master, dict) or not isinstance(ssk, dict):
        return {}
    master_key = next(iter((master.get("keys") or {}).values()), None)
    ssk_id, ssk_key = next(iter((ssk.get("keys") or {}).items()), (None, None))
    if not isinstance(master_key, str) or not isinstance(ssk_key, str):
        return {}
    if not _verify(ssk, user_id, f"ed25519:{master_key}", master_key):
        return {}
    devices = (query.get("device_keys") or {}).get(user_id) or {}
    return {
        d: keys
        for d, keys in devices.items()
        if isinstance(keys, dict) and _verify(keys, user_id, str(ssk_id), ssk_key)
    }


def _bundle_entries(olm: Any, store: HistoryStore, room_id: str) -> tuple[list[Any], list[Any]]:
    """The room's sessions: flagged ones as keys, the others as withheld (MSC4268)."""
    room_keys: list[dict[str, Any]] = []
    withheld: list[dict[str, Any]] = []
    for s in olm.inbound_group_store:
        if s.room_id != room_id:
            continue
        base = {"algorithm": MEGOLM, "room_id": room_id, "sender_key": s.sender_key}
        if store.flag(room_id, s.id):
            room_keys.append(
                {
                    **base,
                    "session_id": s.id,
                    "sender_claimed_keys": {"ed25519": s.ed25519},
                    "session_key": s.export_session(s.first_known_index),
                }
            )
        else:
            withheld.append(
                {
                    **base,
                    "session_id": s.id,
                    "code": "m.history_not_shared",
                    "reason": "The sender did not share this history",
                }
            )
    return room_keys, withheld


async def share_history(  # noqa: PLR0911 - One exit per reason nothing is shared.
    client: AsyncClient, http: MatrixHTTP, room_id: str, user_id: str, device_ids: list[str]
) -> dict[str, Any]:
    """Send the room's shareable keys to the given cross-signed devices of user_id."""
    allowed = share_recipients()
    if allowed is None or not allowed.fullmatch(user_id):
        return {
            "shared": False,
            "reason": f"{user_id} is not a user this server shares history with",
        }
    olm, store = client.olm, store_of(client)
    if olm is None or store is None:
        return {"shared": False, "reason": "encryption is not available"}
    visibility = await history_visibility(http, room_id)
    if visibility not in SHAREABLE:
        return {
            "shared": False,
            "reason": f"the room's history visibility is {visibility}, not shared",
        }
    room_keys, withheld = _bundle_entries(olm, store, room_id)
    query = await http.json(
        "POST",
        "/_matrix/client/v3/keys/query",
        body={"device_keys": {user_id: [], client.user_id: []}},
    )
    signed = cross_signed_devices(query, user_id)
    recipients = [d for d in device_ids if d in signed]
    skipped = [d for d in device_ids if d not in signed]
    own = ((query.get("device_keys") or {}).get(client.user_id) or {}).get(client.device_id)
    if not recipients:
        return {
            "shared": False,
            "reason": "no requested device is cross-signed by its owner",
            "skipped": skipped,
        }
    if not isinstance(own, dict):
        return {"shared": False, "reason": "this device's keys are not published"}
    ciphertext, keys = encrypt_attachment(
        json.dumps({"room_keys": room_keys, "withheld": withheld}).encode()
    )
    uploaded = await MatrixMedia(http).upload_bytes(
        ciphertext, "room-key-bundle", content_type="application/octet-stream"
    )
    file = {"url": uploaded.content_uri, **keys}
    content = {"room_id": room_id, "file": file, "sender_device_keys": own}
    # Olm sessions to each recipient device (claiming a one-time key where needed).
    olm.users_for_key_query.add(user_id)
    await client.keys_query()
    missing = olm.get_missing_sessions([user_id])
    if missing.get(user_id):
        await client.keys_claim({user_id: [d for d in missing[user_id] if d in recipients]})
    messages: dict[str, Any] = {}
    for device_id in recipients:
        device = (
            olm.device_store[user_id].get(device_id) if user_id in olm.device_store.users else None
        )
        session = olm.session_store.get(device.curve25519) if device is not None else None
        if device is None or session is None:
            skipped.append(device_id)
            continue
        messages[device_id] = olm._olm_encrypt(session, device, SEND_TYPE, content)  # noqa: SLF001
    if not messages:
        return {
            "shared": False,
            "reason": "no Olm session with the requested devices",
            "skipped": skipped,
        }
    txn = secrets.token_hex(12)
    await http.json(
        "PUT",
        f"/_matrix/client/v3/sendToDevice/m.room.encrypted/{txn}",
        body={"messages": {user_id: messages}},
    )
    _LOGGER.info(
        "shared %d room key(s) of %s with %s (%d device(s))",
        len(room_keys),
        room_id,
        user_id,
        len(messages),
    )
    return {
        "shared": True,
        "sessions": len(room_keys),
        "withheld": len(withheld),
        "devices": sorted(messages),
        "skipped": skipped,
    }
