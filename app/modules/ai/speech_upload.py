"""Bounded multipart reader for ``POST /ai/stt`` (Prompt 19, Batch 19C-1).

Why not Starlette's form parser: it spools file parts to disk above 1 MB, so raw employer audio
could be written to a temporary file. This reader uses python-multipart's streaming parser with its
own in-memory buffers and hard byte limits. Nothing is written to disk.

Rules:

* The body is read chunk by chunk. Reading stops at the first chunk that exceeds the limit, so
  memory use is bounded before the full body arrives.
* ``Content-Length`` is never trusted. It is read only as an early hint and is not required.
* Exactly two parts are accepted: ``file`` (the audio) and ``language`` (a short application
  locale). Any other field, a duplicate, a missing part or a truncated body is refused.
* The filename and the part Content-Type are read for validation only. The audio is validated by
  ``app.modules.ai.sarvam.stt.inspect_wav``, which does not trust either header.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header

from app.core.errors import ValidationFailed
from app.modules.ai.sarvam.contract import STT_MAX_UPLOAD_BYTES, AppLocale

#: Allowance for multipart framing (boundaries, part headers) on top of the audio bytes.
MULTIPART_OVERHEAD_BYTES = 64 * 1024
MAX_BODY_BYTES = STT_MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES
_LANGUAGE_MAX_BYTES = 16


@dataclass
class SpeechUpload:
    audio: bytes
    part_media_type: str
    language: AppLocale


def _refuse(reason: str, field_name: str = "audio") -> ValidationFailed:
    return ValidationFailed(details={"errors": [{"field": field_name, "reason": reason}]})


@dataclass
class _Collector:
    """Receives parser callbacks. Each part is bounded before its bytes are kept."""

    boundary_ok: bool = False
    complete: bool = False
    parts: list[dict[str, Any]] = field(default_factory=list)
    _current: dict[str, Any] | None = None
    _header_name: bytearray = field(default_factory=bytearray)
    _header_value: bytearray = field(default_factory=bytearray)
    _headers: dict[bytes, bytes] = field(default_factory=dict)

    def on_part_begin(self) -> None:
        if len(self.parts) >= 2:
            raise _refuse("too_many_parts", "body")
        self._current = {"name": None, "content_type": b"", "data": bytearray()}
        self.parts.append(self._current)
        self._headers = {}

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._header_name.extend(data[start:end])

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._header_value.extend(data[start:end])

    def on_header_end(self) -> None:
        name = bytes(self._header_name).lower()
        value = bytes(self._header_value)
        self._header_name.clear()
        self._header_value.clear()
        if name == b"content-disposition":
            _, params = parse_options_header(value)
            self._headers[b"name"] = params.get(b"name", b"")
        elif name == b"content-type":
            self._headers[b"content-type"] = value

    def on_headers_finished(self) -> None:
        if self._current is None:
            raise _refuse("malformed_part", "body")
        self._current["name"] = self._headers.get(b"name", b"").decode("latin-1")
        self._current["content_type"] = self._headers.get(b"content-type", b"")

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current is None:
            raise _refuse("malformed_part", "body")
        buffer: bytearray = self._current["data"]
        limit = STT_MAX_UPLOAD_BYTES if self._current["name"] == "file" else _LANGUAGE_MAX_BYTES
        if len(buffer) + (end - start) > limit:
            raise _refuse("too_large" if self._current["name"] == "file" else "invalid")
        buffer.extend(data[start:end])

    def on_part_end(self) -> None:
        self._current = None

    def on_end(self) -> None:
        self.complete = True


def _boundary(content_type: str) -> bytes:
    media, params = parse_options_header(content_type.encode("latin-1"))
    if media.lower() != b"multipart/form-data":
        raise ValidationFailed(details={"errors": [{"field": "content_type", "reason": "media"}]})
    boundary = params.get(b"boundary", b"")
    if not boundary or len(boundary) > 70:
        raise _refuse("boundary", "content_type")
    return boundary


async def read_speech_upload(stream: Any, content_type: str) -> SpeechUpload:
    """Read and bound a ``multipart/form-data`` body. ``stream`` yields byte chunks."""
    boundary = _boundary(content_type)
    collector = _Collector()
    parser = MultipartParser(
        boundary,
        {
            "on_part_begin": collector.on_part_begin,
            "on_part_data": collector.on_part_data,
            "on_part_end": collector.on_part_end,
            "on_header_field": collector.on_header_field,
            "on_header_value": collector.on_header_value,
            "on_header_end": collector.on_header_end,
            "on_headers_finished": collector.on_headers_finished,
            "on_end": collector.on_end,
        },
        max_size=MAX_BODY_BYTES,
    )
    received = 0
    try:
        async for chunk in stream:
            received += len(chunk)
            if received > MAX_BODY_BYTES:
                raise ValidationFailed(
                    details={"errors": [{"field": "body", "reason": "too_large"}]}
                )
            parser.write(chunk)
        parser.finalize()
    except MultipartParseError as exc:
        # Malformed framing is a refusal, never a repair. The raw parser message is not returned.
        raise _refuse("malformed", "body") from exc
    if not collector.complete:
        raise _refuse("truncated", "body")
    by_name: dict[str, dict[str, Any]] = {}
    for part in collector.parts:
        name = part["name"]
        if name not in {"file", "language"} or name in by_name:
            raise _refuse("unexpected_or_duplicate_part", "body")
        by_name[name] = part
    if set(by_name) != {"file", "language"}:
        raise _refuse("missing_part", "body")
    try:
        language = AppLocale(bytes(by_name["language"]["data"]).decode("ascii"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _refuse("unsupported_language", "language") from exc
    return SpeechUpload(
        audio=bytes(by_name["file"]["data"]),
        part_media_type=by_name["file"]["content_type"].decode("latin-1").split(";")[0].strip(),
        language=language,
    )


__all__ = ["MAX_BODY_BYTES", "SpeechUpload", "read_speech_upload"]
