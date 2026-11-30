"""Optional transcription of incoming audio through an OpenAI-compatible endpoint."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from pathlib import Path

    from matrix_mcp.mcpl.settings import ListenerSettings

_LOGGER = logging.getLogger(__name__)
_PROMPT_MAX = 2000


async def transcribe(settings: ListenerSettings, path: Path, mimetype: str | None) -> str | None:
    """The transcript, or None when the service is unset, slow or failing (never raises)."""
    if not settings.transcribe_url:
        return None
    data: dict[str, str] = {"model": settings.transcribe_model, "response_format": "json"}
    if settings.transcribe_prompt_file is not None:
        try:
            prompt = settings.transcribe_prompt_file.read_text(encoding="utf-8").strip()
        except OSError:
            prompt = ""
        if prompt:
            data["prompt"] = prompt[:_PROMPT_MAX]
    url = settings.transcribe_url.rstrip("/") + "/audio/transcriptions"
    try:
        async with httpx.AsyncClient(
            timeout=settings.transcribe_timeout, trust_env=False
        ) as client:
            with path.open("rb") as handle:
                response = await client.post(
                    url,
                    data=data,
                    files={"file": (path.name, handle, mimetype or "application/octet-stream")},
                )
        response.raise_for_status()
        text = response.json().get("text")
    except (httpx.HTTPError, OSError, ValueError) as exc:
        _LOGGER.warning("transcription failed: %s", type(exc).__name__)
        return None
    return text.strip() if isinstance(text, str) and text.strip() else None
