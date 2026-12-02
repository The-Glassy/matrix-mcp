"""Listener settings, from the environment (all optional)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ATTACHMENT_MAX_BYTES = 25 * 1024 * 1024
DEFAULT_INLINE_IMAGE_MAX_BYTES = 3_500_000  # base64 stays under the model's 5 MB image limit


def _ids(value: str | None) -> frozenset[str]:
    return frozenset(item.strip() for item in (value or "").split(",") if item.strip())


def _int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    return int(value) if value else default


@dataclass(frozen=True)
class ListenerSettings:
    # Invitations are accepted only from these users; others are logged and left pending.
    invite_from: frozenset[str] = frozenset()
    state_dir: Path | None = None
    # Attachments of incoming messages are saved below <attachment_dir>/<room>/.
    attachment_dir: Path | None = None
    attachment_max_bytes: int = DEFAULT_ATTACHMENT_MAX_BYTES
    inline_image_max_bytes: int = DEFAULT_INLINE_IMAGE_MAX_BYTES
    # Senders whose messages are tagged chat:from-bot (full-match regex on the user ID).
    bot_users: re.Pattern[str] | None = None
    # Optional OpenAI-compatible transcription for incoming voice messages.
    transcribe_url: str | None = None
    transcribe_model: str = "whisper-1"
    transcribe_timeout: float = 120.0
    transcribe_prompt_file: Path | None = None
    sync_timeout_ms: int = 30_000
    # Also pass each message's own text, HTML and intentional mentions in its metadata (for a
    # program host such as a command bot, which parses them; a model host reads the text block).
    raw_content: bool = False
    # After this many consecutive messages from bots (bot_users, or us) in a room without a
    # person writing, further bot messages arrive without waking (ambient); 0 = no limit.
    bot_chain_limit: int = 0

    @classmethod
    def from_env(cls) -> ListenerSettings:
        env = os.environ
        state_dir = env.get("MATRIX_MCPL_STATE_DIR")
        attachment_dir = env.get("MATRIX_MCPL_ATTACHMENT_DIR")
        bot_users = env.get("MATRIX_MCPL_BOT_USERS")
        prompt_file = env.get("MATRIX_MCPL_TRANSCRIBE_PROMPT_FILE")
        return cls(
            invite_from=_ids(env.get("MATRIX_MCPL_INVITE_FROM")),
            state_dir=Path(state_dir) if state_dir else None,
            attachment_dir=Path(attachment_dir) if attachment_dir else None,
            attachment_max_bytes=_int(
                "MATRIX_MCPL_ATTACHMENT_MAX_BYTES", DEFAULT_ATTACHMENT_MAX_BYTES
            ),
            inline_image_max_bytes=_int(
                "MATRIX_MCPL_INLINE_IMAGE_MAX_BYTES", DEFAULT_INLINE_IMAGE_MAX_BYTES
            ),
            bot_users=re.compile(bot_users) if bot_users else None,
            transcribe_url=env.get("MATRIX_MCPL_TRANSCRIBE_URL") or None,
            transcribe_model=env.get("MATRIX_MCPL_TRANSCRIBE_MODEL") or "whisper-1",
            transcribe_timeout=float(env.get("MATRIX_MCPL_TRANSCRIBE_TIMEOUT") or 120),
            transcribe_prompt_file=Path(prompt_file) if prompt_file else None,
            raw_content=env.get("MATRIX_MCPL_RAW_CONTENT", "").strip().lower()
            in {"1", "true", "yes"},
            bot_chain_limit=_int("MATRIX_MCPL_BOT_CHAIN_LIMIT", 0),
        )
