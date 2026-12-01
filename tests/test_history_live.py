"""Encrypted history sharing (MSC4268) against a live homeserver (MATRIX_MCP_LIVE_HOMESERVER).

Alice writes in an encrypted room with shared history; a sharer that was in the room sends a
key bundle to Bob's cross-signed device after Bob joins; Bob reads the earlier messages. A
device of Bob's that is not cross-signed gets nothing, and a receiver that does not trust the
sharer imports nothing.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx
import pytest

from matrix_mcp import history
from matrix_mcp.config import MatrixMCPConfig
from matrix_mcp.e2ee import MatrixE2EE
from matrix_mcp.matrix_http import MatrixHTTP
from tests.test_e2ee_live import HOMESERVER, REGISTRATION_TOKEN, register, tool_call

pytestmark = pytest.mark.skipif(
    not HOMESERVER or not REGISTRATION_TOKEN,
    reason="set MATRIX_MCP_LIVE_HOMESERVER and MATRIX_MCP_LIVE_REGISTRATION_TOKEN",
)


def config_for(account: dict[str, str]) -> MatrixMCPConfig:
    return MatrixMCPConfig(
        homeserver=HOMESERVER,
        user_id=account["user_id"],
        device_id=account["device_id"],
        access_token=account["access_token"],
    )


async def call(
    account: dict[str, str], method: str, path: str, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=HOMESERVER) as http:
        response = await http.request(
            method, path, json=body, headers={"Authorization": f"Bearer {account['access_token']}"}
        )
        response.raise_for_status()
        return dict(response.json())


async def login_again(account: dict[str, str], name: str) -> dict[str, str]:
    """A second device of the same user (not made, and not cross-signed, by the sharer)."""
    async with httpx.AsyncClient(base_url=HOMESERVER) as http:
        response = await http.post(
            "/_matrix/client/v3/login",
            json={
                "type": "m.login.password",
                "identifier": {"type": "m.id.user", "user": account["user_id"]},
                "password": f"password-{name}",
            },
        )
        response.raise_for_status()
        return dict(response.json())


async def bodies(account: dict[str, str], room_id: str) -> set[str]:
    """The message texts this account can read (undecryptable ones have no body)."""
    async with tool_call(config_for(account)) as client:
        events = await client.read_room_recent(room_id, limit=50)
    return {e.body for e in events if e.body}


async def test_a_new_member_reads_history_from_a_trusted_sharer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tag = uuid4().hex[:8]
    alice, sharer, bob, carol = [
        await register(f"{n}{tag}") for n in ("alice", "sharer", "bob", "carol")
    ]
    room = await call(
        alice,
        "POST",
        "/_matrix/client/v3/createRoom",
        {
            "preset": "private_chat",
            "invite": [sharer["user_id"]],
            "initial_state": [
                {
                    "type": "m.room.encryption",
                    "state_key": "",
                    "content": {"algorithm": "m.megolm.v1.aes-sha2"},
                },
                {
                    "type": "m.room.history_visibility",
                    "state_key": "",
                    "content": {"history_visibility": "shared"},
                },
            ],
        },
    )
    room_id = room["room_id"]
    await MatrixE2EE(config_for(sharer)).setup(cross_sign=True)
    async with tool_call(config_for(sharer)) as client:
        await client.rooms.join(room_id)
    texts = [f"before {tag} #{i}" for i in range(3)]
    for text in texts:
        async with tool_call(config_for(alice)) as client:
            await client.send_message(room_id, text)
    # The sharer receives the room keys (flagged: history is shared).
    assert set(texts) <= await bodies(sharer, room_id)

    # Bob's device is published and cross-signed before he joins, as the spawner does.
    await MatrixE2EE(config_for(bob)).setup(cross_sign=True)
    await MatrixE2EE(config_for(carol)).setup(cross_sign=True)
    for person in (bob, carol):
        await call(
            alice,
            "POST",
            f"/_matrix/client/v3/rooms/{room_id}/invite",
            {"user_id": person["user_id"]},
        )
        async with tool_call(config_for(person)) as client:
            await client.rooms.join(room_id)
    assert not set(texts) & await bodies(bob, room_id), "nothing readable before sharing"

    monkeypatch.setenv("MATRIX_MCP_SHARE_HISTORY_TO", rf"@(bob|carol){tag}:.*")
    sharer_crypto = MatrixE2EE(config_for(sharer))
    try:
        client = await sharer_crypto.session()
        http = MatrixHTTP(config_for(sharer))
        result = await history.share_history(
            client, http, room_id, bob["user_id"], [bob["device_id"]]
        )
        assert (
            result["shared"] is True
            and result["sessions"] >= 1
            and result["devices"] == [bob["device_id"]]
        )
        refused = await history.share_history(
            client, http, room_id, alice["user_id"], [alice["device_id"]]
        )
        assert refused["shared"] is False, "not a user this server shares with"
        bob2 = await login_again(bob, f"bob{tag}")
        unsigned = await history.share_history(
            client, http, room_id, bob["user_id"], [bob2["device_id"]]
        )
        assert unsigned["shared"] is False and unsigned["skipped"] == [bob2["device_id"]]
        to_carol = await history.share_history(
            client, http, room_id, carol["user_id"], [carol["device_id"]]
        )
        assert to_carol["shared"] is True
    finally:
        await sharer_crypto.aclose()

    monkeypatch.setenv("MATRIX_MCP_HISTORY_FROM", sharer["user_id"])
    readable = await bodies(bob, room_id)
    assert set(texts) <= readable, readable
    async with tool_call(config_for(alice)) as client:
        await client.send_message(room_id, f"after {tag}")
    assert f"after {tag}" in await bodies(bob, room_id)
    # Still readable from the store after a fresh session (a restart).
    assert set(texts) <= await bodies(bob, room_id)

    # Carol does not trust the sharer: the bundle is kept, nothing is imported.
    monkeypatch.setenv("MATRIX_MCP_HISTORY_FROM", "@nobody:example.org")
    carol_reads = await bodies(carol, room_id)
    assert not set(texts) & carol_reads, carol_reads
