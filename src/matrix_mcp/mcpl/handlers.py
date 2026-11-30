"""Host -> server channel methods: publish, typing, list, open, close."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from matrix_mcp.matrix_events import MatrixEvents
from matrix_mcp.matrix_formatting import build_text_message_content
from matrix_mcp.matrix_http import quote_matrix_id
from matrix_mcp.mcpl.incoming import descriptor, room_id_of
from matrix_mcp.mcpl.policy import LIFECYCLE, PUBLISH, REGISTER, TYPING

if TYPE_CHECKING:
    from matrix_mcp.mcpl.listener import MatrixListener
    from matrix_mcp.mcpl.policy import Grant
    from matrix_mcp.mcpl.protocol import McplConnection

_LOGGER = logging.getLogger(__name__)
TYPING_TIMEOUT_MS = 20_000
TYPING_REFRESH_SECONDS = 10.0
# A reply goes into the thread of the message that woke us only while that is recent.
THREAD_FOLLOW_SECONDS = 6 * 3600


class ChannelHandlers:
    def __init__(self, listener: MatrixListener, grant: Grant) -> None:
        self.listener = listener
        self.grant = grant
        self.events = MatrixEvents(listener.http, crypto=listener.crypto)
        self._typing_sent: dict[str, float] = {}

    def install(self, connection: McplConnection) -> None:
        connection.handle("channels/publish", self.publish)
        connection.handle("channels/typing", self.typing)
        connection.handle("channels/list", self.list)
        connection.handle("channels/open", self.open)
        connection.handle("channels/close", self.close)

    def _room(self, params: dict[str, Any]) -> str:
        channel = params.get("channelId")
        if not isinstance(channel, str):
            msg = "channelId is required"
            raise ValueError(msg)  # noqa: TRY004 - JSON-RPC error to the host.
        room_id = room_id_of(channel)
        if room_id not in self.listener.rooms:
            msg = f"{channel} is not a joined Matrix room"
            raise ValueError(msg)
        return room_id

    async def publish(self, params: dict[str, Any], _is_request: bool) -> dict[str, Any]:  # noqa: FBT001
        if not self.grant.allows(PUBLISH):
            msg = "channels.publish is not granted"
            raise PermissionError(msg)
        room_id = self._room(params)
        blocks = params.get("content") or []
        text = "\n".join(
            str(b.get("text", ""))
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
        if any(isinstance(b, dict) and b.get("type") != "text" for b in blocks):
            _LOGGER.warning("channels/publish: non-text blocks are not sent")
        if not text:
            msg = "channels/publish has no text to send"
            raise ValueError(msg)
        relates_to = None
        last = self.listener.last_incoming.get(room_id)
        if last is not None and last[1] and time.time() - last[2] < THREAD_FOLLOW_SECONDS:
            relates_to = {
                "rel_type": "m.thread",
                "event_id": last[1],
                "is_falling_back": True,
                "m.in_reply_to": {"event_id": last[0]},
            }
        content = build_text_message_content(text, relates_to=relates_to)
        event_id = await self.events.send(room_id, "m.room.message", content)
        self.listener.state.note_own(event_id)
        await self._stop_typing(room_id)
        if last is not None:
            await self._receipt(room_id, last[0])
        return {"delivered": True, "messageId": event_id}

    async def typing(self, params: dict[str, Any], _is_request: bool) -> None:  # noqa: FBT001
        if not self.grant.allows(TYPING):
            return
        try:
            room_id = self._room(params)
        except ValueError:
            return
        if params.get("op") == "stop":
            await self._stop_typing(room_id)
            return
        now = time.monotonic()
        if now - self._typing_sent.get(room_id, 0.0) < TYPING_REFRESH_SECONDS:
            return
        self._typing_sent[room_id] = now
        await self._put_typing(room_id, {"typing": True, "timeout": TYPING_TIMEOUT_MS})

    async def _stop_typing(self, room_id: str) -> None:
        if self._typing_sent.pop(room_id, None) is not None:
            await self._put_typing(room_id, {"typing": False})

    async def _put_typing(self, room_id: str, body: dict[str, object]) -> None:
        room = quote_matrix_id(room_id, sigil="!", label="room ID")
        user = quote_matrix_id(self.listener.me.user_id, sigil="@", label="user ID")
        try:
            await self.listener.http.json(
                "PUT", f"/_matrix/client/v3/rooms/{room}/typing/{user}", body=body
            )
        except RuntimeError as exc:  # Best effort: typing never breaks a reply.
            _LOGGER.info("typing update failed: %s", exc)

    async def _receipt(self, room_id: str, event_id: str) -> None:
        room = quote_matrix_id(room_id, sigil="!", label="room ID")
        event = quote_matrix_id(event_id, sigil="$", label="event ID")
        try:
            await self.listener.http.json(
                "POST", f"/_matrix/client/v3/rooms/{room}/receipt/m.read/{event}", body={}
            )
        except RuntimeError as exc:
            _LOGGER.info("read receipt failed: %s", exc)

    async def list(self, _params: dict[str, Any], _is_request: bool) -> dict[str, Any]:  # noqa: FBT001
        if not self.grant.allows(REGISTER):
            msg = "channels.register is not granted"
            raise PermissionError(msg)
        return {"channels": self.listener.descriptors()}

    async def open(self, params: dict[str, Any], _is_request: bool) -> dict[str, Any]:  # noqa: FBT001
        if not self.grant.allows(LIFECYCLE):
            msg = "channels.lifecycle is not granted"
            raise PermissionError(msg)
        room_id = self._room(params)
        return {"channel": descriptor(self.listener.rooms[room_id])}

    async def close(self, _params: dict[str, Any], _is_request: bool) -> dict[str, Any]:  # noqa: FBT001
        return {"closed": True}
