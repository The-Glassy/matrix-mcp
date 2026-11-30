"""Rooms and spaces made by the agent, against a real homeserver, through MCPL.

The server process runs under the host double of tests/test_mcpl_live.py. A second
end-to-end-encrypted client stands in for the person: it is invited, joins, reads and
writes. Opt in like tests/test_e2ee_live.py; the homeserver should encrypt private rooms by
default (Tuwunel: encryption.enabled_by_default_for_room_type = "invite"), as real ones do.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx
import pytest
from nio import AsyncClient, JoinResponse, RoomMessagesResponse, RoomMessageText, SyncResponse

from tests.test_e2ee_live import HOMESERVER, REGISTRATION_TOKEN, other_client, register
from tests.test_mcpl_live import PNG, Host, _text, send

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.skipif(
    not HOMESERVER or not REGISTRATION_TOKEN,
    reason="set MATRIX_MCP_LIVE_HOMESERVER and MATRIX_MCP_LIVE_REGISTRATION_TOKEN",
)


async def tool(host: Host, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = await host.call("tools/call", {"name": name, "arguments": arguments})
    result = response["result"]
    assert not result.get("isError"), (name, result)
    return dict(result["structuredContent"])


async def tool_error(host: Host, name: str, arguments: dict[str, Any]) -> str:
    response = await host.call("tools/call", {"name": name, "arguments": arguments})
    result = response["result"]
    assert result.get("isError"), (name, result)
    return json.dumps(result["content"])


async def state(account: dict[str, str], room_id: str, event_type: str, key: str = "") -> Any:
    async with httpx.AsyncClient(base_url=HOMESERVER) as http:
        response = await http.get(
            f"/_matrix/client/v3/rooms/{room_id}/state/{event_type}/{key}",
            headers={"Authorization": f"Bearer {account['access_token']}"},
        )
    return response.json() if response.status_code == httpx.codes.OK else None


def added_ids(host: Host) -> list[str]:
    return [
        c["id"]
        for f in host.requests
        if f["method"] == "channels/changed"
        for c in f["params"].get("added", [])
    ]


def updates(host: Host) -> list[dict[str, Any]]:
    return [
        c
        for f in host.requests
        if f["method"] == "channels/changed"
        for c in f["params"].get("updated", [])
    ]


async def join(app: AsyncClient, room_id: str, *, sync: bool = True) -> None:
    joined = await app.join(room_id)
    assert isinstance(joined, JoinResponse), joined
    if sync:
        response = await app.sync(timeout=0, full_state=True)
        assert isinstance(response, SyncResponse)


async def test_agent_builds_a_space_with_rooms_and_starts_a_chat(tmp_path: Path) -> None:  # noqa: PLR0915 - One story.
    suffix = uuid4().hex[:8]
    person = await register(f"owner{suffix}")
    bot = await register(f"agent{suffix}")
    outsider = await register(f"outsider{suffix}")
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
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "MATRIX_MCP_CONFIG": str(config),
        "MATRIX_MCP_DATA_DIR": str(tmp_path / "data"),
        "MATRIX_MCPL_INVITE_FROM": person["user_id"],
        "MATRIX_MCP_ROOM_OWNERS": person["user_id"],
    }
    stderr_log = tmp_path / "server.log"
    host = Host(env, stderr_log)
    await host.start()
    await host.wait_request(lambda f: f["method"] == "channels/register")
    app = await other_client(person, tmp_path / "app")
    await app.sync(timeout=0, full_state=True)
    try:
        # A space: unencrypted, the person is a co-owner, never a channel.
        space = await tool(
            host,
            "matrix_create_space",
            {"name": "Projects", "topic": "Everything we build", "invite": [person["user_id"]]},
        )
        space_id = space["room_id"]
        assert space["encrypted"] is False
        assert space["owners"] == [person["user_id"]]
        create = await state(bot, space_id, "m.room.create")
        assert create["type"] == "m.space"
        assert create["additional_creators"] == [person["user_id"]]

        # A room in the space: encrypted, members of the space may join, linked both ways.
        alpha = await tool(
            host,
            "matrix_create_room",
            {"name": "Alpha", "topic": "First", "encrypted": True, "space_id": space_id,
             "invite": [person["user_id"]]},
        )  # fmt: skip
        alpha_id = alpha["room_id"]
        assert alpha["encrypted"] is True
        assert alpha["space_id"] == space_id
        rules = await state(bot, alpha_id, "m.room.join_rules")
        assert rules["join_rule"] == "restricted"
        assert rules["allow"] == [{"type": "m.room_membership", "room_id": space_id}]
        assert (await state(bot, space_id, "m.space.child", alpha_id))["via"]
        assert (await state(bot, alpha_id, "m.space.parent", space_id))["canonical"] is True
        await host.wait_request(
            lambda f: (
                f["method"] == "channels/changed"
                and f"matrix:{alpha_id}" in [c["id"] for c in f["params"].get("added", [])]
            )
        )

        # The agent writes first, before the person has joined.
        early = await host.call(
            "channels/publish",
            {"channelId": f"matrix:{alpha_id}", "conversationId": "c",
             "content": [{"type": "text", "text": "Welcome to **Alpha**"}]},
        )  # fmt: skip
        assert early["result"]["delivered"] is True

        # A second room, unencrypted by choice, added to the space afterwards.
        beta = await tool(host, "matrix_create_room", {"name": "Beta", "encrypted": False})
        beta_id = beta["room_id"]
        assert beta["encrypted"] is False
        assert await state(bot, beta_id, "m.room.encryption") is None
        linked = await tool(
            host,
            "matrix_add_space_child",
            {"space_id": space_id, "room_id": beta_id, "suggested": True, "order": "b"},
        )
        assert linked["parent_link"] is True
        children = await tool(host, "matrix_list_space_children", {"space_id": space_id})
        assert {c["room_id"]: c["name"] for c in children["children"]} == {
            alpha_id: "Alpha",
            beta_id: "Beta",
        }
        assert children["children"][0]["room_id"] == beta_id  # ordered first

        # Room settings: topic, name (the channel follows) and an avatar from a file.
        await tool(host, "matrix_set_room_topic", {"room_id": beta_id, "topic": "Second"})
        assert (await state(bot, beta_id, "m.room.topic"))["topic"] == "Second"
        await tool(host, "matrix_set_room_name", {"room_id": beta_id, "name": "Beta two"})
        await host.wait_request(
            lambda f: (
                f["method"] == "channels/changed"
                and any(c["label"] == "Beta two" for c in f["params"].get("updated", []))
            )
        )
        logo = tmp_path / "logo.png"
        logo.write_bytes(PNG)
        await tool(host, "matrix_set_room_avatar", {"room_id": alpha_id, "file_path": str(logo)})
        assert (await state(bot, alpha_id, "m.room.avatar"))["url"].startswith("mxc://")

        # The person accepts the space and Alpha, and is invited to Beta by the tool.
        await join(app, space_id)
        await join(app, alpha_id, sync=False)
        # The early message is in Alpha's history, readable: its key reached the invitee.
        first = await app.sync(timeout=0)
        assert isinstance(first, SyncResponse)
        page = await app.room_messages(
            alpha_id, start=first.rooms.join[alpha_id].timeline.prev_batch or "", limit=30
        )
        assert isinstance(page, RoomMessagesResponse), page
        [welcome] = [e for e in page.chunk if e.event_id == early["result"]["messageId"]]
        assert isinstance(welcome, RoomMessageText), welcome  # decrypted
        assert welcome.body == "Welcome to **Alpha**"
        await tool(host, "matrix_invite_user", {"room_id": beta_id, "user_id": person["user_id"]})
        await join(app, beta_id)

        # The person co-owns Alpha: changing its topic needs more than a member's power.
        topic = await app.room_put_state(alpha_id, "m.room.topic", {"topic": "Owned"})
        assert getattr(topic, "event_id", None), topic

        # The person's messages reach the agent as channel events, in both rooms.
        await app.sync(timeout=0, full_state=True)
        await send(app, alpha_id, {"msgtype": "m.text", "body": "alpha from the owner"})
        in_alpha = await host.wait_incoming("alpha from the owner")
        assert in_alpha["channelId"] == f"matrix:{alpha_id}"
        assert "matrix:encrypted" in in_alpha["tags"]
        await send(app, beta_id, {"msgtype": "m.text", "body": "beta from the owner"})
        in_beta = await host.wait_incoming("beta from the owner")
        assert in_beta["channelId"] == f"matrix:{beta_id}"
        assert "matrix:encrypted" not in in_beta["tags"]

        # Someone outside the space cannot join Alpha; nobody can change the space without power.
        stranger = AsyncClient(HOMESERVER, outsider["user_id"])
        stranger.restore_login(outsider["user_id"], outsider["device_id"], outsider["access_token"])
        try:
            assert not isinstance(await stranger.join(alpha_id), JoinResponse)
        finally:
            await stranger.close()

        # The agent starts an encrypted direct chat; it becomes a DM channel.
        direct = await tool(
            host, "matrix_create_dm", {"user_id": person["user_id"], "encrypted": True}
        )
        dm_id = direct["room_id"]
        assert direct["created"] is True
        await host.wait_request(
            lambda f: (
                f["method"] == "channels/changed"
                and any(
                    c["id"] == f"matrix:{dm_id}" and c["metadata"]["kind"] == "dm"
                    for c in f["params"].get("added", []) + f["params"].get("updated", [])
                )
            )
        )
        await join(app, dm_id)
        await send(app, dm_id, {"msgtype": "m.text", "body": "dm from the owner"})
        in_dm = await host.wait_incoming("dm from the owner")
        assert in_dm["channelId"] == f"matrix:{dm_id}"
        assert "chat:dm" in in_dm["tags"]
        assert "chat:addressed" in in_dm["tags"]
        reused = await tool(host, "matrix_create_dm", {"user_id": person["user_id"]})
        assert reused == {"room_id": dm_id, "created": False}

        # Removing a room from the space leaves the room itself.
        await tool(host, "matrix_remove_space_child", {"space_id": space_id, "room_id": beta_id})
        children = await tool(host, "matrix_list_space_children", {"space_id": space_id})
        assert [c["room_id"] for c in children["children"]] == [alpha_id]
        assert await state(bot, beta_id, "m.space.parent", space_id) in (None, {})

        # No permission on someone else's space: refused before a room is created.
        foreign = await app.room_create(name="Not yours", space=True, invite=[bot["user_id"]])
        refused = await tool_error(
            host,
            "matrix_create_room",
            {"name": "Orphan", "space_id": foreign.room_id},
        )
        assert "may not add rooms" in refused
        rooms = await tool(host, "matrix_list_rooms", {})
        assert "Orphan" not in json.dumps(rooms)

        # The space never became a channel.
        assert f"matrix:{space_id}" not in added_ids(host)
        texts = [_text(m) for m in host.incoming()]
        assert not [t for t in texts if "Welcome to" in t]  # own message not echoed
        await host.stop()
        assert bot["access_token"] not in stderr_log.read_text()
    finally:
        await app.close()
        if host.proc is not None and host.proc.returncode is None:
            host.proc.kill()
