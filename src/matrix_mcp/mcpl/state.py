"""The listener's durable state: the sync token and the little it must remember across restarts."""

from __future__ import annotations

import contextlib
import json
import logging
import os
from collections import deque
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

_LOGGER = logging.getLogger(__name__)
_DELIVERED_KEEP = 2000
_OWN_KEEP = 1000


class ListenerState:
    """Saved atomically as JSON (0600) after every processed sync batch."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.since: str | None = None
        self.delivered: deque[str] = deque(maxlen=_DELIVERED_KEEP)
        self.own_events: deque[str] = deque(maxlen=_OWN_KEEP)
        self.direct_rooms: set[str] = set()
        self.ignored_invites: dict[str, str] = {}

    @classmethod
    def load(cls, path: Path) -> ListenerState:
        state = cls(path)
        try:
            data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return state
        except (OSError, ValueError):
            # A damaged file must not stop the listener; it restarts from a quiet baseline.
            _LOGGER.warning("listener state %s is unreadable; starting from a new baseline", path)
            return state
        since = data.get("since")
        state.since = since if isinstance(since, str) else None
        state.delivered.extend(str(e) for e in data.get("delivered") or [])
        state.own_events.extend(str(e) for e in data.get("own_events") or [])
        state.direct_rooms = {str(r) for r in data.get("direct_rooms") or []}
        invites = data.get("ignored_invites")
        state.ignored_invites = (
            {str(k): str(v) for k, v in invites.items()} if isinstance(invites, dict) else {}
        )
        return state

    def was_delivered(self, event_id: str) -> bool:
        return event_id in self.delivered

    def note_delivered(self, event_id: str) -> None:
        if event_id not in self.delivered:
            self.delivered.append(event_id)

    def note_own(self, event_id: str) -> None:
        if event_id not in self.own_events:
            self.own_events.append(event_id)

    def is_own(self, event_id: str | None) -> bool:
        return event_id is not None and event_id in self.own_events

    def save(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = {
            "since": self.since,
            "delivered": list(self.delivered),
            "own_events": list(self.own_events),
            "direct_rooms": sorted(self.direct_rooms),
            "ignored_invites": self.ignored_invites,
        }
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle)
                handle.flush()
                os.fsync(handle.fileno())
            tmp.replace(self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
