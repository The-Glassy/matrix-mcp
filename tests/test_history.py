from __future__ import annotations

import asyncio
import json
import stat
from typing import TYPE_CHECKING, Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from nio.crypto.sessions import InboundGroupSession, OutboundGroupSession

from matrix_mcp import history
from matrix_mcp.mcpl.crosssign import _public, sign_json

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

USER = "@cc-x:example.org"


class FakeOlm:
    def __init__(self) -> None:
        self.handled: list[tuple[str, str, dict[str, Any]]] = []
        self.encrypted: list[tuple[str, dict[str, Any]]] = []
        self.inbound_group_store: list[InboundGroupSession] = []
        self.outbound_group_sessions: dict[str, Any] = {}
        self.saved: list[InboundGroupSession] = []

    def _handle_olm_event(self, sender: str, sender_key: str, payload: dict[str, Any]) -> Any:
        self.handled.append((sender, sender_key, payload))
        return object()

    def _olm_encrypt(
        self, session: Any, device: Any, message_type: str, content: dict[str, Any]
    ) -> Any:
        self.encrypted.append((message_type, content))
        return {"ok": True}

    def save_inbound_group_session(self, session: InboundGroupSession) -> None:
        self.saved.append(session)


class FakeClient:
    def __init__(self) -> None:
        self.olm = FakeOlm()


def installed(tmp_path: Path) -> tuple[FakeClient, history.HistoryStore]:
    client = FakeClient()
    store = history.HistoryStore(tmp_path)
    history.install(client, store)  # type: ignore[arg-type]
    return client, store


def test_store_is_private_and_survives_a_restart(tmp_path: Path) -> None:
    store = history.HistoryStore(tmp_path)
    store.set_flag("!r", "s1", True)
    store.note_invite("!r", "@mk:example.org", now=100.0)
    assert stat.S_IMODE((tmp_path / "history.json").stat().st_mode) == 0o600
    again = history.HistoryStore(tmp_path)
    assert again.flag("!r", "s1") is True
    assert again.flag("!r", "unknown") is False
    assert again.invites["!r"] == {"inviter": "@mk:example.org", "at": 100.0}


def test_received_room_keys_record_their_shared_history_flag(tmp_path: Path) -> None:
    client, store = installed(tmp_path)
    olm = client.olm
    for session, extra in (
        ("s1", {"shared_history": True}),
        ("s2", {"org.matrix.msc3061.shared_history": True}),
        ("s3", {}),
        ("s4", {"shared_history": "yes"}),
    ):
        content = {"room_id": "!r", "session_id": session, **extra}
        olm._handle_olm_event("@a:x", "curve", {"type": "m.room_key", "content": content})
    assert [store.flag("!r", s) for s in ("s1", "s2", "s3", "s4")] == [True, True, False, False]
    assert len(olm.handled) == 4, "nio still handles the key itself"


def test_bundles_are_kept_not_handed_to_nio(tmp_path: Path) -> None:
    client, store = installed(tmp_path)
    olm = client.olm
    for kind in history.BUNDLE_TYPES:
        result = olm._handle_olm_event(
            "@cc-spawner:x",
            "curveS",
            {"type": kind, "keys": {"ed25519": "edS"}, "content": {"room_id": "!r"}},
        )
        assert result is None
    assert olm.handled == []
    assert [(b["sender"], b["sender_key"], b["ed25519"]) for b in store.bundles] == [
        ("@cc-spawner:x", "curveS", "edS")
    ] * 2
    assert len(history.HistoryStore(tmp_path).bundles) == 2, "kept across a restart"


def test_our_room_keys_carry_the_flag_and_record_it(tmp_path: Path) -> None:
    client, store = installed(tmp_path)
    olm = client.olm
    store.outbound["!shared"] = True
    olm._olm_encrypt(None, None, "m.room_key", {"room_id": "!shared", "session_id": "o1"})
    olm._olm_encrypt(None, None, "m.room_key", {"room_id": "!private", "session_id": "o2"})
    olm._olm_encrypt(None, None, "m.dummy", {})
    assert olm.encrypted[0][1]["shared_history"] is True
    assert olm.encrypted[1][1]["shared_history"] is False
    assert "shared_history" not in olm.encrypted[2][1]
    assert store.flag("!shared", "o1") and not store.flag("!private", "o2")


class FakeHTTP:
    def __init__(self, visibility: str | None) -> None:
        self.visibility = visibility

    async def json(self, method: str, path: str, **_: Any) -> dict[str, Any]:
        if self.visibility is None:
            msg = "404"
            raise RuntimeError(msg)
        return {"history_visibility": self.visibility}


def test_outbound_session_is_flagged_by_visibility_and_rotated_when_it_changes(
    tmp_path: Path,
) -> None:
    client, store = installed(tmp_path)
    olm = client.olm
    session = OutboundGroupSession()
    olm.outbound_group_sessions["!r"] = session
    store.set_flag("!r", session.id, True)
    asyncio.run(history.prepare_outbound(client, FakeHTTP("shared"), "!r"))  # type: ignore[arg-type]
    assert olm.outbound_group_sessions["!r"] is session and store.outbound["!r"] is True
    asyncio.run(history.prepare_outbound(client, FakeHTTP("joined"), "!r"))  # type: ignore[arg-type]
    assert "!r" not in olm.outbound_group_sessions, (
        "rotated: the old key was shared under shared history"
    )
    assert store.outbound["!r"] is False
    asyncio.run(history.prepare_outbound(client, FakeHTTP(None), "!new"))  # type: ignore[arg-type]
    assert store.outbound["!new"] is True, "no state event: the spec's default, shared"


def bundle(**content: Any) -> dict[str, Any]:
    device = {
        "user_id": "@cc-spawner:x",
        "device_id": "SPAWNER",
        "keys": {"curve25519:SPAWNER": "curveS", "ed25519:SPAWNER": "edS"},
    }
    return {
        "sender": "@cc-spawner:x",
        "sender_key": "curveS",
        "ed25519": "edS",
        "received": 0.0,
        "content": {"room_id": "!r", "sender_device_keys": device, **content},
    }


def test_a_bundle_must_name_its_olm_sender() -> None:
    assert history._bundle_sender_ok(bundle())
    assert not history._bundle_sender_ok(bundle(sender_device_keys=None))
    other = bundle()
    other["sender_key"] = "curveOther"
    assert not history._bundle_sender_ok(other)
    spoof = bundle()
    spoof["content"]["sender_device_keys"]["user_id"] = "@mk:x"
    assert not history._bundle_sender_ok(spoof)


def test_who_may_share(tmp_path: Path) -> None:
    store = history.HistoryStore(tmp_path)
    b = bundle()
    assert history._bundle_trusted(store, b, frozenset({"@cc-spawner:x"}), now=10.0) is True
    assert history._bundle_trusted(store, b, frozenset(), now=10.0) is None, (
        "kept: an invitation may follow"
    )
    store.note_invite("!r", "@cc-spawner:x", now=5.0)
    assert history._bundle_trusted(store, b, frozenset(), now=10.0) is True, (
        "an invitation we accepted"
    )
    assert history._bundle_trusted(store, b, frozenset(), now=5.0 + 25 * 3600) is None, (
        "too old an invitation"
    )
    store.note_invite("!r", "@someone:x", now=5.0)
    assert history._bundle_trusted(store, b, frozenset(), now=10.0) is None
    assert history._bundle_trusted(store, b, frozenset(), now=8 * 24 * 3600.0) is False, (
        "dropped after a week"
    )


def keypair() -> tuple[Ed25519PrivateKey, str]:
    key = Ed25519PrivateKey.generate()
    return key, _public(key)


def test_only_devices_cross_signed_by_their_owner_count() -> None:
    master, master_pub = keypair()
    ssk, ssk_pub = keypair()
    master_obj = {
        "user_id": USER,
        "usage": ["master"],
        "keys": {f"ed25519:{master_pub}": master_pub},
    }
    ssk_obj = sign_json(
        {"user_id": USER, "usage": ["self_signing"], "keys": {f"ed25519:{ssk_pub}": ssk_pub}},
        USER,
        master,
    )
    signed = sign_json(
        {"user_id": USER, "device_id": "HAND1", "keys": {"ed25519:HAND1": "x"}}, USER, ssk
    )
    unsigned = {"user_id": USER, "device_id": "ROGUE", "keys": {"ed25519:ROGUE": "y"}}
    query = {
        "master_keys": {USER: master_obj},
        "self_signing_keys": {USER: ssk_obj},
        "device_keys": {USER: {"HAND1": signed, "ROGUE": unsigned}},
    }
    assert list(history.cross_signed_devices(query, USER)) == ["HAND1"]
    other, _ = keypair()
    forged = {
        **query,
        "self_signing_keys": {USER: sign_json(dict(ssk_obj, signatures={}), USER, other)},
    }
    assert history.cross_signed_devices(forged, USER) == {}, (
        "a self-signing key the master did not sign"
    )
    assert history.cross_signed_devices({"device_keys": {USER: {"HAND1": signed}}}, USER) == {}


def sessions(room: str, n: int) -> list[InboundGroupSession]:
    out = []
    for _ in range(n):
        outbound = OutboundGroupSession()
        out.append(InboundGroupSession(outbound.session_key, "ed-sender", "curve-sender", room))
    return out


def test_bundle_entries_share_flagged_sessions_and_withhold_the_rest(tmp_path: Path) -> None:
    client, store = installed(tmp_path)
    olm = client.olm
    flagged, unflagged = sessions("!r", 2), sessions("!r", 1)
    olm.inbound_group_store = flagged + unflagged + sessions("!other", 1)
    for s in flagged:
        store.set_flag("!r", s.id, True)
    keys, withheld = history._bundle_entries(olm, store, "!r")
    assert sorted(k["session_id"] for k in keys) == sorted(s.id for s in flagged)
    assert [w["session_id"] for w in withheld] == [unflagged[0].id]
    assert withheld[0]["code"] == "m.history_not_shared"
    assert all(
        k["room_id"] == "!r" and k["sender_claimed_keys"] == {"ed25519": "ed-sender"} for k in keys
    )


def test_importing_takes_only_this_rooms_keys(tmp_path: Path) -> None:
    client, _ = installed(tmp_path)
    olm = client.olm

    class Store(list):  # type: ignore[type-arg]
        def add(self, session: InboundGroupSession) -> bool:
            self.append(session)
            return True

    olm.inbound_group_store = Store()
    source = sessions("!r", 1)[0]
    good = {
        "algorithm": history.MEGOLM,
        "room_id": "!r",
        "sender_key": "curve-sender",
        "sender_claimed_keys": {"ed25519": "ed-sender"},
        "session_key": source.export_session(0),
    }
    parsed = {
        "room_keys": [
            good,
            {**good, "room_id": "!other"},
            {**good, "algorithm": "m.olm"},
            {**good, "session_key": "garbage"},
            "not a key",
        ]
    }
    assert history._import_keys(olm, "!r", parsed, "curve-sharer") == 1
    imported = olm.inbound_group_store[0]
    assert imported.id == source.id and imported.room_id == "!r"
    assert imported.forwarding_chain == ["curve-sharer"], "who shared it is kept"
    assert history._import_keys(olm, "!r", {"room_keys": "nope"}, "c") == 0
    assert history._import_keys(olm, "!r", [], "c") == 0


def test_recipients_and_sharers_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MATRIX_MCP_SHARE_HISTORY_TO", raising=False)
    assert history.share_recipients() is None
    monkeypatch.setenv("MATRIX_MCP_SHARE_HISTORY_TO", r"@cc-.*:example\.org")
    pattern = history.share_recipients()
    assert (
        pattern is not None and pattern.fullmatch(USER) and not pattern.fullmatch("@mk:example.org")
    )
    monkeypatch.setenv("MATRIX_MCP_HISTORY_FROM", " @cc-spawner:x , ")
    assert history.trusted_sharers() == frozenset({"@cc-spawner:x"})


def test_share_history_refuses_outside_its_recipients(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MATRIX_MCP_SHARE_HISTORY_TO", r"@cc-.*:x")
    result = asyncio.run(
        history.share_history(FakeClient(), FakeHTTP("shared"), "!r", "@mk:x", ["D"])
    )  # type: ignore[arg-type]
    assert result["shared"] is False and "not a user" in result["reason"]
    monkeypatch.delenv("MATRIX_MCP_SHARE_HISTORY_TO")
    assert (
        asyncio.run(history.share_history(FakeClient(), FakeHTTP("shared"), "!r", USER, ["D"]))[
            "shared"
        ]
        is False
    )  # type: ignore[arg-type]


def test_share_history_refuses_unshared_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MATRIX_MCP_SHARE_HISTORY_TO", r"@cc-.*:example\.org")
    client, _ = installed(tmp_path)
    for visibility in ("joined", "invited"):
        result = asyncio.run(history.share_history(client, FakeHTTP(visibility), "!r", USER, ["D"]))  # type: ignore[arg-type]
        assert result == {
            "shared": False,
            "reason": f"the room's history visibility is {visibility}, not shared",
        }
    assert json.loads(json.dumps(history.SHAREABLE and sorted(history.SHAREABLE))) == [
        "shared",
        "world_readable",
    ]
