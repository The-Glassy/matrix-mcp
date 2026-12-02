"""Matrix events -> MCPL channel descriptors and `channels/incoming` messages (no I/O here).

Tags follow the chat:* vocabulary the other chat servers use, so the host's wake rules can
treat Matrix like Telegram or Discord: every message is chat:addressed (a DM, a mention or a
reply to us) or chat:ambient; chat:dm/chat:private mark direct rooms. Edits, deletions and
reactions carry chat:edited, chat:deleted and chat:reaction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

CHANNEL_PREFIX = "matrix:"
SNIPPET_MAX = 200
_FALLBACK_LINE = re.compile(r"^> ?")


@dataclass(frozen=True)
class RoomInfo:
    room_id: str
    name: str | None = None
    is_direct: bool = False
    encrypted: bool = False
    member_count: int = 0
    partner_name: str | None = None

    @property
    def label(self) -> str:
        if self.name:
            return self.name
        if self.is_direct and self.partner_name:
            return self.partner_name
        return self.room_id


@dataclass(frozen=True)
class Me:
    user_id: str
    display_name: str | None = None

    @property
    def localpart(self) -> str:
        return self.user_id[1:].split(":", 1)[0]


@dataclass(frozen=True)
class ReplyTarget:
    event_id: str
    sender: str | None = None
    sender_name: str | None = None
    snippet: str | None = None


@dataclass(frozen=True)
class Attachment:
    kind: str  # image | audio | video | file
    filename: str
    mimetype: str | None = None
    size: int | None = None
    path: str | None = None
    note: str | None = None  # why it was not saved
    voice: bool = False
    image_base64: str | None = None
    transcript: str | None = None


@dataclass(frozen=True)
class Incoming:
    """A readable room message (after decryption) as the listener sees it."""

    event_id: str
    sender: str
    sender_name: str
    timestamp_ms: int | None
    msgtype: str | None
    body: str
    content: dict[str, Any] = field(repr=False)
    thread_id: str | None = None
    reply: ReplyTarget | None = None
    edit_of: str | None = None
    attachment: Attachment | None = None
    encrypted: bool = False
    undecryptable: str | None = None


def as_dict(value: object) -> dict[str, Any]:
    """A JSON object from an event, or an empty one for anything else."""
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def channel_id(room_id: str) -> str:
    return f"{CHANNEL_PREFIX}{room_id}"


def room_id_of(channel: str) -> str:
    if not channel.startswith(f"{CHANNEL_PREFIX}!"):
        msg = f"not a Matrix channel id: {channel!r}"
        raise ValueError(msg)
    return channel[len(CHANNEL_PREFIX) :]


def descriptor(room: RoomInfo) -> dict[str, Any]:
    kind = "dm" if room.is_direct else "room"
    return {
        "id": channel_id(room.room_id),
        "type": "matrix",
        "label": room.label,
        "direction": "bidirectional",
        "address": {"roomId": room.room_id},
        "metadata": {"kind": kind, "isDirect": room.is_direct, "encrypted": room.encrypted},
    }


def strip_reply_fallback(body: str) -> str:
    """Drop the quoted '> <@user> text' block older clients put before a reply."""
    lines = body.split("\n")
    if not lines or not lines[0].startswith(">"):
        return body
    index = 0
    while index < len(lines) and lines[index].startswith(">"):
        index += 1
    if index < len(lines) and lines[index] == "":
        index += 1
    return "\n".join(lines[index:])


def mentions_me(content: dict[str, Any], body: str, me: Me) -> bool:
    mentions = content.get("m.mentions")
    if isinstance(mentions, dict):
        user_ids = mentions.get("user_ids")
        return isinstance(user_ids, list) and me.user_id in user_ids
    # Clients without intentional mentions: the ID, localpart or display name in the text.
    text = body.casefold()
    names = [me.user_id, me.localpart, me.display_name or ""]
    return any(
        name and re.search(rf"(?<![\w@]){re.escape(name.casefold())}(?!\w)", text) for name in names
    )


def _header_name(name: str) -> str:
    return name.replace("[", "(").replace("]", ")").replace("\n", " ")


def snippet(text: str | None) -> str | None:
    if not text:
        return None
    flat = " ".join(strip_reply_fallback(text).split())
    return flat[:SNIPPET_MAX] + ("…" if len(flat) > SNIPPET_MAX else "")


def _iso(timestamp_ms: int | None) -> str:
    moment = (
        datetime.fromtimestamp(timestamp_ms / 1000, UTC)
        if timestamp_ms is not None
        else datetime.now(UTC)
    )
    return moment.isoformat()


def _speaker(room: RoomInfo, sender: str, name: str) -> str:
    who = _header_name(name) if name == sender else f"{_header_name(name)} ({sender})"
    if room.is_direct and room.member_count <= 2:  # noqa: PLR2004 - Two people: no room label.
        return who
    return f"[{_header_name(room.label)}] {who}"


def _attachment_text(attachment: Attachment) -> str:
    size = f", {attachment.size} bytes" if attachment.size is not None else ""
    kind = "voice message" if attachment.voice else attachment.kind
    line = f"[{kind}: {attachment.filename} ({attachment.mimetype or 'unknown type'}{size})"
    line += (
        f" saved to {attachment.path}]" if attachment.path else f" not saved: {attachment.note}]"
    )
    if attachment.transcript:
        line += f'\n[transcript: "{attachment.transcript}"]'
    return line


def _base(room: RoomInfo, event_id: str, sender: str, name: str, ts: int | None) -> dict[str, Any]:
    return {
        "channelId": channel_id(room.room_id),
        "messageId": event_id,
        "author": {"id": sender, "name": name},
        "timestamp": _iso(ts),
    }


def _sender_tag(sender: str, bot_users: re.Pattern[str] | None) -> str:
    return "chat:from-bot" if bot_users and bot_users.fullmatch(sender) else "chat:from-human"


def _message_text(room: RoomInfo, message: Incoming, body: str) -> str:
    header = _speaker(room, message.sender, message.sender_name)
    header += f" [message_id {message.event_id}]"
    if message.thread_id:
        header += f" [thread {message.thread_id}]"
    if message.edit_of:
        header += f" [edit of message_id {message.edit_of}]"
    lines: list[str] = []
    if message.reply is not None:
        target = message.reply.sender_name or message.reply.sender or "a message"
        line = f"↳ in reply to {_header_name(target)} [message_id {message.reply.event_id}]"
        if message.reply.snippet:
            line += f': "{message.reply.snippet}"'
        lines.append(line)
    if message.undecryptable:
        text = f"[encrypted message this device cannot read: {message.undecryptable}]"
    elif message.attachment is not None:
        text = _attachment_text(message.attachment)
        if body and body != message.attachment.filename:
            text = f"{body}\n{text}"  # the caption
    else:
        text = f"* {body}" if message.msgtype == "m.emote" else body
    lines.append(f"{header}: {text}")
    return "\n".join(lines)


def _message_tags(
    room: RoomInfo,
    message: Incoming,
    *,
    mentioned: bool,
    reply_to_me: bool,
    bot_users: re.Pattern[str] | None,
) -> list[str]:
    tags: list[str] = []
    if mentioned:
        tags.append("chat:mention")
    if reply_to_me:
        tags.append("chat:reply")
    if room.is_direct:
        tags += ["chat:dm", "chat:private"]
    tags.append("chat:addressed" if room.is_direct or mentioned or reply_to_me else "chat:ambient")
    tags.append(_sender_tag(message.sender, bot_users))
    if message.thread_id:
        tags.append("chat:thread")
    if message.edit_of:
        tags.append("chat:edited")
    if message.attachment is not None:
        kind = message.attachment.kind
        tags.append(
            {"image": "chat:has-image", "audio": "chat:has-audio"}.get(kind, "chat:has-file")
        )
    if message.encrypted:
        tags.append("matrix:encrypted")
    if message.undecryptable:
        tags.append("matrix:undecryptable")
    return tags


def build_message(
    room: RoomInfo,
    message: Incoming,
    me: Me,
    *,
    bot_users: re.Pattern[str] | None = None,
    raw_content: bool = False,
) -> dict[str, Any]:
    """One `channels/incoming` message for a room message, edit or undecryptable event.

    With `raw_content` the metadata also carries the message's own text (`body`, without a reply
    fallback), its HTML (`formattedBody`), its intentional mentions (`mentionedUserIds`; absent
    when the client sent no `m.mentions`), its `msgtype` and the server's `timestampMs`.
    """
    body = strip_reply_fallback(message.body) if message.reply else message.body
    mentioned = not message.undecryptable and mentions_me(message.content, body, me)
    reply_to_me = message.reply is not None and message.reply.sender == me.user_id
    content: list[dict[str, Any]] = [{"type": "text", "text": _message_text(room, message, body)}]
    attachment = message.attachment
    if attachment is not None and attachment.image_base64:
        mime = attachment.mimetype or "image/jpeg"
        content.append({"type": "image", "data": attachment.image_base64, "mimeType": mime})
    metadata: dict[str, Any] = {
        "roomId": room.room_id,
        "senderId": message.sender,
        "isPrivate": room.is_direct,
        "isMention": mentioned,
        "isReply": message.reply is not None,
        "isReplyToBot": reply_to_me,
        "encrypted": message.encrypted,
    }
    optional = {
        "replyToMessageId": message.reply.event_id if message.reply else None,
        "threadId": message.thread_id,
        "editOf": message.edit_of,
        "attachmentPath": attachment.path if attachment else None,
    }
    metadata.update({k: v for k, v in optional.items() if v})
    if raw_content:
        metadata.update(_raw(message, body))
    result = _base(
        room, message.event_id, message.sender, message.sender_name, message.timestamp_ms
    )
    tags = _message_tags(
        room, message, mentioned=mentioned, reply_to_me=reply_to_me, bot_users=bot_users
    )
    result.update({"content": content, "tags": tags, "metadata": metadata})
    if message.thread_id:
        result["threadId"] = message.thread_id
    return result


def _raw(message: Incoming, body: str) -> dict[str, Any]:
    content = message.content
    raw: dict[str, Any] = {"body": body, "timestampMs": message.timestamp_ms}
    if message.msgtype:
        raw["msgtype"] = message.msgtype
    if content.get("format") == "org.matrix.custom.html" and isinstance(
        content.get("formatted_body"), str
    ):
        raw["formattedBody"] = content["formatted_body"]
    mentions = content.get("m.mentions")
    if isinstance(mentions, dict):
        user_ids = mentions.get("user_ids")
        raw["mentionedUserIds"] = (
            [u for u in user_ids if isinstance(u, str)] if isinstance(user_ids, list) else []
        )
    return raw


ADDRESS_TAGS = frozenset({"chat:addressed", "chat:mention", "chat:reply"})


def quieted(message: dict[str, Any]) -> dict[str, Any]:
    """The same message, delivered as context only: the bot-to-bot chain limit was reached."""
    tags = [t for t in message.get("tags", []) if t not in ADDRESS_TAGS and t != "chat:ambient"]
    metadata = {**message.get("metadata", {}), "isMention": False, "botChainPaused": True}
    return {
        **message,
        "tags": [*tags, "chat:ambient", "chat:bot-chain-paused"],
        "metadata": metadata,
    }


def build_notice(
    room: RoomInfo,
    *,
    event_id: str,
    sender: str,
    sender_name: str,
    timestamp_ms: int | None,
    kind: str,
    target_id: str,
    key: str | None = None,
    bot_users: re.Pattern[str] | None = None,
) -> dict[str, Any]:
    """A reaction to one of our messages, or the deletion of a message we delivered."""
    who = _speaker(room, sender, sender_name)
    if kind == "reaction":
        text = f"{who} reacted {key} to message_id {target_id}"
        tag = "chat:reaction"
    else:
        text = f"{who} deleted message_id {target_id}"
        tag = "chat:deleted"
    result = _base(room, event_id, sender, sender_name, timestamp_ms)
    result.update(
        {
            "content": [{"type": "text", "text": text}],
            # No address tag: reactions and deletions only wake on a rule that names them.
            "tags": [tag, _sender_tag(sender, bot_users)],
            "metadata": {
                "roomId": room.room_id,
                "senderId": sender,
                "isPrivate": room.is_direct,
                "targetMessageId": target_id,
            },
        }
    )
    return result
