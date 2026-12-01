"""`matrix-mcp serve` over stdio: the MCP server, plus MCPL when the host negotiates it."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import TYPE_CHECKING, Any

import anyio

from matrix_mcp.config import MatrixMCPConfig
from matrix_mcp.e2ee import MatrixE2EE
from matrix_mcp.matrix_client import NioMatrixDriver
from matrix_mcp.mcpl.handlers import ChannelHandlers
from matrix_mcp.mcpl.incoming import as_dict
from matrix_mcp.mcpl.listener import MatrixListener, save_attachment
from matrix_mcp.mcpl.policy import INCOMING, Grant, manifest, speaks_0_5
from matrix_mcp.mcpl.protocol import McplConnection, run_fastmcp_stdio
from matrix_mcp.mcpl.settings import ListenerSettings

if TYPE_CHECKING:
    from anyio.abc import TaskGroup
    from fastmcp import FastMCP

_LOGGER = logging.getLogger(__name__)
POLICY_WAIT_SECONDS = 20.0
CONFIG_WAIT_SECONDS = 300.0


def configure_logging() -> None:
    """Our own INFO lines to stderr; libraries stay at WARNING (no URLs, no event bodies)."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    package = logging.getLogger("matrix_mcp")
    package.addHandler(handler)
    package.setLevel(os.environ.get("MATRIX_MCP_LOG_LEVEL", "INFO").upper())
    package.propagate = False


def register_save_media(mcp: FastMCP, settings: ListenerSettings) -> None:
    """matrix_save_media: an attachment to a file in the workspace, instead of base64."""
    directory = settings.attachment_dir
    if directory is None:
        return

    async def matrix_save_media(room_id: str, event_id: str) -> dict[str, Any]:
        """Save a message's attachment (decrypted if needed) under the attachment directory.

        Returns the file path, size and type; the content stays out of the conversation.
        """
        driver = NioMatrixDriver(MatrixMCPConfig.load())
        try:
            attachment = await driver.events.attachment(room_id, event_id)
            data, served_type = await driver.media.download_bytes(
                attachment.url, attachment=attachment, max_bytes=settings.attachment_max_bytes
            )
            raw = await driver.events._fetch_event(room_id, event_id)  # noqa: SLF001
        finally:
            await driver.aclose()
        content = as_dict(raw.get("content"))
        filename = str(content.get("filename") or content.get("body") or "attachment")
        mimetype = attachment.mimetype or served_type
        path = save_attachment(directory, room_id, event_id, filename, mimetype, data)
        return {"path": str(path), "size": len(data), "content_type": mimetype}

    mcp.tool(matrix_save_media, annotations={"readOnlyHint": False, "destructiveHint": False})


def register_share_history(mcp: FastMCP) -> None:
    """matrix_share_room_history (MSC4268), only where MATRIX_MCP_SHARE_HISTORY_TO is set."""
    from matrix_mcp import history  # noqa: PLC0415
    from matrix_mcp.e2ee import MatrixE2EE, shared_session  # noqa: PLC0415
    from matrix_mcp.matrix_http import MatrixHTTP  # noqa: PLC0415

    if history.share_recipients() is None:
        return

    async def matrix_share_room_history(
        room_id: str, user_id: str, device_ids: list[str]
    ) -> dict[str, Any]:
        """Share the room's earlier messages with new member devices (an encrypted key bundle).

        Only keys whose senders shared history, only while the room's history is shared, only
        to the given devices if they are cross-signed by their owner, and only for users this
        server may share with (MATRIX_MCP_SHARE_HISTORY_TO).
        """
        config = MatrixMCPConfig.load()
        http = MatrixHTTP(config)
        owner = shared_session()
        crypto = owner or MatrixE2EE(config)
        try:
            client = await crypto.session()
            return await history.share_history(client, http, room_id, user_id, device_ids)
        finally:
            if owner is None:
                await crypto.aclose()

    mcp.tool(
        matrix_share_room_history, annotations={"readOnlyHint": False, "destructiveHint": False}
    )


def restrict_tools(mcp: FastMCP, allowed: str | None) -> list[str]:
    """MATRIX_MCP_TOOLS: a comma-separated allowlist of tool names; every other tool is removed.

    Unset or empty keeps every tool. An allowlist (not a denylist) so that a tool added upstream
    never appears silently. Returns the names removed.
    """
    names = {item.strip() for item in (allowed or "").split(",") if item.strip()}
    if not names:
        return []
    present = [tool.name for tool in anyio.run(mcp.list_tools)]
    unknown = names - set(present)
    if unknown:
        _LOGGER.warning("MATRIX_MCP_TOOLS names unknown tools: %s", ", ".join(sorted(unknown)))
    removed = [name for name in present if name not in names]
    for name in removed:
        mcp.local_provider.remove_tool(name)
    _LOGGER.info("tools restricted to %d of %d", len(present) - len(removed), len(present))
    return removed


async def _wait_for_config(timeout: float = CONFIG_WAIT_SECONDS) -> MatrixMCPConfig:
    """The credentials may be rendered by a secrets agent a little after the host starts us."""
    deadline = anyio.current_time() + timeout
    while True:
        try:
            return MatrixMCPConfig.load()
        except (OSError, ValueError):
            if anyio.current_time() >= deadline:
                raise
            _LOGGER.info("waiting for the Matrix config file")
            await anyio.sleep(5)


def build(mcp: FastMCP) -> tuple[McplConnection, Any]:
    connection = McplConnection()
    grant = Grant()

    async def feature_sets(params: dict[str, Any], is_request: bool) -> Any:  # noqa: FBT001
        return grant.apply(params, is_request=is_request)

    async def get_manifest(_params: dict[str, Any], _is_request: bool) -> Any:  # noqa: FBT001
        return manifest()

    connection.handle("featureSets/update", feature_sets)
    connection.handle("mcpl/manifest", get_manifest)

    async def on_ready(conn: McplConnection, _tg: TaskGroup) -> None:
        if speaks_0_5(conn.host_capabilities):
            try:
                await asyncio.wait_for(grant.ready.wait(), POLICY_WAIT_SECONDS)
            except TimeoutError:
                _LOGGER.warning("no featureSets/update from the host; MCP tools only")
                return
        else:
            grant.assume_legacy()
        if not grant.allows(INCOMING):
            _LOGGER.warning("matrix.messaging is not granted; MCP tools only")
            return
        config = await _wait_for_config()
        listener = MatrixListener(
            config, ListenerSettings.from_env(), conn, grant, MatrixE2EE(config, catch_up=False)
        )
        ChannelHandlers(listener, grant).install(conn)
        await listener.run()

    del mcp
    return connection, on_ready


def serve_stdio() -> None:
    from matrix_mcp.mcp_server import create_mcp_server  # noqa: PLC0415

    configure_logging()
    mcp = create_mcp_server()
    register_save_media(mcp, ListenerSettings.from_env())
    register_share_history(mcp)
    restrict_tools(mcp, os.environ.get("MATRIX_MCP_TOOLS"))
    connection, on_ready = build(mcp)
    anyio.run(run_fastmcp_stdio, mcp, connection, manifest(), on_ready)
