from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from fastmcp import Client

from matrix_mcp.matrix_client import MatrixEvent, MatrixRoom
from matrix_mcp.matrix_media import UploadedMedia
from matrix_mcp.mcp_server import MatrixMCPTools, create_mcp_server

if TYPE_CHECKING:
    from pathlib import Path

    from matrix_mcp.mcp_server import MatrixMCPClient


class FakeMatrixClient:
    def __init__(self) -> None:
        self.sent: list[tuple[str | int, str, str | int | None, list[str] | None]] = []
        self.files: list[tuple[str | int, str, str | int | None, str | None, str | None]] = []

    async def whoami(self) -> dict[str, str | None]:
        return {"user_id": "@alice:example.com", "device_id": "CLAUDECODE"}

    async def list_rooms(self) -> list[MatrixRoom]:
        return [MatrixRoom(room_id="!mind:example.com", name="Mind")]

    async def read_room_recent(self, room_id: str | int, *, limit: int = 20) -> list[MatrixEvent]:
        assert room_id == "!mind:example.com"
        assert limit == 5
        return [
            MatrixEvent(
                event_id="$event",
                sender="@alice:example.com",
                timestamp_ms=123,
                body="hello",
                thread_id=None,
            ),
        ]

    async def read_thread(
        self, room_id: str | int, thread_id: str | int, *, limit: int = 50
    ) -> list[MatrixEvent]:
        assert room_id == "!mind:example.com"
        assert thread_id == "$root"
        assert limit == 25
        return [
            MatrixEvent(
                event_id="$root",
                sender="@alice:example.com",
                timestamp_ms=100,
                body="root",
                thread_id=None,
            ),
            MatrixEvent(
                event_id="$reply",
                sender="@bob:example.com",
                timestamp_ms=200,
                body="reply",
                thread_id="$root",
            ),
        ]

    async def send_message(
        self,
        room_id: str | int,
        body: str,
        *,
        thread_id: str | int | None = None,
        mentions: list[str] | None = None,
    ) -> str:
        self.sent.append((room_id, body, thread_id, mentions))
        return "$sent"

    async def send_file(
        self,
        room_id: str | int,
        file_path: str,
        *,
        thread_id: str | int | None = None,
        filename: str | None = None,
        content_type: str | None = None,
    ) -> str:
        self.files.append((room_id, file_path, thread_id, filename, content_type))
        return "$file"


@pytest.mark.asyncio
async def test_tools_return_pydantic_models() -> None:
    matrix = FakeMatrixClient()
    tools = MatrixMCPTools(client_factory=lambda: cast("MatrixMCPClient", matrix))

    assert await tools.matrix_whoami() == {
        "user_id": "@alice:example.com",
        "device_id": "CLAUDECODE",
    }
    assert await tools.matrix_list_rooms() == [MatrixRoom(room_id="!mind:example.com", name="Mind")]
    assert await tools.matrix_read_room_recent("!mind:example.com", limit=5) == [
        MatrixEvent(
            event_id="$event",
            sender="@alice:example.com",
            timestamp_ms=123,
            body="hello",
            thread_id=None,
        ),
    ]
    assert await tools.matrix_read_thread("!mind:example.com", "$root", limit=25) == [
        MatrixEvent(
            event_id="$root",
            sender="@alice:example.com",
            timestamp_ms=100,
            body="root",
            thread_id=None,
        ),
        MatrixEvent(
            event_id="$reply",
            sender="@bob:example.com",
            timestamp_ms=200,
            body="reply",
            thread_id="$root",
        ),
    ]
    assert await tools.matrix_send_message("!mind:example.com", "hi", thread_id="$root") == {
        "event_id": "$sent"
    }
    assert matrix.sent == [("!mind:example.com", "hi", "$root", None)]


@pytest.mark.asyncio
async def test_every_stdio_tool_declares_whether_it_writes() -> None:
    async with Client(create_mcp_server()) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    for name in (
        "matrix_whoami",
        "matrix_list_rooms",
        "matrix_read_room_recent",
        "matrix_read_thread",
    ):
        assert tools[name].annotations is not None
        assert tools[name].annotations.readOnlyHint is True
    send = tools["matrix_send_message"].annotations
    assert send is not None
    assert send.readOnlyHint is False
    assert send.destructiveHint is False
    for tool in tools.values():
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is not None, tool.name


@pytest.mark.asyncio
async def test_list_rooms_passes_sort_only_when_requested() -> None:
    calls: list[dict[str, object]] = []

    class SortingClient(FakeMatrixClient):
        async def list_rooms(self, **kwargs: object) -> list[MatrixRoom]:
            calls.append(kwargs)
            return []

    tools = MatrixMCPTools(client_factory=lambda: cast("MatrixMCPClient", SortingClient()))
    await tools.matrix_list_rooms()
    await tools.matrix_list_rooms(sort="activity")
    assert calls == [{}, {"sort": "activity"}]


@pytest.mark.asyncio
async def test_registered_stdio_tool_dispatches_explicit_mentions() -> None:
    matrix = FakeMatrixClient()
    server = create_mcp_server(client_factory=lambda: cast("MatrixMCPClient", matrix))

    async with Client(server) as client:
        result = await client.call_tool(
            "matrix_send_message",
            {
                "room_id": "!mind:example.com",
                "body": "hi",
                "thread_id": "$root",
                "mentions": ["@alice:example.com", "@helper:example.com"],
            },
        )

    assert result.data == {"event_id": "$sent"}
    assert matrix.sent == [
        (
            "!mind:example.com",
            "hi",
            "$root",
            ["@alice:example.com", "@helper:example.com"],
        )
    ]


@pytest.mark.asyncio
async def test_file_tools_send_room_and_thread_attachments() -> None:
    matrix = FakeMatrixClient()
    tools = MatrixMCPTools(client_factory=lambda: cast("MatrixMCPClient", matrix))

    report_path = "workspace/report.txt"
    thread_report_path = "workspace/thread-report.txt"

    assert await tools.matrix_send_message(
        "!mind:example.com",
        file_path=report_path,
        filename="report.txt",
        content_type="text/plain",
    ) == {"event_id": "$file"}
    assert await tools.matrix_send_message(
        "!mind:example.com",
        thread_id="$root",
        file_path=thread_report_path,
        filename="thread-report.txt",
        content_type="text/plain",
    ) == {"event_id": "$file"}
    assert matrix.files == [
        ("!mind:example.com", report_path, None, "report.txt", "text/plain"),
        ("!mind:example.com", thread_report_path, "$root", "thread-report.txt", "text/plain"),
    ]


@pytest.mark.asyncio
async def test_send_message_requires_text_or_attachment() -> None:
    matrix = FakeMatrixClient()
    tools = MatrixMCPTools(client_factory=lambda: cast("MatrixMCPClient", matrix))

    with pytest.raises(ValueError, match="body or file_path"):
        await tools.matrix_send_message("!mind:example.com")


@pytest.mark.asyncio
async def test_file_send_rejects_mentions_before_creating_client() -> None:
    created = False

    def client_factory() -> FakeMatrixClient:
        nonlocal created
        created = True
        return FakeMatrixClient()

    tools = MatrixMCPTools(client_factory=lambda: cast("MatrixMCPClient", client_factory()))

    with pytest.raises(ValueError, match=r"mentions.*text messages"):
        await tools.matrix_send_message(
            "!mind:example.com",
            file_path="workspace/report.txt",
            mentions=["@alice:example.com"],
        )

    assert not created


class FakeAvatarMedia:
    def __init__(self) -> None:
        self.uploads: list[tuple[bytes, str, str]] = []

    async def upload_bytes(self, data: bytes, filename: str, *, content_type: str) -> UploadedMedia:
        self.uploads.append((data, filename, content_type))
        return UploadedMedia(
            content_uri="mxc://example.com/avatar",
            filename=filename,
            content_type=content_type,
            size=len(data),
        )


class FakeAvatarClient(FakeMatrixClient):
    def __init__(self) -> None:
        super().__init__()
        self.media = FakeAvatarMedia()
        self.avatars: list[tuple[str | int, str]] = []

    async def set_room_avatar(self, room_id: str | int, avatar_url: str) -> str:
        self.avatars.append((room_id, avatar_url))
        return "$avatar"


@pytest.mark.asyncio
async def test_room_avatar_from_a_local_image_is_uploaded_then_set(tmp_path: Path) -> None:
    matrix = FakeAvatarClient()
    tools = MatrixMCPTools(client_factory=lambda: cast("MatrixMCPClient", matrix))
    image = tmp_path / "Logo.PNG"
    image.write_bytes(b"\x89PNG fake")

    assert await tools.matrix_set_room_avatar("!mind:example.com", file_path=str(image)) == {
        "event_id": "$avatar"
    }
    assert matrix.media.uploads == [(b"\x89PNG fake", "Logo.PNG", "image/png")]
    assert matrix.avatars == [("!mind:example.com", "mxc://example.com/avatar")]


@pytest.mark.asyncio
async def test_room_avatar_refuses_ambiguous_or_unsuitable_input(tmp_path: Path) -> None:
    matrix = FakeAvatarClient()
    tools = MatrixMCPTools(client_factory=lambda: cast("MatrixMCPClient", matrix))
    with pytest.raises(ValueError, match="exactly one"):
        await tools.matrix_set_room_avatar("!mind:example.com")
    with pytest.raises(ValueError, match="exactly one"):
        await tools.matrix_set_room_avatar(
            "!mind:example.com", "mxc://a/b", str(tmp_path / "a.png")
        )
    with pytest.raises(ValueError, match=r"\.png"):
        await tools.matrix_set_room_avatar("!mind:example.com", file_path=str(tmp_path / "a.txt"))
    with pytest.raises(ValueError, match="Cannot read"):
        await tools.matrix_set_room_avatar("!mind:example.com", file_path=str(tmp_path / "no.png"))
    big = tmp_path / "big.jpg"
    big.write_bytes(b"\0" * (5 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="at most 5 MiB"):
        await tools.matrix_set_room_avatar("!mind:example.com", file_path=str(big))
    assert matrix.media.uploads == []
    assert matrix.avatars == []
