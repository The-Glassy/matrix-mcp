"""The MCPL side of the stdio transport.

Each line from the host is classified: MCPL methods go to this module's handlers, responses to
our own requests resolve their futures, and everything else is standard MCP for FastMCP. Our
frames go through FastMCP's own write stream, so one writer serializes all of stdout.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import sys
from contextlib import asynccontextmanager
from io import TextIOWrapper
from typing import TYPE_CHECKING, Any, cast

import anyio
from mcp import types
from mcp.server.lowlevel import NotificationOptions
from mcp.shared.message import SessionMessage

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from anyio.abc import TaskGroup
    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
    from fastmcp import FastMCP

    Handler = Callable[[dict[str, Any], bool], Awaitable[Any]]
    ReadyHook = Callable[["McplConnection", TaskGroup], Awaitable[None]]

_LOGGER = logging.getLogger(__name__)

# Host -> server methods this server answers itself; every other method is standard MCP.
INBOUND_METHODS = frozenset(
    {
        "channels/list",
        "channels/open",
        "channels/close",
        "channels/publish",
        "channels/typing",
        "featureSets/update",
        "mcpl/manifest",
    }
)
METHOD_NOT_FOUND = -32601
INTERNAL_ERROR = -32603
DEFAULT_REQUEST_TIMEOUT = 30.0


class McplError(RuntimeError):
    """The host answered one of our requests with a JSON-RPC error."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"MCPL error {code}: {message}")
        self.code = code


class McplConnection:
    """One host connection: inbound handlers, outbound requests, the host's MCPL capabilities."""

    def __init__(self) -> None:
        self.host_capabilities: dict[str, Any] | None = None
        self._handlers: dict[str, Handler] = {}
        self._pending: dict[str, asyncio.Future[Any]] = {}
        # String ids never collide with the integer ids of FastMCP's own server requests.
        self._ids = (f"mcpl-{n}" for n in itertools.count(1))
        self._write: MemoryObjectSendStream[SessionMessage] | None = None

    @property
    def negotiated(self) -> bool:
        return isinstance(self.host_capabilities, dict)

    def handle(self, method: str, handler: Handler) -> None:
        """Register `handler(params, is_request)` for an inbound MCPL method."""
        self._handlers[method] = handler

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send(types.JSONRPCNotification(jsonrpc="2.0", method=method, params=params))

    async def request(
        self, method: str, params: dict[str, Any], *, timeout: float = DEFAULT_REQUEST_TIMEOUT
    ) -> Any:
        msg_id = next(self._ids)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = future
        try:
            await self._send(
                types.JSONRPCRequest(jsonrpc="2.0", id=msg_id, method=method, params=params)
            )
            async with asyncio.timeout(timeout):
                return await future
        finally:
            self._pending.pop(msg_id, None)

    async def _send(self, message: Any) -> None:
        if self._write is None:
            msg = "MCPL connection is not running"
            raise RuntimeError(msg)
        await self._write.send(SessionMessage(types.JSONRPCMessage(message)))

    def _resolve(self, raw: dict[str, Any]) -> bool:
        raw_id = raw.get("id")
        future = self._pending.get(raw_id) if isinstance(raw_id, str) else None
        if future is None:
            return False
        if not future.done():
            if "error" in raw:
                error = raw["error"] if isinstance(raw["error"], dict) else {}
                future.set_exception(
                    McplError(int(error.get("code", -32000)), str(error.get("message", "")))
                )
            else:
                future.set_result(raw.get("result"))
        return True

    async def _dispatch(self, raw: dict[str, Any]) -> None:
        method = raw["method"]
        msg_id = raw.get("id")
        is_request = "id" in raw
        params: dict[str, Any] = raw["params"] if isinstance(raw.get("params"), dict) else {}
        handler = self._handlers.get(method)
        if handler is None:
            if is_request:
                await self._error(msg_id, METHOD_NOT_FOUND, f"Method not found: {method}")
            return
        try:
            result = await handler(params, is_request)
        except Exception as exc:
            _LOGGER.exception("MCPL handler %s failed", method)
            if is_request:
                await self._error(msg_id, INTERNAL_ERROR, str(exc) or type(exc).__name__)
            return
        if is_request:
            await self._send(
                types.JSONRPCResponse(
                    jsonrpc="2.0",
                    id=cast("str | int", msg_id),
                    result=cast("dict[str, Any]", result or {}),
                )
            )

    async def _error(self, msg_id: Any, code: int, message: str) -> None:
        await self._send(
            types.JSONRPCError(
                jsonrpc="2.0", id=msg_id, error=types.ErrorData(code=code, message=message)
            )
        )


@asynccontextmanager
async def mcpl_stdio(
    connection: McplConnection,
    on_ready: ReadyHook,
    *,
    stdin: anyio.AsyncFile[str] | None = None,
    stdout: anyio.AsyncFile[str] | None = None,
) -> AsyncIterator[
    tuple[
        MemoryObjectReceiveStream[SessionMessage | Exception],
        MemoryObjectSendStream[SessionMessage],
    ]
]:
    """Like mcp.server.stdio.stdio_server, with MCPL frames taken out of the MCP stream."""
    stdin = stdin or anyio.wrap_file(
        TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    )
    stdout = stdout or anyio.wrap_file(TextIOWrapper(sys.stdout.buffer, encoding="utf-8"))
    read_writer, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write_stream, write_reader = anyio.create_memory_object_stream[SessionMessage](0)
    connection._write = write_stream  # noqa: SLF001 - The connection owns this stream.

    async def reader(tg: TaskGroup) -> None:
        async with read_writer:
            async for line in stdin:
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError as exc:
                    await read_writer.send(exc)
                    continue
                method = raw.get("method") if isinstance(raw, dict) else None
                if method == "initialize":
                    _note_host(connection, raw)
                elif method == "notifications/initialized" and connection.negotiated:
                    tg.start_soon(_run_ready, on_ready, connection, tg)
                if method in INBOUND_METHODS:
                    # Handlers may await the host (or Matrix); never block the read loop.
                    tg.start_soon(connection._dispatch, raw)  # noqa: SLF001
                    continue
                if method is None and isinstance(raw, dict) and connection._resolve(raw):  # noqa: SLF001
                    continue
                try:
                    await read_writer.send(SessionMessage(types.JSONRPCMessage.model_validate(raw)))
                except Exception as exc:  # noqa: BLE001 - FastMCP reports invalid frames.
                    await read_writer.send(exc)

    async def writer() -> None:
        async with write_reader:
            async for message in write_reader:
                await stdout.write(
                    message.message.model_dump_json(by_alias=True, exclude_none=True) + "\n"
                )
                await stdout.flush()

    async with anyio.create_task_group() as tg:
        tg.start_soon(reader, tg)
        tg.start_soon(writer)
        try:
            yield read_stream, write_stream
        finally:
            connection._write = None  # noqa: SLF001
            # stdin closed and FastMCP returned: stop the listener and every other task.
            tg.cancel_scope.cancel()


def _note_host(connection: McplConnection, raw: dict[str, Any]) -> None:
    params = raw.get("params")
    capabilities = params.get("capabilities") if isinstance(params, dict) else None
    experimental = capabilities.get("experimental") if isinstance(capabilities, dict) else None
    mcpl = experimental.get("mcpl") if isinstance(experimental, dict) else None
    connection.host_capabilities = mcpl if isinstance(mcpl, dict) else None
    if isinstance(mcpl, dict):
        _LOGGER.info("host speaks MCPL %s", mcpl.get("version"))


async def _run_ready(hook: ReadyHook, connection: McplConnection, tg: TaskGroup) -> None:
    try:
        await hook(connection, tg)
    except Exception:
        _LOGGER.exception("MCPL startup failed; MCP tools keep working")


async def run_fastmcp_stdio(
    mcp: FastMCP,
    connection: McplConnection,
    manifest: dict[str, Any],
    on_ready: ReadyHook,
) -> None:
    """FastMCP's run_stdio_async with the MCPL transport and `experimental.mcpl` advertised."""
    from fastmcp.server.context import reset_transport, set_transport  # noqa: PLC0415

    token = set_transport("stdio")
    try:
        async with mcp._lifespan_manager(), mcpl_stdio(connection, on_ready) as (read, write):  # noqa: SLF001
            server = mcp._mcp_server  # noqa: SLF001
            await server.run(
                read,
                write,
                server.create_initialization_options(
                    notification_options=NotificationOptions(tools_changed=True),
                    experimental_capabilities={"mcpl": manifest},
                ),
            )
    finally:
        reset_transport(token)
