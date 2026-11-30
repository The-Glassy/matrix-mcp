"""The negotiated grant (MCPL 0.5 sections 5.3, 5.4, 6.7) and the server manifest.

Until the host's initial `featureSets/update` Request is answered nothing privileged runs; then
`effectiveCapabilities` is the only allowlist. A Notification may only narrow. Nothing this
server advertises widens its own grant.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from matrix_mcp.mcpl import MCPL_VERSION

_LOGGER = logging.getLogger(__name__)

FEATURE_SET = "matrix.messaging"
REGISTER = "channels.register"
PUBLISH = "channels.publish"
INCOMING = "channels.incoming"
LIFECYCLE = "channels.lifecycle"
TYPING = "channels.typing"
USES = ("tools", REGISTER, PUBLISH, INCOMING, LIFECYCLE, TYPING)


def manifest() -> dict[str, Any]:
    """The `experimental.mcpl` object of our initialize result (fixed for the connection)."""
    return {
        "version": MCPL_VERSION,
        "pushEvents": False,
        "channels": {
            "register": True,
            "publish": True,
            "incoming": True,
            "lifecycle": True,
            "typing": True,
            "streaming": False,
            "acknowledge": False,
        },
        "featureSets": {
            FEATURE_SET: {
                "description": (
                    "Matrix rooms the account has joined as channels: new messages arrive as "
                    "channels/incoming, channels/publish posts Markdown, typing indicator."
                ),
                "uses": list(USES),
            }
        },
    }


def speaks_0_5(host_capabilities: dict[str, Any] | None) -> bool:
    version = (host_capabilities or {}).get("version")
    if not isinstance(version, str):
        return False
    parts = version.split(".")
    try:
        major, minor = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        return False
    return (major, minor) >= (0, 5)


class Grant:
    """Fail-closed view of what the host allows on this connection."""

    def __init__(self) -> None:
        self.received = False
        self.capabilities: frozenset[str] = frozenset()
        self.enabled = False
        self.ready = asyncio.Event()

    def allows(self, capability: str) -> bool:
        return self.enabled and self.received and capability in self.capabilities

    def assume_legacy(self) -> None:
        """A pre-0.5 host has no policy exchange: it gets the whole advertised set."""
        self.received = True
        self.capabilities = frozenset(USES)
        self.enabled = True
        self.ready.set()

    def apply(self, params: dict[str, Any], *, is_request: bool) -> dict[str, Any] | None:
        if not is_request:
            if self.received and FEATURE_SET in (params.get("disabled") or []):
                self.enabled = False
                _LOGGER.info("featureSets/update notification disabled %s", FEATURE_SET)
            return None
        effective = params.get("effectiveCapabilities")
        denied = {c for c in params.get("deniedCapabilities") or [] if isinstance(c, str)}
        if not isinstance(effective, list) or not all(isinstance(c, str) for c in effective):
            return self._refuse("featureSets/update has no usable effectiveCapabilities array")
        if set(effective) & denied:
            return self._refuse("a capability is both effective and denied")
        self.capabilities = frozenset(str(c) for c in effective)
        self.received = True
        missing = [c for c in USES if c not in self.capabilities]
        selected = params.get("enabled")
        self.enabled = (
            not missing
            and FEATURE_SET not in (params.get("disabled") or [])
            and (not isinstance(selected, list) or FEATURE_SET in selected)
        )
        self.ready.set()
        _LOGGER.info(
            "featureSets/update: %s %s", FEATURE_SET, "enabled" if self.enabled else "DISABLED"
        )
        receipt: dict[str, Any] = {"accepted": True, "unavailableFeatures": []}
        if not self.enabled:
            receipt["mode"] = "degraded"
            receipt["unavailableFeatures"].append(
                {"featureSet": FEATURE_SET, "missingCapabilities": missing, "effect": "disabled"}
            )
        return receipt

    def _refuse(self, reason: str) -> dict[str, Any]:
        self.received = False
        self.enabled = False
        self.capabilities = frozenset()
        self.ready.set()
        _LOGGER.warning("featureSets/update refused: %s", reason)
        return {"accepted": False, "fallback": "mcp-only", "reason": reason}
