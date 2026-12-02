from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCNotification, JSONRPCRequest
from nio.api import Api

from matrix_mcp.matrix_client import _file_message_content, ogg_opus_duration_ms
from matrix_mcp.mcpl import crosssign
from matrix_mcp.mcpl.incoming import (
    Attachment,
    Incoming,
    Me,
    ReplyTarget,
    RoomInfo,
    build_message,
    build_notice,
    descriptor,
    mentions_me,
    room_id_of,
    strip_reply_fallback,
)
from matrix_mcp.mcpl.listener import MatrixListener, safe_name
from matrix_mcp.mcpl.policy import USES, Grant, manifest, speaks_0_5
from matrix_mcp.mcpl.protocol import McplConnection, mcpl_stdio
from matrix_mcp.mcpl.settings import ListenerSettings
from matrix_mcp.mcpl.state import ListenerState

ME = Me("@agent:example.org", "Agent")
DM = RoomInfo(
    "!dm:example.org", is_direct=True, encrypted=True, member_count=2, partner_name="Alice"
)
GROUP = RoomInfo("!g:example.org", name="Team", member_count=4)


def message(**kwargs: Any) -> Incoming:
    defaults: dict[str, Any] = {
        "event_id": "$e1",
        "sender": "@alice:example.org",
        "sender_name": "Alice",
        "timestamp_ms": 1_700_000_000_000,
        "msgtype": "m.text",
        "body": "hello",
        "content": {"msgtype": "m.text", "body": "hello", "m.mentions": {}},
    }
    return Incoming(**{**defaults, **kwargs})


def text(result: dict[str, Any]) -> str:
    return str(result["content"][0]["text"])


def test_dm_message_is_addressed_and_has_no_room_label() -> None:
    result = build_message(DM, message(encrypted=True), ME)
    assert result["channelId"] == "matrix:!dm:example.org"
    assert result["author"] == {"id": "@alice:example.org", "name": "Alice"}
    assert text(result) == "Alice (@alice:example.org) [message_id $e1]: hello"
    assert result["tags"] == [
        "chat:dm",
        "chat:private",
        "chat:addressed",
        "chat:from-human",
        "matrix:encrypted",
    ]
    assert result["timestamp"].startswith("2023-11-14T22:13:20")


def test_group_message_is_ambient_unless_mentioned() -> None:
    ambient = build_message(GROUP, message(), ME)
    assert text(ambient).startswith("[Team] Alice (@alice:example.org) [message_id $e1]: ")
    assert "chat:ambient" in ambient["tags"]
    assert "chat:dm" not in ambient["tags"]
    mention = message(content={"body": "hi", "m.mentions": {"user_ids": [ME.user_id]}})
    tagged = build_message(GROUP, mention, ME)
    assert {"chat:mention", "chat:addressed"} <= set(tagged["tags"])


def test_raw_content_is_opt_in_and_carries_text_html_and_mentions() -> None:
    content = {
        "msgtype": "m.text",
        "body": "Spawner: list",
        "format": "org.matrix.custom.html",
        "formatted_body": '<a href="https://matrix.to/#/@agent:example.org">Spawner</a>: list',
        "m.mentions": {"user_ids": [ME.user_id, 7]},
    }
    plain = build_message(GROUP, message(body="Spawner: list", content=content), ME)
    assert "body" not in plain["metadata"]
    assert "mentionedUserIds" not in plain["metadata"]
    raw = build_message(
        GROUP, message(body="Spawner: list", content=content), ME, raw_content=True
    )["metadata"]
    assert raw["body"] == "Spawner: list"
    assert raw["formattedBody"].startswith('<a href="https://matrix.to/#/@agent:example.org">')
    assert raw["mentionedUserIds"] == [ME.user_id]
    assert raw["msgtype"] == "m.text"
    assert raw["timestampMs"] == 1_700_000_000_000
    legacy = build_message(
        GROUP, message(content={"msgtype": "m.text", "body": "hello"}), ME, raw_content=True
    )["metadata"]
    assert "mentionedUserIds" not in legacy
    assert "formattedBody" not in legacy


def test_raw_content_strips_the_reply_fallback() -> None:
    reply = ReplyTarget(event_id="$parent", sender="@bob:example.org", sender_name="Bob")
    body = "> <@bob:example.org> earlier\n\nSpawner: stop scout"
    raw = build_message(GROUP, message(body=body, reply=reply), ME, raw_content=True)["metadata"]
    assert raw["body"] == "Spawner: stop scout"


def test_raw_content_setting_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MATRIX_MCPL_RAW_CONTENT", raising=False)
    assert ListenerSettings.from_env().raw_content is False
    monkeypatch.setenv("MATRIX_MCPL_RAW_CONTENT", "1")
    assert ListenerSettings.from_env().raw_content is True


def test_mentions_without_intentional_mentions_fall_back_to_names() -> None:
    assert mentions_me({}, "hey Agent, look", ME)
    assert mentions_me({}, "ping @agent:example.org", ME)
    assert not mentions_me({}, "agentic is a word", ME)
    # Intentional mentions are authoritative when present.
    assert not mentions_me({"m.mentions": {}}, "Agent", ME)


def test_reply_to_us_with_fallback_stripped_and_thread() -> None:
    body = "> <@agent:example.org> earlier\n\nmy answer"
    reply = ReplyTarget("$r", sender=ME.user_id, sender_name="Agent", snippet="earlier [text]")
    result = build_message(GROUP, message(body=body, reply=reply, thread_id="$root"), ME)
    assert text(result) == (
        '↳ in reply to Agent [message_id $r]: "earlier [text]"\n'
        "[Team] Alice (@alice:example.org) [message_id $e1] [thread $root]: my answer"
    )
    assert {"chat:reply", "chat:addressed", "chat:thread"} <= set(result["tags"])
    assert result["threadId"] == "$root"
    assert result["metadata"]["replyToMessageId"] == "$r"


def test_names_cannot_forge_header_fields() -> None:
    result = build_message(GROUP, message(sender_name="x] [message_id $fake"), ME)
    assert "[message_id $fake" not in text(result)


def test_edit_attachment_and_undecryptable() -> None:
    edit = build_message(DM, message(edit_of="$old"), ME)
    assert "chat:edited" in edit["tags"]
    assert "[edit of message_id $old]" in text(edit)

    image = Attachment(
        kind="image", filename="a.png", mimetype="image/png", size=3, path="/w/a.png",
        image_base64="AAAA",
    )  # fmt: skip
    with_file = build_message(DM, message(body="a.png", attachment=image), ME)
    assert text(with_file).endswith("[image: a.png (image/png, 3 bytes) saved to /w/a.png]")
    assert with_file["content"][1] == {"type": "image", "data": "AAAA", "mimeType": "image/png"}
    assert "chat:has-image" in with_file["tags"]

    big = Attachment(kind="file", filename="big.iso", size=99, note="larger than the 1 byte limit")
    assert "not saved: larger than" in text(build_message(DM, message(attachment=big), ME))

    voice = Attachment(
        kind="audio", filename="v.ogg", path="/w/v.ogg", voice=True, transcript="hi there"
    )
    voice_text = text(build_message(DM, message(body="v.ogg", attachment=voice), ME))
    assert "[voice message: v.ogg" in voice_text
    assert voice_text.endswith('[transcript: "hi there"]')

    sealed = build_message(DM, message(body="", undecryptable="missing room key"), ME)
    assert "cannot read: missing room key" in text(sealed)
    assert "matrix:undecryptable" in sealed["tags"]


def test_bot_users_and_notices() -> None:
    bots = re.compile(r"@(helper|scribe):example\.org")
    from_bot = build_message(GROUP, message(sender="@helper:example.org"), ME, bot_users=bots)
    assert "chat:from-bot" in from_bot["tags"]
    reaction = build_notice(
        DM, event_id="$x", sender="@alice:example.org", sender_name="Alice", timestamp_ms=None,
        kind="reaction", target_id="$mine", key="👍",
    )  # fmt: skip
    assert reaction["tags"] == ["chat:reaction", "chat:from-human"]
    assert text(reaction) == "Alice (@alice:example.org) reacted 👍 to message_id $mine"
    deletion = build_notice(
        DM, event_id="$y", sender="@alice:example.org", sender_name="Alice", timestamp_ms=None,
        kind="deletion", target_id="$gone",
    )  # fmt: skip
    assert deletion["tags"][0] == "chat:deleted"


def test_descriptor_and_channel_ids() -> None:
    assert descriptor(DM) == {
        "id": "matrix:!dm:example.org",
        "type": "matrix",
        "label": "Alice",
        "direction": "bidirectional",
        "address": {"roomId": "!dm:example.org"},
        "metadata": {"kind": "dm", "isDirect": True, "encrypted": True},
    }
    assert room_id_of("matrix:!abc") == "!abc"
    with pytest.raises(ValueError, match="not a Matrix channel id"):
        room_id_of("telegram:1")


def test_strip_reply_fallback_keeps_plain_quotes() -> None:
    assert strip_reply_fallback("> a\n> b\n\nreply") == "reply"
    assert strip_reply_fallback("no quote") == "no quote"


def test_safe_name() -> None:
    assert safe_name("../../etc/passwd") == "passwd"
    assert safe_name("..") == "file"
    assert safe_name(".hidden") == "hidden"
    assert safe_name("a b/Účet č. 5.pdf") == "Účet_č._5.pdf"
    assert safe_name("x\x00y") == "x_y"
    assert len(safe_name("x" * 500)) == 120


def test_policy_grant_is_fail_closed() -> None:
    grant = Grant()
    assert not grant.allows("channels.incoming")
    receipt = grant.apply({"effectiveCapabilities": ["tools"]}, is_request=True)
    assert receipt is not None
    assert receipt["mode"] == "degraded"
    assert not grant.allows("channels.incoming")
    assert grant.apply({"effectiveCapabilities": list(USES)}, is_request=True) == {
        "accepted": True,
        "unavailableFeatures": [],
    }
    assert grant.allows("channels.incoming")
    # A notification can narrow but never establish or widen.
    grant.apply({"disabled": ["matrix.messaging"]}, is_request=False)
    assert not grant.allows("channels.incoming")
    refused = Grant().apply(
        {"effectiveCapabilities": ["tools"], "deniedCapabilities": ["tools"]}, is_request=True
    )
    assert refused is not None
    assert refused["accepted"] is False
    assert speaks_0_5({"version": "0.5"})
    assert speaks_0_5({"version": "1"})
    assert not speaks_0_5({"version": "0.4"})
    assert not speaks_0_5(None)
    assert set(manifest()["featureSets"]["matrix.messaging"]["uses"]) == set(USES)


def test_state_round_trip_is_private(tmp_path: Path) -> None:
    path = tmp_path / "state" / "s.json"
    state = ListenerState.load(path)
    assert state.since is None
    state.since = "s1"
    state.note_delivered("$a")
    state.note_own("$b")
    state.direct_rooms.add("!r")
    state.save()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    loaded = ListenerState.load(path)
    assert (loaded.since, loaded.was_delivered("$a"), loaded.is_own("$b")) == ("s1", True, True)
    assert loaded.direct_rooms == {"!r"}
    path.write_text("{broken")
    assert ListenerState.load(path).since is None


def test_cross_signing_signatures_verify(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    device = {"user_id": "@u:x", "device_id": "D", "keys": {}, "unsigned": {"a": 1}}
    signed = crosssign.sign_json(device, "@u:x", key)
    [(key_id, signature)] = signed["signatures"]["@u:x"].items()
    assert key_id == f"ed25519:{crosssign._public(key)}"
    canonical = Api.to_canonical_json({"user_id": "@u:x", "device_id": "D", "keys": {}})
    key.public_key().verify(crosssign._unb64(signature), canonical.encode())
    store = tmp_path / "e2ee-x"
    created = crosssign._create(crosssign.keys_path(store))
    assert stat.S_IMODE(crosssign.keys_path(store).stat().st_mode) == 0o600
    loaded = crosssign._load(crosssign.keys_path(store))
    assert loaded is not None
    assert crosssign._public(loaded["master"]) == crosssign._public(created["master"])


def _ogg_page(granule: int, payload: bytes) -> bytes:
    return b"OggS" + bytes(2) + struct.pack("<q", granule) + bytes(12) + payload


def test_ogg_opus_duration_and_voice_content(tmp_path: Path) -> None:
    opus_head = b"OpusHead" + bytes([1, 1]) + struct.pack("<H", 312) + bytes(8)
    path = tmp_path / "v.ogg"
    path.write_bytes(_ogg_page(0, opus_head) + _ogg_page(48000 * 3 + 312, b"audio"))
    assert ogg_opus_duration_ms(str(path)) == 3000
    path.write_bytes(b"not ogg")
    assert ogg_opus_duration_ms(str(path)) is None
    content = _file_message_content(
        content_uri="mxc://x/y", filename="v.ogg", content_type="audio/ogg", size=5,
        thread_id=None, voice=True, duration_ms=3000,
    )  # fmt: skip
    assert content["msgtype"] == "m.audio"
    assert content["org.matrix.msc3245.voice"] == {}
    assert content["org.matrix.msc1767.audio"] == {"duration": 3000}
    image = _file_message_content(
        content_uri="mxc://x/y", filename="a.png", content_type="image/png", size=5, thread_id=None
    )
    assert image["msgtype"] == "m.image"


def _method(received: object) -> str | None:
    assert isinstance(received, SessionMessage)
    root = received.message.root
    return root.method if isinstance(root, (JSONRPCRequest, JSONRPCNotification)) else None


class _Lines:
    """An async line source for mcpl_stdio, fed by the test."""

    def __init__(self) -> None:
        self.send, self.receive = anyio.create_memory_object_stream[str](10)

    def __aiter__(self) -> _Lines:
        return self

    async def __anext__(self) -> str:
        try:
            return await self.receive.receive()
        except anyio.EndOfStream:
            raise StopAsyncIteration from None


class _Out:
    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []

    async def write(self, line: str) -> None:
        self.frames.append(json.loads(line))

    async def flush(self) -> None:
        return


async def test_protocol_routes_mcpl_frames_and_resolves_requests() -> None:
    connection = McplConnection()
    ready = asyncio.Event()
    seen: list[tuple[dict[str, Any], bool]] = []

    async def on_ready(_conn: McplConnection, _tg: object) -> None:
        ready.set()

    async def featuresets(params: dict[str, Any], is_request: bool) -> dict[str, Any]:  # noqa: FBT001
        seen.append((params, is_request))
        return {"accepted": True}

    connection.handle("featureSets/update", featuresets)
    stdin, stdout = _Lines(), _Out()
    fake_in, fake_out = cast("Any", stdin), cast("Any", stdout)
    async with mcpl_stdio(connection, on_ready, stdin=fake_in, stdout=fake_out) as (read, _write):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"capabilities": {"experimental": {"mcpl": {"version": "0.5"}}}},
                }  # fmt: skip
        await stdin.send.send(json.dumps(init))
        forwarded = await read.receive()
        assert _method(forwarded) == "initialize"
        assert connection.host_capabilities == {"version": "0.5"}
        await stdin.send.send('{"jsonrpc":"2.0","method":"notifications/initialized"}')
        assert _method(await read.receive()) == "notifications/initialized"
        await asyncio.wait_for(ready.wait(), 5)
        await stdin.send.send(
            '{"jsonrpc":"2.0","id":7,"method":"featureSets/update","params":{"a":1}}'
        )
        await stdin.send.send('{"jsonrpc":"2.0","id":8,"method":"channels/list","params":{}}')
        request = asyncio.create_task(connection.request("channels/register", {"channels": []}))
        for _ in range(100):
            if any(f.get("method") == "channels/register" for f in stdout.frames):
                break
            await asyncio.sleep(0.01)
        outbound = next(f for f in stdout.frames if f.get("method") == "channels/register")
        assert isinstance(outbound["id"], str)
        await stdin.send.send(
            json.dumps({"jsonrpc": "2.0", "id": outbound["id"], "result": {"ok": 1}})
        )
        assert await asyncio.wait_for(request, 5) == {"ok": 1}
        await stdin.send.aclose()
    assert seen == [({"a": 1}, True)]
    answers = {f["id"]: f for f in stdout.frames if "id" in f and "method" not in f}
    assert answers[7]["result"] == {"accepted": True}
    assert answers[8]["error"]["code"] == -32601


def test_plain_mcp_host_gets_plain_mcp(tmp_path: Path) -> None:
    """No experimental.mcpl from the host: no MCPL traffic, tools as upstream, prompt exit."""
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"homeserver": "http://127.0.0.1:9", "user_id": "@u:x",
                                  "device_id": "D", "access_token": "secret-token"}))  # fmt: skip
    frames = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "plain", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]  # fmt: skip
    env = {**os.environ, "MATRIX_MCP_CONFIG": str(config), "MATRIX_MCP_DATA_DIR": str(tmp_path)}
    proc = subprocess.Popen(  # noqa: S603
        [str(Path(sys.executable).with_name("matrix-mcp")), "serve"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    for frame in frames:
        proc.stdin.write((json.dumps(frame) + "\n").encode())
    proc.stdin.flush()
    replies = [json.loads(proc.stdout.readline()) for _ in range(2)]
    started = time.monotonic()
    proc.stdin.close()
    proc.wait(10)
    assert time.monotonic() - started < 5
    assert replies[0]["result"]["capabilities"]["experimental"]["mcpl"]["version"] == "0.5"
    names = {tool["name"] for tool in replies[1]["result"]["tools"]}
    assert {"matrix_send_message", "matrix_read_room_recent"} <= names
    assert "matrix_save_media" not in names  # only with MATRIX_MCPL_ATTACHMENT_DIR
    rest = proc.stdout.read().decode()
    assert "channels/" not in rest
    assert proc.stderr is not None
    assert b"secret-token" not in proc.stderr.read()


class _FakeConnection:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, params))
        return {}


async def test_undecryptable_events_are_delivered_after_the_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from matrix_mcp.config import MatrixMCPConfig  # noqa: PLC0415
    from matrix_mcp.e2ee import DecryptedEvent  # noqa: PLC0415
    from matrix_mcp.mcpl import listener as listener_module  # noqa: PLC0415

    class _Crypto:
        store_path = tmp_path / "e2ee-x"

    config = MatrixMCPConfig(
        homeserver="http://127.0.0.1:9", user_id=ME.user_id, device_id="D", access_token="t"
    )
    listener = MatrixListener(
        config,
        ListenerSettings(),
        cast("Any", _FakeConnection()),
        Grant(),
        cast("Any", _Crypto()),
    )
    listener.client = cast("Any", type("C", (), {"rooms": {}})())
    listener.rooms[DM.room_id] = DM
    raw = {"event_id": "$sealed", "sender": "@alice:example.org", "type": "m.room.encrypted",
           "content": {}, "origin_server_ts": 1}  # fmt: skip
    monkeypatch.setattr(
        listener_module, "_decrypt_with", lambda *_: DecryptedEvent(raw, "missing room key")
    )
    listener.pending["$sealed"] = (DM.room_id, raw, time.monotonic())
    assert await listener._retry_pending() == []
    listener.pending["$sealed"] = (DM.room_id, raw, time.monotonic() - 3600)
    [sealed] = await listener._retry_pending()
    assert "missing room key" in text(sealed)
    assert listener.pending == {}


async def test_listener_waits_for_the_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from matrix_mcp.mcpl import runner  # noqa: PLC0415

    config = tmp_path / "config.json"
    monkeypatch.setenv("MATRIX_MCP_CONFIG", str(config))
    monkeypatch.setattr("anyio.sleep", lambda _s: asyncio.sleep(0))
    with pytest.raises(OSError, match=r"config\.json"):
        await runner._wait_for_config(timeout=0)
    config.write_text(json.dumps({"homeserver": "http://127.0.0.1:9", "user_id": "@u:x"}))
    loaded = await runner._wait_for_config(timeout=1)
    assert loaded.user_id == "@u:x"


async def test_a_chat_listed_in_m_direct_becomes_a_dm_and_renames_are_announced(
    tmp_path: Path,
) -> None:
    from nio import UnknownAccountDataEvent  # noqa: PLC0415
    from nio.rooms import MatrixRoom  # noqa: PLC0415

    from matrix_mcp.config import MatrixMCPConfig  # noqa: PLC0415
    from matrix_mcp.mcpl.incoming import channel_id  # noqa: PLC0415

    class _Crypto:
        store_path = tmp_path / "e2ee-x"

    config = MatrixMCPConfig(
        homeserver="http://127.0.0.1:9", user_id=ME.user_id, device_id="D", access_token="t"
    )
    connection = _FakeConnection()
    grant = Grant()
    grant.assume_legacy()
    listener = MatrixListener(
        config, ListenerSettings(), cast("Any", connection), grant, cast("Any", _Crypto())
    )
    started = MatrixRoom("!started:example.org", ME.user_id)
    started.add_member(ME.user_id, "Agent", None)
    team = MatrixRoom("!team:example.org", ME.user_id)
    team.add_member(ME.user_id, "Agent", None)
    team.name = "Team"
    client = type("C", (), {"rooms": {started.room_id: started, team.room_id: team}})()
    listener._refresh_rooms({started.room_id, team.room_id}, cast("Any", client))
    await listener._register_all()
    assert listener.announced[channel_id(started.room_id)]["metadata"]["kind"] == "room"

    # The agent started a chat with Alice: the account's m.direct map lists it.
    response = type(
        "R",
        (),
        {
            "account_data_events": [
                UnknownAccountDataEvent(
                    "m.direct", {"@alice:example.org": [started.room_id], "@x:y": "bad"}
                )
            ]
        },
    )()
    changed = listener._note_direct_rooms(cast("Any", response))
    assert changed == {started.room_id}
    assert listener._note_direct_rooms(cast("Any", response)) == set()
    started.add_member("@alice:example.org", "Alice", None)
    team.name = "Team notes"
    listener._refresh_rooms(changed | {team.room_id}, cast("Any", client))
    connection.calls.clear()
    await listener._announce_updates()
    [(method, params)] = connection.calls
    assert method == "channels/changed"
    updated = {c["id"]: c for c in params["updated"]}
    assert updated[channel_id(started.room_id)]["metadata"]["kind"] == "dm"
    assert updated[channel_id(started.room_id)]["label"] == "Alice"
    assert updated[channel_id(team.room_id)]["label"] == "Team notes"
    # Nothing changed since: nothing is sent.
    connection.calls.clear()
    await listener._announce_updates()
    assert connection.calls == []


def test_tool_allowlist_removes_every_other_tool(caplog: pytest.LogCaptureFixture) -> None:
    from matrix_mcp.mcp_server import create_mcp_server  # noqa: PLC0415
    from matrix_mcp.mcpl.runner import restrict_tools  # noqa: PLC0415

    assert restrict_tools(create_mcp_server(), None) == []
    assert restrict_tools(create_mcp_server(), " ") == []
    mcp = create_mcp_server()
    removed = restrict_tools(mcp, "matrix_send_message, matrix_read_room_recent,matrix_nonesuch")
    left = sorted(tool.name for tool in anyio.run(mcp.list_tools))
    assert left == ["matrix_read_room_recent", "matrix_send_message"]
    assert "matrix_join_room" in removed
    assert "matrix_invite_user" in removed
    assert "unknown tools: matrix_nonesuch" in caplog.text


def test_bot_to_bot_chain_goes_quiet_after_the_limit_until_a_person_writes(
    tmp_path: Path,
) -> None:
    from matrix_mcp.config import MatrixMCPConfig  # noqa: PLC0415
    from matrix_mcp.mcpl.incoming import quieted  # noqa: PLC0415

    class _Crypto:
        store_path = tmp_path / "e2ee-x"

    config = MatrixMCPConfig(
        homeserver="http://127.0.0.1:9", user_id=ME.user_id, device_id="D", access_token="t"
    )
    settings = ListenerSettings(bot_users=re.compile(r"@cc-.*:example\.org"), bot_chain_limit=2)
    listener = MatrixListener(
        config, settings, cast("Any", _FakeConnection()), Grant(), cast("Any", _Crypto())
    )
    addressed = build_message(
        GROUP,
        message(
            sender="@cc-b:example.org",
            content={"body": "hi", "m.mentions": {"user_ids": [ME.user_id]}},
        ),
        ME,
    )
    assert "chat:addressed" in addressed["tags"]
    seen = []
    for sender in ("@cc-b:example.org", ME.user_id, "@cc-b:example.org", "@cc-b:example.org"):
        listener._count_chain(GROUP.room_id, sender)
        seen.append(listener._chain_quieted(GROUP.room_id, sender, addressed))
    assert [m is addressed for m in seen] == [True, True, False, False], (
        "the 3rd bot message in a row is quiet"
    )
    assert "chat:addressed" not in seen[2]["tags"] and "chat:ambient" in seen[2]["tags"]
    assert "chat:bot-chain-paused" in seen[2]["tags"] and seen[2]["metadata"]["isMention"] is False
    person = build_message(GROUP, message(sender="@mk:example.org"), ME)
    listener._count_chain(GROUP.room_id, "@mk:example.org")
    assert listener._chain_quieted(GROUP.room_id, "@mk:example.org", person) is person
    listener._count_chain(GROUP.room_id, "@cc-b:example.org")
    assert listener._chain_quieted(GROUP.room_id, "@cc-b:example.org", addressed) is addressed, (
        "a person reset it"
    )
    off = MatrixListener(
        config,
        ListenerSettings(bot_users=settings.bot_users),
        cast("Any", _FakeConnection()),
        Grant(),
        cast("Any", _Crypto()),
    )
    for _ in range(50):
        off._count_chain(GROUP.room_id, "@cc-b:example.org")
    assert off._chain_quieted(GROUP.room_id, "@cc-b:example.org", addressed) is addressed, (
        "no limit configured"
    )
    assert quieted(quieted(addressed))["tags"].count("chat:ambient") == 1


def test_bot_chain_limit_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MATRIX_MCPL_BOT_CHAIN_LIMIT", "30")
    assert ListenerSettings.from_env().bot_chain_limit == 30
    monkeypatch.delenv("MATRIX_MCPL_BOT_CHAIN_LIMIT")
    assert ListenerSettings.from_env().bot_chain_limit == 0
