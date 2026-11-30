"""MCPL against a real homeserver: the server process, a host double on its stdio, and a
second end-to-end-encrypted client standing in for the person's chat app.

Opt in like tests/test_e2ee_live.py:

    MATRIX_MCP_LIVE_HOMESERVER=http://127.0.0.1:8008 \
    MATRIX_MCP_LIVE_REGISTRATION_TOKEN=... uv run pytest tests/test_mcpl_live.py
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx
import pytest
from nio import AsyncClient, SyncResponse, UploadResponse

from tests.test_e2ee_live import HOMESERVER, REGISTRATION_TOKEN, other_client, register

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = pytest.mark.skipif(
    not HOMESERVER or not REGISTRATION_TOKEN,
    reason="set MATRIX_MCP_LIVE_HOMESERVER and MATRIX_MCP_LIVE_REGISTRATION_TOKEN",
)

GRANT = [
    "tools",
    "channels.register",
    "channels.publish",
    "channels.incoming",
    "channels.lifecycle",
    "channels.typing",
]
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="
)
VOICE = b"OggS fake voice bytes"
TRANSCRIPT = "hello from the voice note"


class Host:
    """A minimal MCPL host: drives the handshake and answers the server's requests."""

    def __init__(self, env: dict[str, str], stderr_path: Path) -> None:
        self.env = env
        self.stderr_path = stderr_path
        self.proc: asyncio.subprocess.Process | None = None
        self.requests: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []
        self._responses: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next = 0
        self._reader: asyncio.Task[None] | None = None
        self.changed = asyncio.Event()

    async def start(self) -> None:
        stderr = self.stderr_path.open("ab")
        self.proc = await asyncio.create_subprocess_exec(
            str(Path(sys.executable).with_name("matrix-mcp")),
            "serve",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr,
            env=self.env,
            limit=64 * 1024 * 1024,
        )
        stderr.close()
        self._reader = asyncio.create_task(self._read())
        init = await self.call(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {"experimental": {"mcpl": {"version": "0.5"}}},
                "clientInfo": {"name": "host-double", "version": "0"},
            },
        )
        assert init["result"]["capabilities"]["experimental"]["mcpl"]["version"] == "0.5"
        await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        receipt = await self.call(
            "featureSets/update",
            {"effectiveCapabilities": GRANT, "enabled": ["matrix.messaging"]},
        )
        assert receipt["result"]["accepted"] is True

    async def send(self, frame: dict[str, Any]) -> None:
        assert self.proc is not None
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(frame) + "\n").encode())
        await self.proc.stdin.drain()

    async def call(
        self, method: str, params: dict[str, Any], timeout: float = 60
    ) -> dict[str, Any]:
        self._next += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._responses[self._next] = future
        await self.send({"jsonrpc": "2.0", "id": self._next, "method": method, "params": params})
        return await asyncio.wait_for(future, timeout)

    async def _read(self) -> None:
        assert self.proc is not None
        assert self.proc.stdout is not None
        while line := await self.proc.stdout.readline():
            frame = json.loads(line)
            if "method" not in frame:
                future = self._responses.pop(frame.get("id"), None)
                if future is not None and not future.done():
                    future.set_result(frame)
                continue
            if "id" not in frame:
                self.notifications.append(frame)
                continue
            self.requests.append(frame)
            self.changed.set()
            await self.send({"jsonrpc": "2.0", "id": frame["id"], "result": _answer(frame)})

    async def wait_request(
        self, predicate: Callable[[dict[str, Any]], bool], timeout: float = 60
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        seen = 0
        while True:
            for frame in self.requests[seen:]:
                if predicate(frame):
                    return frame
            seen = len(self.requests)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                msg = f"no matching request; got {[f['method'] for f in self.requests]}"
                raise AssertionError(msg)
            self.changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), remaining)

    def incoming(self) -> list[dict[str, Any]]:
        return [
            message
            for frame in self.requests
            if frame["method"] == "channels/incoming"
            for message in frame["params"]["messages"]
        ]

    async def wait_incoming(self, needle: str, timeout: float = 60) -> dict[str, Any]:
        def has(frame: dict[str, Any]) -> bool:
            return frame["method"] == "channels/incoming" and any(
                needle in _text(m) for m in frame["params"]["messages"]
            )

        frame = await self.wait_request(has, timeout)
        return next(m for m in frame["params"]["messages"] if needle in _text(m))

    async def stop(self) -> float:
        """Close stdin like a host shutting down; return how long the server took to exit."""
        assert self.proc is not None
        assert self.proc.stdin is not None
        started = time.monotonic()
        self.proc.stdin.close()
        await asyncio.wait_for(self.proc.wait(), 20)
        if self._reader is not None:
            await self._reader
        return time.monotonic() - started


def _answer(frame: dict[str, Any]) -> dict[str, Any]:
    method, params = frame["method"], frame["params"]
    if method == "channels/register":
        ids = [c["id"] for c in params["channels"]]
        return {"registered": ids, "results": [{"id": i, "accepted": True} for i in ids]}
    if method == "channels/incoming":
        return {
            "results": [{"messageId": m["messageId"], "accepted": True} for m in params["messages"]]
        }
    return {}


def _text(message: dict[str, Any]) -> str:
    return "\n".join(b.get("text", "") for b in message["content"] if b.get("type") == "text")


class _Transcriber(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        self.rfile.read(length)
        body = json.dumps({"text": TRANSCRIPT}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002, ARG002 - Silenced.
        return


@pytest.fixture
def transcriber() -> Iterator[str]:
    server = HTTPServer(("127.0.0.1", 0), _Transcriber)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    server.shutdown()


async def sync_until(
    client: AsyncClient, room_id: str, predicate: Callable[[Any], bool], timeout: float = 30
) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = await client.sync(timeout=2000)
        assert isinstance(response, SyncResponse)
        room = response.rooms.join.get(room_id)
        for event in room.timeline.events if room else []:
            if predicate(event):
                return event
    msg = "event not seen"
    raise AssertionError(msg)


async def send(app: AsyncClient, room_id: str, content: dict[str, Any]) -> str:
    response = await app.room_send(
        room_id, "m.room.message", content, ignore_unverified_devices=True
    )
    return str(response.event_id)


async def test_encrypted_dm_round_trip(tmp_path: Path, transcriber: str) -> None:
    suffix = uuid4().hex[:8]
    person = await register(f"alice{suffix}")
    bot = await register(f"agent{suffix}")
    stranger = await register(f"stranger{suffix}")
    config = tmp_path / "secrets" / "config.json"
    config.parent.mkdir()
    config.write_text(
        json.dumps(
            {
                "homeserver": HOMESERVER,
                "user_id": bot["user_id"],
                "device_id": bot["device_id"],
                "access_token": bot["access_token"],
            }
        )
    )
    workspace = tmp_path / "workspace" / "matrix"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "MATRIX_MCP_CONFIG": str(config),
        "MATRIX_MCP_DATA_DIR": str(tmp_path / "data"),
        "MATRIX_MCPL_INVITE_FROM": person["user_id"],
        "MATRIX_MCPL_ATTACHMENT_DIR": str(workspace),
        "MATRIX_MCPL_TRANSCRIBE_URL": transcriber,
        "MATRIX_MCPL_TRANSCRIBE_MODEL": "test-model",
    }
    stderr_log = tmp_path / "server.log"
    host = Host(env, stderr_log)
    await host.start()
    register_frame = await host.wait_request(lambda f: f["method"] == "channels/register")
    assert register_frame["params"]["channels"] == []

    app = await other_client(person, tmp_path / "app")
    outsider = AsyncClient(HOMESERVER, stranger["user_id"])
    outsider.restore_login(stranger["user_id"], stranger["device_id"], stranger["access_token"])
    try:
        # An invitation from anyone else is logged and left alone.
        stray = await outsider.room_create(invite=[bot["user_id"]])
        # The person's encrypted direct chat is joined and registered.
        created = await app.room_create(
            invite=[bot["user_id"]],
            is_direct=True,
            initial_state=[
                {
                    "type": "m.room.encryption",
                    "state_key": "",
                    "content": {"algorithm": "m.megolm.v1.aes-sha2"},
                }
            ],
        )
        room_id = created.room_id
        changed = await host.wait_request(
            lambda f: f["method"] == "channels/changed" and "added" in f["params"]
        )
        [added] = changed["params"]["added"]
        assert added["id"] == f"matrix:{room_id}"
        assert added["metadata"] == {"kind": "dm", "isDirect": True, "encrypted": True}
        log = stderr_log.read_text()
        assert f"ignoring invitation to {stray.room_id}" in log
        joined = await app.joined_members(room_id)
        assert bot["user_id"] in [m.user_id for m in joined.members]

        # Encrypted message in -> one channels/incoming with the decrypted text.
        await app.sync(timeout=0, full_state=True)
        hello_id = await send(app, room_id, {"msgtype": "m.text", "body": "Hello there"})
        hello = await host.wait_incoming("Hello there")
        assert hello["channelId"] == f"matrix:{room_id}"
        assert hello["messageId"] == hello_id
        assert hello["author"]["id"] == person["user_id"]
        for tag in (
            "chat:dm",
            "chat:private",
            "chat:addressed",
            "chat:from-human",
            "matrix:encrypted",
        ):
            assert tag in hello["tags"]
        assert f"[message_id {hello_id}]: Hello there" in _text(hello)

        # Publish -> an encrypted Markdown message the chat app can read.
        published = await host.call(
            "channels/publish",
            {"channelId": f"matrix:{room_id}", "conversationId": "c", "content": [
                {"type": "text", "text": "**Hi** back"}]},
        )  # fmt: skip
        reply_id = published["result"]["messageId"]
        assert published["result"]["delivered"] is True
        seen = await sync_until(app, room_id, lambda e: e.event_id == reply_id)
        assert getattr(seen, "decrypted", False)
        assert seen.source["content"]["body"] == "**Hi** back"
        assert "<strong>Hi</strong>" in seen.source["content"]["formatted_body"]

        # Typing from the host shows in the chat app.
        await host.send({"jsonrpc": "2.0", "method": "channels/typing",
                         "params": {"channelId": f"matrix:{room_id}", "op": "start"}})  # fmt: skip
        deadline = time.monotonic() + 20
        typing_seen = False
        while not typing_seen and time.monotonic() < deadline:
            response = await app.sync(timeout=2000)
            assert isinstance(response, SyncResponse)
            joined_room = response.rooms.join.get(room_id)
            typing_seen = any(
                bot["user_id"] in getattr(event, "users", [])
                for event in (joined_room.ephemeral if joined_room else [])
            )
        assert typing_seen

        # A reply, a reaction, an edit, a thread message and an image.
        await send(app, room_id, {"msgtype": "m.text", "body": "answering you",
            "m.relates_to": {"m.in_reply_to": {"event_id": reply_id}}})  # fmt: skip
        reply = await host.wait_incoming("answering you")
        assert "chat:reply" in reply["tags"]
        assert reply["metadata"]["replyToMessageId"] == reply_id
        assert "↳ in reply to" in _text(reply)
        assert "**Hi** back" in _text(reply)

        await app.room_send(room_id, "m.reaction", {"m.relates_to": {
            "rel_type": "m.annotation", "event_id": reply_id, "key": "👍"}},
            ignore_unverified_devices=True)  # fmt: skip
        reaction = await host.wait_incoming("reacted 👍")
        assert reaction["tags"][0] == "chat:reaction"
        assert "chat:addressed" not in reaction["tags"]

        await send(app, room_id, {"msgtype": "m.text", "body": "* Hello there, edited",
            "m.new_content": {"msgtype": "m.text", "body": "Hello there, edited"},
            "m.relates_to": {"rel_type": "m.replace", "event_id": hello_id}})  # fmt: skip
        edit = await host.wait_incoming("Hello there, edited")
        assert "chat:edited" in edit["tags"]
        assert edit["metadata"]["editOf"] == hello_id

        await send(app, room_id, {"msgtype": "m.text", "body": "in the thread",
            "m.relates_to": {"rel_type": "m.thread", "event_id": hello_id,
            "is_falling_back": True, "m.in_reply_to": {"event_id": hello_id}}})  # fmt: skip
        threaded = await host.wait_incoming("in the thread")
        assert threaded["threadId"] == hello_id
        assert "chat:thread" in threaded["tags"]
        in_thread = await host.call(
            "channels/publish",
            {"channelId": f"matrix:{room_id}", "conversationId": "c",
             "content": [{"type": "text", "text": "thread answer"}]},
        )  # fmt: skip
        thread_event = await sync_until(
            app, room_id, lambda e: e.event_id == in_thread["result"]["messageId"]
        )
        relation = thread_event.source["content"]["m.relates_to"]
        assert relation["rel_type"] == "m.thread"
        assert relation["event_id"] == hello_id

        upload, keys = await app.upload(
            lambda *_: PNG, content_type="image/png", encrypt=True, filesize=len(PNG)
        )
        assert isinstance(upload, UploadResponse)
        await send(app, room_id, {"msgtype": "m.image", "body": "../../dot.png",
            "info": {"mimetype": "image/png", "size": len(PNG)},
            "file": {"url": upload.content_uri, **keys}})  # fmt: skip
        image = await host.wait_incoming("[image: ../../dot.png")
        assert "chat:has-image" in image["tags"]
        saved = Path(image["metadata"]["attachmentPath"])
        assert saved.parent.parent == workspace
        assert saved.name.endswith("-dot.png")
        assert saved.read_bytes() == PNG
        assert stat.S_IMODE(saved.stat().st_mode) == 0o600
        assert stat.S_IMODE(saved.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(workspace.stat().st_mode) == 0o700
        [block] = [b for b in image["content"] if b["type"] == "image"]
        assert base64.b64decode(block["data"]) == PNG

        upload, keys = await app.upload(
            lambda *_: VOICE, content_type="audio/ogg", encrypt=True, filesize=len(VOICE)
        )
        await send(app, room_id, {"msgtype": "m.audio", "body": "Voice message.ogg",
            "info": {"mimetype": "audio/ogg", "size": len(VOICE)},
            "org.matrix.msc3245.voice": {},
            "file": {"url": upload.content_uri, **keys}})  # fmt: skip
        voice = await host.wait_incoming("[voice message:")
        assert f'[transcript: "{TRANSCRIPT}"]' in _text(voice)
        assert "chat:has-audio" in voice["tags"]

        # Tools in the same process share the listener's encryption session.
        listed = await host.call(
            "tools/call",
            {"name": "matrix_read_room_recent", "arguments": {"room_id": room_id, "limit": 20}},
        )
        assert "Hello there" in json.dumps(listed["result"])
        ogg = tmp_path / "note.ogg"
        ogg.write_bytes(VOICE)
        sent_voice = await host.call(
            "tools/call",
            {"name": "matrix_send_message",
             "arguments": {"room_id": room_id, "file_path": str(ogg), "voice": True}},
        )  # fmt: skip
        assert not sent_voice["result"].get("isError"), sent_voice
        voice_event = await sync_until(
            app, room_id, lambda e: e.source.get("content", {}).get("msgtype") == "m.audio"
            and e.sender == bot["user_id"]
        )  # fmt: skip
        assert "org.matrix.msc3245.voice" in voice_event.source["content"]
        assert "url" not in voice_event.source["content"]  # the file is encrypted

        # Our own messages are never echoed back.
        own_ids = {reply_id, in_thread["result"]["messageId"]}
        assert not [m for m in host.incoming() if m["messageId"] in own_ids]

        # The device is cross-signed by its own account.
        async with httpx.AsyncClient(base_url=HOMESERVER) as http:
            keys_response = await http.post(
                "/_matrix/client/v3/keys/query",
                json={"device_keys": {bot["user_id"]: []}},
                headers={"Authorization": f"Bearer {person['access_token']}"},
            )
        query = keys_response.json()
        ssk = next(iter(query["self_signing_keys"][bot["user_id"]]["keys"]))
        device = query["device_keys"][bot["user_id"]][bot["device_id"]]
        assert ssk in device["signatures"][bot["user_id"]]

        # Restart: what arrived while down is delivered once; nothing earlier is replayed.
        exit_seconds = await host.stop()
        assert exit_seconds < 10
        delivered_before = len(host.incoming())
        await send(app, room_id, {"msgtype": "m.text", "body": "while you were away"})
        host = Host(env, stderr_log)
        await host.start()
        again = await host.wait_request(lambda f: f["method"] == "channels/register")
        assert [c["id"] for c in again["params"]["channels"]] == [f"matrix:{room_id}"]
        away = await host.wait_incoming("while you were away")
        await asyncio.sleep(3)
        texts = [_text(m) for m in host.incoming()]
        assert texts == [_text(away)], texts
        assert delivered_before == 7  # hello, reply, reaction, edit, thread, image, voice
        await host.stop()
        log = stderr_log.read_text()
        assert bot["access_token"] not in log
    finally:
        await app.close()
        await outsider.close()
        if host.proc is not None and host.proc.returncode is None:
            host.proc.kill()
