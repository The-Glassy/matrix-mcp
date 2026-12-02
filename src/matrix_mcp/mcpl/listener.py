"""The /sync loop: invitations, room registration and `channels/incoming` delivery.

Durability: the sync token is saved only after a batch has been handed to the host, so a
restart continues where delivery stopped and never replays what was delivered (event IDs
already handed over are also remembered). The first start of a fresh state takes a quiet
baseline: nothing from before it is delivered.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nio import JoinResponse, MegolmEvent, SyncResponse

from matrix_mcp import history
from matrix_mcp.e2ee import _decrypt_with, set_shared_session
from matrix_mcp.matrix_http import MatrixHTTP, quote_matrix_id
from matrix_mcp.matrix_media import EventAttachment, MatrixMedia
from matrix_mcp.mcpl import crosssign, transcribe
from matrix_mcp.mcpl.incoming import (
    Attachment,
    Incoming,
    Me,
    ReplyTarget,
    RoomInfo,
    as_dict,
    build_message,
    build_notice,
    channel_id,
    descriptor,
    quieted,
    snippet,
)
from matrix_mcp.mcpl.policy import INCOMING, REGISTER
from matrix_mcp.mcpl.state import ListenerState

if TYPE_CHECKING:
    from nio import AsyncClient
    from nio.rooms import MatrixRoom

    from matrix_mcp.config import MatrixMCPConfig
    from matrix_mcp.e2ee import MatrixE2EE
    from matrix_mcp.mcpl.policy import Grant
    from matrix_mcp.mcpl.protocol import McplConnection
    from matrix_mcp.mcpl.settings import ListenerSettings

_LOGGER = logging.getLogger(__name__)

TIMELINE_TYPES = ["m.room.message", "m.room.encrypted", "m.reaction", "m.room.redaction"]
# State changes in the timeline keep nio's room model (name, members, encryption, type) current;
# homeservers need not repeat a filtered-out timeline state event in the state block.
ROOM_STATE_TYPES = [
    "m.room.create",
    "m.room.name",
    "m.room.canonical_alias",
    "m.room.member",
    "m.room.encryption",
]
SYNC_FILTER: dict[str, Any] = {
    "presence": {"types": []},
    # The direct-chat map: chats this account starts itself are direct too.
    "account_data": {"types": ["m.direct"]},
    "room": {
        "timeline": {"limit": 50, "types": TIMELINE_TYPES + ROOM_STATE_TYPES},
        "ephemeral": {"types": []},
        "account_data": {"types": []},
        "state": {"lazy_load_members": False},
    },
}
MEDIA_MSGTYPES = {"m.image": "image", "m.audio": "audio", "m.video": "video", "m.file": "file"}
INLINE_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
UNDECRYPTABLE_GRACE_SECONDS = 60.0
DELIVERY_ATTEMPTS = 3
_SAFE = re.compile(r"[^\w.-]+")  # Unicode letters stay: file names are often not English.


def safe_name(name: str, *, fallback: str = "file") -> str:
    """A file name that cannot leave its directory or hide itself."""
    cleaned = _SAFE.sub("_", Path(name.replace("\\", "/")).name).lstrip(".").strip()
    return (cleaned or fallback)[:120]


def save_attachment(
    root: Path, room_id: str, event_id: str, filename: str, mimetype: str | None, data: bytes
) -> Path:
    """<root>/<room>/<event>-<name>: directories 0700, the file 0600, never through a link."""
    directory = root / safe_name(room_id.lstrip("!"), fallback="room")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    directory.chmod(0o700)
    name = safe_name(filename)
    if "." not in name and mimetype:
        name += mimetypes.guess_extension(mimetype) or ""
    path = directory / f"{safe_name(event_id.lstrip('$'), fallback='event')[:24]}-{name}"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return path


class MatrixListener:
    def __init__(
        self,
        config: MatrixMCPConfig,
        settings: ListenerSettings,
        connection: McplConnection,
        grant: Grant,
        crypto: MatrixE2EE,
        *,
        http: MatrixHTTP | None = None,
    ) -> None:
        if not config.user_id:
            msg = "Matrix user ID is not configured"
            raise RuntimeError(msg)
        self.config = config
        self.settings = settings
        self.connection = connection
        self.grant = grant
        self.crypto = crypto
        self.http = http or MatrixHTTP(config)
        self.media = MatrixMedia(self.http)
        state_dir = settings.state_dir or crypto.store_path.parent
        self.state = ListenerState.load(state_dir / "mcpl-listener.json")
        self.me = Me(config.user_id)
        self.client: AsyncClient | None = None
        self.registered: set[str] = set()
        # What the host was last told about each registered channel.
        self.announced: dict[str, dict[str, Any]] = {}
        self.rooms: dict[str, RoomInfo] = {}
        # Undecryptable events waiting for their room key: event_id -> (room, raw, first seen).
        self.pending: dict[str, tuple[str, dict[str, Any], float]] = {}
        self.last_incoming: dict[str, tuple[str, str | None, float]] = {}
        # Consecutive messages from bots (or us) per room since a person last wrote.
        self.bot_chain: dict[str, int] = {}
        self.ready = asyncio.Event()

    # -- lifecycle --------------------------------------------------------------------------

    async def run(self) -> None:
        """Sync until cancelled; transient failures back off and retry."""
        self.client = await self.crypto.session()
        set_shared_session(self.crypto)
        try:
            await self._own_profile()
            await crosssign.ensure(self.client, self.http, self.crypto.store_path)
            first = True
            backoff = 1.0
            while True:
                try:
                    await self._sync_once(first=first)
                    first = False
                    backoff = 1.0
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _LOGGER.exception("sync failed; retrying in %.0fs", backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60.0)
        finally:
            set_shared_session(None)
            await self.crypto.aclose()

    async def _own_profile(self) -> None:
        try:
            profile = await self.http.json(
                "GET",
                "/_matrix/client/v3/profile/"
                + quote_matrix_id(self.me.user_id, sigil="@", label="user ID"),
            )
        except RuntimeError:
            return
        name = profile.get("displayname")
        if isinstance(name, str) and name:
            self.me = Me(self.me.user_id, name)

    async def _sync_once(self, *, first: bool) -> None:
        client = self.client
        assert client is not None  # noqa: S101 - run() sets it.
        baseline = self.state.since is None
        response = await client.sync(
            timeout=0 if first else self.settings.sync_timeout_ms,
            since=self.state.since,
            sync_filter=SYNC_FILTER,
            full_state=first,
            set_presence="online",
        )
        if not isinstance(response, SyncResponse):
            msg = f"Matrix sync failed: {response}"
            raise RuntimeError(msg)  # noqa: TRY004 - Upstream error response.
        await self._keys_housekeeping(response)
        changed = self._note_direct_rooms(response)
        self._refresh_rooms(set(response.rooms.join) | changed, client)
        if first:
            await self._register_all()
        else:
            await self._announce_updates()
        messages: list[dict[str, Any]] = []
        if baseline:
            _LOGGER.info("first start: quiet baseline at %s", response.next_batch)
            for join_info in response.rooms.join.values():
                for event in join_info.timeline.events:
                    if (
                        isinstance(getattr(event, "source", None), dict)
                        and "event_id" in event.source
                    ):
                        self.state.note_delivered(event.source["event_id"])
        else:
            known = set(self.registered)
            await self._announce_new_rooms(response)
            for room_id, join_info in response.rooms.join.items():
                for event in join_info.timeline.events:
                    built = await self._handle_event(room_id, event)
                    if built is not None:
                        messages.append(built)
                # A room joined in this batch starts limited: its history is not missed news.
                if join_info.timeline.limited and channel_id(room_id) in known and not first:
                    _LOGGER.info(
                        "room %s: more messages than one sync returns; older ones skipped", room_id
                    )
        await self._handle_invites(response)
        # Keys from a room key bundle (MSC4268) — a new device gets its bundle in its first
        # sync — may unlock history and events waiting for them.
        try:
            await history.process_bundles(client, self.http)
        except Exception:  # noqa: BLE001 - Retried after the next sync.
            _LOGGER.warning("room key bundles could not be processed; retrying after the next sync")
        if not baseline:
            messages += await self._retry_pending()
        await self._handle_leaves(response)
        if messages:
            await self._deliver(messages)
        self.state.since = response.next_batch
        self.state.save()
        self.ready.set()

    async def _keys_housekeeping(self, response: SyncResponse) -> None:
        client = self.client
        assert client is not None  # noqa: S101
        olm = client.olm
        if olm is not None:
            # nio ignores a zero count, which would stop one-time key uploads for good.
            olm.uploaded_key_count = response.device_key_count.signed_curve25519 or 0
        try:
            if client.should_upload_keys:
                await client.keys_upload()
            if client.should_query_keys:
                await client.keys_query()
            if client.should_claim_keys:
                await client.keys_claim(client.get_users_for_key_claiming())
            await client.send_to_device_messages()
        except Exception:  # noqa: BLE001 - Retried after the next sync.
            _LOGGER.warning("key maintenance failed; retrying after the next sync")

    # -- rooms ------------------------------------------------------------------------------

    def _note_direct_rooms(self, response: SyncResponse) -> set[str]:
        """Rooms newly listed in the account's m.direct map (e.g. a chat it started)."""
        added: set[str] = set()
        for event in response.account_data_events:
            content = getattr(event, "content", None)
            if getattr(event, "type", None) != "m.direct" or not isinstance(content, dict):
                continue
            for rooms in content.values():
                if isinstance(rooms, list):
                    added.update(r for r in rooms if isinstance(r, str))
        added -= self.state.direct_rooms
        self.state.direct_rooms |= added
        return added

    def _refresh_rooms(self, room_ids: set[str], client: AsyncClient) -> None:
        for room_id in room_ids:
            room = client.rooms.get(room_id)
            if room is not None:
                info = self._room_info(room)
                if info is not None:
                    self.rooms[room_id] = info

    def _room_info(self, room: MatrixRoom) -> RoomInfo | None:
        if room.room_type == "m.space":
            return None
        others = [uid for uid in room.users if uid != self.me.user_id]
        member_count = room.joined_count or len(room.users)
        is_direct = room.room_id in self.state.direct_rooms or (
            not room.name and member_count == 2 and len(others) == 1  # noqa: PLR2004
        )
        partner = room.user_name(others[0]) if len(others) == 1 else None
        return RoomInfo(
            room_id=room.room_id,
            name=room.name or room.canonical_alias,
            is_direct=is_direct,
            encrypted=room.encrypted,
            member_count=member_count,
            partner_name=partner or (others[0] if len(others) == 1 else None),
        )

    def descriptors(self) -> list[dict[str, Any]]:
        return [descriptor(info) for info in self.rooms.values()]

    async def _register_all(self) -> None:
        if not self.grant.allows(REGISTER):
            _LOGGER.warning("channels.register not granted: rooms are not registered")
            return
        channels = self.descriptors()
        result = await self.connection.request("channels/register", {"channels": channels})
        accepted = {
            r.get("id") for r in (result or {}).get("results", []) if r.get("accepted") is True
        } or {c["id"] for c in channels}
        self.registered = set(accepted)
        self.announced = {c["id"]: c for c in channels if c["id"] in self.registered}
        _LOGGER.info("registered %d Matrix room(s) as channels", len(self.registered))

    async def _announce_new_rooms(self, response: SyncResponse) -> None:
        added = [
            descriptor(self.rooms[room_id])
            for room_id in response.rooms.join
            if room_id in self.rooms and channel_id(room_id) not in self.registered
        ]
        if added and self.grant.allows(REGISTER):
            await self.connection.request("channels/changed", {"added": added})
            self.registered.update(c["id"] for c in added)
            self.announced.update({c["id"]: c for c in added})
            _LOGGER.info("registered %d new room(s)", len(added))

    async def _announce_updates(self) -> None:
        """Tell the host when a registered room's name, kind or encryption changed."""
        updated = [
            current
            for info in self.rooms.values()
            if (current := descriptor(info))["id"] in self.registered
            and self.announced.get(current["id"]) not in (None, current)
        ]
        if updated and self.grant.allows(REGISTER):
            await self.connection.request("channels/changed", {"updated": updated})
            self.announced.update({c["id"]: c for c in updated})
            _LOGGER.info("updated %d room(s)", len(updated))

    async def _handle_invites(self, response: SyncResponse) -> None:
        client = self.client
        assert client is not None  # noqa: S101
        for room_id, invite in response.rooms.invite.items():
            member = next(
                (
                    e
                    for e in invite.invite_state
                    if getattr(e, "state_key", None) == self.me.user_id
                    and getattr(e, "membership", None) == "invite"
                ),
                None,
            )
            inviter = getattr(member, "sender", None)
            if inviter not in self.settings.invite_from:
                if self.state.ignored_invites.get(room_id) != inviter:
                    _LOGGER.warning(
                        "ignoring invitation to %s from %s (not an allowed inviter)",
                        room_id,
                        inviter,
                    )
                    self.state.ignored_invites[room_id] = str(inviter)
                continue
            joined = await client.join(room_id)
            if not isinstance(joined, JoinResponse):
                _LOGGER.warning("could not join %s (invited by %s): %s", room_id, inviter, joined)
                continue
            content = getattr(member, "content", None) or {}
            if content.get("is_direct") is True:
                self.state.direct_rooms.add(room_id)
            self.state.ignored_invites.pop(room_id, None)
            store = history.store_of(client)
            if store is not None:
                store.note_invite(room_id, str(inviter))
            _LOGGER.info("joined %s, invited by %s", room_id, inviter)

    async def _handle_leaves(self, response: SyncResponse) -> None:
        removed = [channel_id(r) for r in response.rooms.leave if channel_id(r) in self.registered]
        for room_id in response.rooms.leave:
            self.rooms.pop(room_id, None)
            self.state.direct_rooms.discard(room_id)
        if removed and self.grant.allows(REGISTER):
            await self.connection.request("channels/changed", {"removed": removed})
            self.registered.difference_update(removed)
            for channel in removed:
                self.announced.pop(channel, None)

    # -- events -----------------------------------------------------------------------------

    async def _handle_event(self, room_id: str, event: object) -> dict[str, Any] | None:
        source = getattr(event, "source", None)
        if not isinstance(source, dict) or not isinstance(source.get("event_id"), str):
            return None
        event_id = source["event_id"]
        sender = source.get("sender")
        if source.get("type") in {
            "m.room.message",
            "m.room.encrypted",
        } and not self.state.was_delivered(event_id):
            self._count_chain(room_id, str(sender))
        if sender == self.me.user_id:
            self.state.note_own(event_id)
            return None
        if self.state.was_delivered(event_id) or room_id not in self.rooms:
            return None
        if isinstance(event, MegolmEvent):
            self.pending.setdefault(event_id, (room_id, source, time.monotonic()))
            return None
        built = await self._build(
            room_id, source, encrypted=bool(getattr(event, "decrypted", False))
        )
        return self._chain_quieted(room_id, str(sender), built)

    def _is_bot(self, user_id: str) -> bool:
        bots = self.settings.bot_users
        return user_id == self.me.user_id or bool(bots and bots.fullmatch(user_id))

    def _count_chain(self, room_id: str, sender: str) -> None:
        self.bot_chain[room_id] = self.bot_chain.get(room_id, 0) + 1 if self._is_bot(sender) else 0

    def _chain_quieted(
        self, room_id: str, sender: str, message: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Past the bot-to-bot limit a bot's message no longer wakes us; a person resets it."""
        limit = self.settings.bot_chain_limit
        if message is None or not limit or not self._is_bot(sender):
            return message
        if self.bot_chain.get(room_id, 0) <= limit:
            return message
        return quieted(message)

    async def _retry_pending(self) -> list[dict[str, Any]]:
        client = self.client
        assert client is not None  # noqa: S101
        built: list[dict[str, Any]] = []
        for event_id, (room_id, raw, first_seen) in list(self.pending.items()):
            result = _decrypt_with(client, room_id, raw)
            if result.error is None:
                del self.pending[event_id]
                fresh = await self._build(room_id, result.event, encrypted=True)
                message = self._chain_quieted(room_id, str(raw.get("sender")), fresh)
            elif time.monotonic() - first_seen > UNDECRYPTABLE_GRACE_SECONDS:
                del self.pending[event_id]
                message = self._undecryptable(room_id, raw, result.error)
            else:
                continue
            if message is not None:
                built.append(message)
        return built

    def _undecryptable(
        self, room_id: str, raw: dict[str, Any], error: str
    ) -> dict[str, Any] | None:
        room = self.rooms.get(room_id)
        if room is None:
            return None
        sender = str(raw.get("sender"))
        incoming = Incoming(
            event_id=str(raw["event_id"]),
            sender=sender,
            sender_name=self._name(room_id, sender),
            timestamp_ms=raw.get("origin_server_ts"),
            msgtype=None,
            body="",
            content={},
            encrypted=True,
            undecryptable=error,
        )
        return build_message(
            room,
            incoming,
            self.me,
            bot_users=self.settings.bot_users,
            raw_content=self.settings.raw_content,
        )

    def _name(self, room_id: str, user_id: str) -> str:
        room = self.client.rooms.get(room_id) if self.client else None
        name = room.user_name(user_id) if room is not None else None
        return name or user_id

    async def _build(
        self, room_id: str, raw: dict[str, Any], *, encrypted: bool
    ) -> dict[str, Any] | None:
        room = self.rooms[room_id]
        event_id = raw["event_id"]
        sender = str(raw.get("sender"))
        if sender == self.me.user_id:
            return None
        content = as_dict(raw.get("content"))
        relation = as_dict(content.get("m.relates_to"))
        event_type = raw.get("type")
        name = self._name(room_id, sender)
        ts = raw.get("origin_server_ts") if isinstance(raw.get("origin_server_ts"), int) else None
        if event_type == "m.reaction":
            target = relation.get("event_id")
            if relation.get("rel_type") != "m.annotation" or not self.state.is_own(target):
                return None
            self.state.note_delivered(event_id)
            return build_notice(
                room, event_id=event_id, sender=sender, sender_name=name, timestamp_ms=ts,
                kind="reaction", target_id=str(target), key=str(relation.get("key", "")),
                bot_users=self.settings.bot_users,
            )  # fmt: skip
        if event_type == "m.room.redaction":
            target = raw.get("redacts") or content.get("redacts")
            if not isinstance(target, str) or not self.state.was_delivered(target):
                return None
            self.state.note_delivered(event_id)
            return build_notice(
                room, event_id=event_id, sender=sender, sender_name=name, timestamp_ms=ts,
                kind="deletion", target_id=target, bot_users=self.settings.bot_users,
            )  # fmt: skip
        if event_type != "m.room.message" or "body" not in content:
            return None
        edit_of = None
        if relation.get("rel_type") == "m.replace":
            new_content = content.get("m.new_content")
            if not isinstance(new_content, dict):
                return None
            edit_of = relation.get("event_id")
            content = {**new_content, "m.mentions": content.get("m.mentions", {})}
        thread_id = relation.get("event_id") if relation.get("rel_type") == "m.thread" else None
        reply_to = (relation.get("m.in_reply_to") or {}).get("event_id")
        if thread_id and relation.get("is_falling_back"):
            reply_to = None  # A plain thread message, not a reply inside the thread.
        reply = await self._reply_target(room_id, reply_to) if isinstance(reply_to, str) else None
        msgtype = content.get("msgtype") if isinstance(content.get("msgtype"), str) else None
        attachment = (
            await self._attachment(room_id, event_id, content, msgtype)
            if msgtype in MEDIA_MSGTYPES and not edit_of
            else None
        )
        incoming = Incoming(
            event_id=event_id,
            sender=sender,
            sender_name=name,
            timestamp_ms=ts,
            msgtype=msgtype,
            body=str(content.get("body") or ""),
            content=content,
            thread_id=thread_id if isinstance(thread_id, str) else None,
            reply=reply,
            edit_of=edit_of if isinstance(edit_of, str) else None,
            attachment=attachment,
            encrypted=encrypted,
        )
        self.last_incoming[room_id] = (event_id, incoming.thread_id, time.time())
        self.state.note_delivered(event_id)
        return build_message(
            room,
            incoming,
            self.me,
            bot_users=self.settings.bot_users,
            raw_content=self.settings.raw_content,
        )

    async def _reply_target(self, room_id: str, event_id: str) -> ReplyTarget:
        try:
            room = quote_matrix_id(room_id, sigil="!", label="room ID")
            event = quote_matrix_id(event_id, sigil="$", label="event ID")
            raw = await self.http.json("GET", f"/_matrix/client/v3/rooms/{room}/event/{event}")
            if raw.get("type") == "m.room.encrypted" and self.client is not None:
                decrypted = _decrypt_with(self.client, room_id, raw)
                raw = decrypted.event if decrypted.error is None else raw
        except (RuntimeError, ValueError):
            return ReplyTarget(event_id=event_id)
        sender = raw.get("sender") if isinstance(raw.get("sender"), str) else None
        content = as_dict(raw.get("content"))
        return ReplyTarget(
            event_id=event_id,
            sender=sender,
            sender_name=self._name(room_id, sender) if sender else None,
            snippet=snippet(content.get("body") if isinstance(content.get("body"), str) else None),
        )

    async def _attachment(
        self, room_id: str, event_id: str, content: dict[str, Any], msgtype: str | None
    ) -> Attachment:
        kind = MEDIA_MSGTYPES.get(msgtype or "", "file")
        info = as_dict(content.get("info"))
        mimetype = info.get("mimetype") if isinstance(info.get("mimetype"), str) else None
        size = info.get("size") if isinstance(info.get("size"), int) else None
        filename = str(content.get("filename") or content.get("body") or "attachment")
        voice = "org.matrix.msc3245.voice" in content
        encrypted_file = content.get("file") if isinstance(content.get("file"), dict) else None
        url = content.get("url") or (encrypted_file or {}).get("url")
        base = Attachment(kind=kind, filename=filename, mimetype=mimetype, size=size, voice=voice)
        cap = self.settings.attachment_max_bytes
        if self.settings.attachment_dir is None:
            return _replace(base, note="no attachment directory is configured")
        if not isinstance(url, str):
            return _replace(base, note="the event has no media URL")
        if size is not None and size > cap:
            return _replace(base, note=f"larger than the {cap} byte limit")
        try:
            data, served_type = await self.media.download_bytes(
                url,
                attachment=EventAttachment(url=url, mimetype=mimetype, encryption=encrypted_file),
                max_bytes=cap,
            )
        except (RuntimeError, ValueError) as exc:
            return _replace(base, note=str(exc))
        mimetype = mimetype or served_type
        path = save_attachment(
            self.settings.attachment_dir, room_id, event_id, filename, mimetype, data
        )
        image_b64 = (
            base64.b64encode(data).decode("ascii")
            if kind == "image"
            and mimetype in INLINE_IMAGE_TYPES
            and len(data) <= self.settings.inline_image_max_bytes
            else None
        )
        transcript = None
        if kind == "audio" and self.settings.transcribe_url:
            transcript = await transcribe.transcribe(self.settings, path, mimetype)
        return Attachment(
            kind=kind, filename=filename, mimetype=mimetype, size=len(data), path=str(path),
            voice=voice, image_base64=image_b64, transcript=transcript,
        )  # fmt: skip

    # -- delivery ---------------------------------------------------------------------------

    async def _deliver(self, messages: list[dict[str, Any]]) -> None:
        if not self.grant.allows(INCOMING):
            _LOGGER.warning("channels.incoming not granted: %d message(s) dropped", len(messages))
            return
        for message in messages:
            if message["channelId"] not in self.registered and self.grant.allows(REGISTER):
                room = self.rooms.get(message["metadata"]["roomId"])
                if room is not None:
                    await self.connection.request("channels/changed", {"added": [descriptor(room)]})
                    self.registered.add(message["channelId"])
        for attempt in range(1, DELIVERY_ATTEMPTS + 1):
            try:
                result = await self.connection.request("channels/incoming", {"messages": messages})
                break
            except Exception as exc:  # noqa: BLE001 - Retried, then given up loudly.
                if attempt == DELIVERY_ATTEMPTS:
                    _LOGGER.error("channels/incoming failed %d times, dropped: %s", attempt, exc)  # noqa: TRY400
                    return
                await asyncio.sleep(2 * attempt)
        for item in (result or {}).get("results", []):
            if item.get("accepted") is not True:
                _LOGGER.warning(
                    "host did not accept %s: %s", item.get("messageId"), item.get("reason")
                )
        _LOGGER.info("delivered %d message(s)", len(messages))


def _replace(attachment: Attachment, *, note: str) -> Attachment:
    return Attachment(
        kind=attachment.kind, filename=attachment.filename, mimetype=attachment.mimetype,
        size=attachment.size, voice=attachment.voice, note=note,
    )  # fmt: skip
