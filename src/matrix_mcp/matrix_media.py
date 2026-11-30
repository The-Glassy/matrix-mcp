from __future__ import annotations

import base64
import binascii
import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx
from nio.crypto.attachments import decrypt_attachment
from nio.exceptions import EncryptionError
from pydantic import BaseModel, ConfigDict, Field

from matrix_mcp.matrix_http import (
    RATE_LIMIT_RETRIES,
    MatrixHTTPError,
    quote_matrix_id,
    quote_transaction_id,
    retry_rate_limited,
)

if TYPE_CHECKING:
    from matrix_mcp.matrix_http import MatrixHTTP

MAX_MEDIA_BYTES = 5 * 1024 * 1024
MAX_SAFE_JSON_INTEGER = 2**53 - 1
_SERVER_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_SERVER_NAME = rf"(?:{_SERVER_LABEL}\.)*{_SERVER_LABEL}\.?"
MXC_URI_PATTERN = (
    rf"^[Mm][Xx][Cc]://(?:{_SERVER_NAME}|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?/"
    r"[A-Za-z0-9_-]+$"
)
_MAX_ENCODED_LENGTH = 4 * ((MAX_MEDIA_BYTES + 2) // 3)
_CHUNK_BYTES = 64 * 1024


class EventAttachment(BaseModel):
    """A message's attachment, with decryption info when it is end-to-end encrypted."""

    model_config = ConfigDict(frozen=True)

    url: str
    mimetype: str | None = None
    encryption: dict[str, Any] | None = Field(default=None, repr=False)


class UploadedMedia(BaseModel):
    content_uri: str
    filename: str
    content_type: str
    size: int


class DownloadedMedia(BaseModel):
    media_url: str
    content_type: str
    size: int
    data_base64: str


class MatrixMedia:
    def __init__(self, http: MatrixHTTP) -> None:
        self.http = http

    async def upload(
        self,
        data_base64: str,
        filename: str,
        *,
        content_type: str = "application/octet-stream",
    ) -> UploadedMedia:
        _validate_filename(filename)
        _validate_mime(content_type)
        if len(data_base64) > _MAX_ENCODED_LENGTH:
            msg = "Media exceeds the 5 MiB size limit"
            raise ValueError(msg)
        try:
            data = base64.b64decode(data_base64, validate=True)
        except (binascii.Error, ValueError):
            msg = "Media must be valid base64"
            raise ValueError(msg) from None
        if base64.b64encode(data).decode("ascii") != data_base64:
            msg = "Media must use canonical base64 encoding"
            raise ValueError(msg)
        return await self.upload_bytes(data, filename, content_type=content_type)

    async def upload_bytes(
        self,
        data: bytes,
        filename: str,
        *,
        content_type: str = "application/octet-stream",
    ) -> UploadedMedia:
        """Upload unencrypted media (at most 5 MiB), such as an avatar image."""
        _validate_filename(filename)
        _validate_mime(content_type)
        if len(data) > MAX_MEDIA_BYTES:
            msg = "Media exceeds the 5 MiB size limit"
            raise ValueError(msg)
        result = await self.http.json(
            "POST",
            "/_matrix/media/v3/upload",
            content=data,
            params={"filename": filename},
            headers={"Content-Type": content_type},
        )
        uri = result.get("content_uri")
        if not isinstance(uri, str):
            msg = "Matrix upload returned an invalid media URI"
            raise RuntimeError(msg)  # noqa: TRY004 - Invalid upstream response.
        _mxc_parts(uri)
        return UploadedMedia(
            content_uri=uri,
            filename=filename,
            content_type=content_type,
            size=len(data),
        )

    async def download(
        self, media_url: str, *, attachment: EventAttachment | None = None
    ) -> DownloadedMedia:
        data, content_type = await self.download_bytes(media_url, attachment=attachment)
        return DownloadedMedia(
            media_url=media_url,
            content_type=content_type,
            size=len(data),
            data_base64=base64.b64encode(data).decode("ascii"),
        )

    async def download_bytes(
        self,
        media_url: str,
        *,
        attachment: EventAttachment | None = None,
        max_bytes: int = MAX_MEDIA_BYTES,
    ) -> tuple[bytes, str]:
        """Download (and decrypt) media up to max_bytes; return the bytes and content type."""
        server, media_id = _mxc_parts(media_url)
        if attachment is not None and _mxc_parts(attachment.url) != (server, media_id):
            msg = "media_url does not match the attachment of the given event"
            raise ValueError(msg)
        route = (
            f"/_matrix/client/v1/media/download/{quote(server, safe='')}/{quote(media_id, safe='')}"
        )
        try:
            async with self.http.client() as client:
                for attempt in range(RATE_LIMIT_RETRIES + 1):
                    async with client.stream(
                        "GET", route, headers={"Accept-Encoding": "identity"}
                    ) as response:
                        if response.is_redirect:
                            msg = (
                                "Matrix media download refused HTTP redirect "
                                f"({response.status_code})"
                            )
                            raise MatrixHTTPError(msg, status_code=response.status_code)
                        data = await _read_media(response, max_bytes=max_bytes)
                        if response.is_error:
                            payload = _download_error_payload(data)
                            errcode = _download_errcode(payload)
                            if await retry_rate_limited(
                                response,
                                payload,
                                attempt=attempt,
                                errcode=errcode,
                            ):
                                continue
                            _raise_download_error(
                                response.status_code,
                                errcode=errcode,
                            )
                        content_type = response.headers.get(
                            "content-type", "application/octet-stream"
                        )
                        break
        except httpx.HTTPError as exc:
            msg = "Matrix media download failed before receiving complete content"
            raise RuntimeError(msg) from exc
        if attachment is not None and attachment.encryption is not None:
            data = _decrypt(data, attachment.encryption)
            content_type = attachment.mimetype or "application/octet-stream"
        return data, content_type

    async def send(  # noqa: PLR0913 - Matrix attachment metadata.
        self,
        room_id: str,
        media_url: str,
        filename: str,
        *,
        content_type: str = "application/octet-stream",
        size: int | None = None,
        thread_id: str | None = None,
        transaction_id: str | None = None,
    ) -> str:
        room = quote_matrix_id(room_id, sigil="!", label="room ID")
        _mxc_parts(media_url)
        _validate_filename(filename)
        _validate_mime(content_type)
        if size is not None and (
            isinstance(size, bool)
            or not isinstance(size, int)
            or not 0 <= size <= MAX_SAFE_JSON_INTEGER
        ):
            msg = f"Media size must be an integer between 0 and {MAX_SAFE_JSON_INTEGER}"
            raise ValueError(msg)
        if thread_id is not None:
            quote_matrix_id(thread_id, sigil="$", label="thread ID")
        transaction = quote_transaction_id(
            uuid4().hex if transaction_id is None else transaction_id
        )
        media_type = content_type.split("/", 1)[0].lower()
        msgtype = f"m.{media_type}" if media_type in {"image", "audio", "video"} else "m.file"
        info: dict[str, object] = {"mimetype": content_type}
        if size is not None:
            info["size"] = size
        content: dict[str, object] = {
            "msgtype": msgtype,
            "body": filename,
            "filename": filename,
            "url": media_url,
            "info": info,
        }
        if thread_id is not None:
            content["m.relates_to"] = {
                "rel_type": "m.thread",
                "event_id": thread_id,
                "is_falling_back": False,
            }
        if await self.http.room_is_encrypted(room_id):
            msg = (
                "Media sends to end-to-end encrypted rooms are not supported because uploaded "
                "media is stored unencrypted on the homeserver; in local mode, use "
                "matrix_send_message with file_path instead"
            )
            raise RuntimeError(msg)
        result = await self.http.json(
            "PUT",
            f"/_matrix/client/v3/rooms/{room}/send/m.room.message/{transaction}",
            body=content,
        )
        event_id = result.get("event_id")
        if not isinstance(event_id, str):
            msg = "Matrix media send returned an invalid event ID"
            raise RuntimeError(msg)  # noqa: TRY004 - Invalid upstream response.
        quote_matrix_id(event_id, sigil="$", label="event ID")
        return event_id


def _decrypt(ciphertext: bytes, encryption: dict[str, Any]) -> bytes:
    try:
        return bytes(
            decrypt_attachment(
                ciphertext,
                encryption["key"]["k"],
                encryption["hashes"]["sha256"],
                encryption["iv"],
            )
        )
    except (EncryptionError, KeyError, TypeError, ValueError):
        msg = "Encrypted Matrix attachment failed its integrity check or has invalid keys"
        raise RuntimeError(msg) from None


def _mxc_parts(uri: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(uri)
        valid = (
            re.fullmatch(MXC_URI_PATTERN, uri) is not None
            and parsed.scheme == "mxc"
            and parsed.username is None
            and parsed.password is None
            and parsed.port != 0
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        msg = "media_url must be a valid mxc://server/media_id URI"
        raise ValueError(msg)
    return parsed.netloc, parsed.path[1:]


def _validate_filename(filename: str) -> None:
    if (
        not filename.strip()
        or filename in {".", ".."}
        or re.search(r"[\x00-\x1f\x7f/\\]", filename) is not None
    ):
        msg = "filename must be a nonempty file name without a path or control characters"
        raise ValueError(msg)


def _validate_mime(content_type: str) -> None:
    if re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", content_type) is None:
        msg = "content_type must be a MIME type/subtype without parameters"
        raise ValueError(msg)


async def _read_media(response: httpx.Response, *, max_bytes: int = MAX_MEDIA_BYTES) -> bytes:
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        msg = "Matrix media Content-Encoding must be identity to enforce the byte limit"
        raise ValueError(msg)
    length = response.headers.get("content-length")
    if length is not None:
        try:
            declared = int(length)
        except ValueError:
            declared = 0
        if declared > max_bytes:
            raise ValueError(_size_limit_message(max_bytes))
    content = bytearray()
    async for chunk in response.aiter_raw(chunk_size=_CHUNK_BYTES):
        if len(content) + len(chunk) > max_bytes:
            raise ValueError(_size_limit_message(max_bytes))
        content.extend(chunk)
    return bytes(content)


def _size_limit_message(max_bytes: int) -> str:
    return f"Media exceeds the {max_bytes / (1024 * 1024):g} MiB size limit"


def _download_error_payload(content: bytes) -> dict[str, object]:
    try:
        payload = json.loads(content)
    except (RecursionError, ValueError, UnicodeDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _download_errcode(payload: dict[str, object]) -> str | None:
    value = payload.get("errcode")
    if isinstance(value, str) and re.fullmatch(r"M_[A-Z_0-9]{1,80}", value):
        return value
    return None


def _raise_download_error(status: int, *, errcode: str | None) -> None:
    detail = f" ({errcode})" if errcode else ""
    msg = f"Matrix media download failed with HTTP {status}{detail}"
    raise MatrixHTTPError(msg, status_code=status, errcode=errcode)
